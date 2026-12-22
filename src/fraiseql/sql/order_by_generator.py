"""Module for generating SQL ORDER BY clauses with proper JSONB handling.

This module defines the `OrderBySet` dataclass, which aggregates multiple
ORDER BY instructions and compiles them into a PostgreSQL-safe SQL fragment
using the `psycopg` library's SQL composition utilities.

IMPORTANT: This module uses JSONB extraction (data -> 'field') rather than
text extraction (data ->> 'field') to preserve proper numeric ordering.
This prevents lexicographic sorting bugs where "125.0" > "1234.53" because
"2" > "1" in string comparison.

Key Features:
- Uses `data -> 'field'` for type-preserving JSONB extraction
- Maintains PostgreSQL's native type comparison behavior
- Supports nested field paths like `data -> 'profile' -> 'age'`
- Prevents numeric ordering bugs in financial and statistical data

The generated SQL is intended for use in query building where sorting by
multiple columns or expressions is required, supporting seamless integration
with dynamic query generators.
"""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from enum import Enum
from typing import Any, Literal

from psycopg import sql

from fraiseql import fraise_enum

# The distance operators :meth:`OrderBy._build_vector_distance_sql` can render,
# in the order ``VectorOrderBy`` declares them so that the first operand set on
# one wins identically on every ``order_by`` shape. Both shapes read this tuple:
# they emitted different subsets of it until #483, and the three the gate below
# did not route -- ``l1_distance``, ``hamming_distance``, ``jaccard_distance`` --
# degraded into a JSONB path sort against a vector column.
VECTOR_DISTANCE_OPERATORS = (
    "cosine_distance",
    "l2_distance",
    "l1_distance",
    "inner_product",
    "hamming_distance",
    "jaccard_distance",
)


def _bit_cast(bit_string: str) -> sql.Composed:
    """Cast a bit-string literal to a bit type of its own width.

    A bare ``::bit`` is ``bit(1)``, so ``'1010...'::bit`` keeps the first bit and
    pgvector's bit operators then reject the comparison with *different bit
    lengths 64 and 1*. The width has to come from the literal (#483). A caller
    whose string does not match the column width still gets the server's
    length mismatch, which is the right error to surface.
    """
    return sql.SQL("::bit({})").format(sql.Literal(len(bit_string)))


def unpack_vector_operand(value: Any) -> Any:
    """Return the query vector inside a ``VectorDistanceInput``, or ``value`` as is.

    GraphQL sends an ``orderBy`` operand as ``{"dense": [...]}`` or
    ``{"sparse": {"indices": [...], "values": [...]}}``, the input a vector
    ``where`` takes, either as a dict or as the input object. Python callers
    pass the list (or the sparse dict, or a bit string) directly.
    """
    if isinstance(value, dict):
        if "dense" not in value and "sparse" not in value:
            return value
        dense, sparse = value.get("dense"), value.get("sparse")
    elif hasattr(value, "dense") or hasattr(value, "sparse"):
        dense, sparse = getattr(value, "dense", None), getattr(value, "sparse", None)
    else:
        return value
    if dense is not None:
        return dense
    if sparse is not None and not isinstance(sparse, dict):  # a SparseVectorInput
        return {"indices": sparse.indices, "values": sparse.values}
    return sparse


@fraise_enum
class OrderDirection(Enum):
    """Order direction for sorting, with an optional placement of missing values.

    Without a placement, where rows with no value land depends on how the field is
    stored. ``NULLS_FIRST`` / ``NULLS_LAST`` puts them at that end.
    """

    ASC = "asc"
    DESC = "desc"
    ASC_NULLS_FIRST = "asc_nulls_first"
    ASC_NULLS_LAST = "asc_nulls_last"
    DESC_NULLS_FIRST = "desc_nulls_first"
    DESC_NULLS_LAST = "desc_nulls_last"

    @property
    def base(self) -> Literal["ASC", "DESC"]:
        """The direction without its null placement."""
        return "ASC" if self.name.startswith("ASC") else "DESC"

    @property
    def nulls(self) -> Literal["FIRST", "LAST"] | None:
        """The requested null placement, or None to leave it to PostgreSQL."""
        if self.name.endswith("_NULLS_FIRST"):
            return "FIRST"
        if self.name.endswith("_NULLS_LAST"):
            return "LAST"
        return None


def _normalize_order_direction(direction: Any) -> OrderDirection:
    """Convert a direction (``OrderDirection``, enum-like, or string) to ``OrderDirection``.

    A string, or the value of an enum-like, is read in any case and in either
    spelling: ``"DESC_NULLS_LAST"`` or ``"DESC NULLS LAST"``. Anything else
    raises: it used to read as DESC (any string but "ASC", any enum value but
    "asc") or ASC (anything else), which sorted the rows the wrong way without
    a word.

    Raises:
        ValueError: The direction is not one of ``OrderDirection``'s.
    """
    if isinstance(direction, OrderDirection):
        return direction
    raw = direction.value if hasattr(direction, "value") else direction  # Enum-like
    if isinstance(raw, str):
        try:
            return OrderDirection("_".join(raw.lower().split()))
        except ValueError:
            pass
    accepted = ", ".join(repr(member.name) for member in OrderDirection)
    msg = f"order_by: cannot read a sort direction from {direction!r}; use one of {accepted}"
    raise ValueError(msg)


def direction_to_sql(direction: Any) -> sql.SQL:
    """Render a sort direction: ``ASC``, ``DESC NULLS LAST``...

    The one place a direction becomes SQL. It is parsed first, so a string that
    is not a direction raises ``ValueError`` and never reaches the statement.
    """
    parsed = _normalize_order_direction(direction)
    if parsed.nulls is None:
        return sql.SQL(parsed.base)
    return sql.SQL(f"{parsed.base} NULLS {parsed.nulls}")


@dataclass(frozen=True)
class OrderBy:
    """Single ORDER BY clause with JSONB type preservation and collation support.

    Generates PostgreSQL ORDER BY clauses using JSONB extraction (data -> 'field')
    to maintain proper type-based sorting. This ensures numeric fields are sorted
    numerically rather than lexicographically.

    For vector distance operations, supports pgvector operators:
    - cosine_distance: Cosine distance (0.0 = identical, 2.0 = opposite)
    - l2_distance: L2/Euclidean distance (0.0 = identical, ∞ = different)
    - inner_product: Negative inner product (more negative = more similar)

    For text collation, supports PostgreSQL COLLATE clause:
    - en_US.utf8: US English locale-aware sorting
    - fr_FR.utf8: French locale-aware sorting (accents, case)
    - C: Byte-order sorting (fastest)

    A collation is honoured on every path: a flat column collates directly, and
    a JSONB field is extracted as text (``->>``) so the collation has something
    to apply to. Requesting one therefore selects a *text* ordering -- which is
    what a collation means -- so do not set one on a numeric field. It also
    makes an explicit JSON ``null`` sort with an absent key (both become SQL
    NULL) rather than ahead of every string, as ``->`` does.

    A direction may place missing values (``DESC_NULLS_LAST``). A JSON ``null``
    and an absent key then sort together at that end. A flat column of type
    ``jsonb`` is the exception: its JSON nulls keep sorting as values, since the
    column's type is not known here.

    Attributes:
        field: The field name or nested path (e.g., 'amount' or 'profile.age')
               For vector distance: 'embedding.cosine_distance'
        direction: Sort direction, an ``OrderDirection`` or its name or value
        value: Optional value for vector distance operations (list[float], or
               a ``VectorDistanceInput`` with a ``dense`` vector)
        collation: Optional PostgreSQL collation for text sorting (str)
        temporal_cast: ``"timestamptz"`` or ``"date"`` for a JSONB field the
               type declares as ``datetime`` / ``date``. The field holds an ISO
               string, which ``->`` sorts as text; the cast sorts the instant.
               Set by :meth:`OrderBySet.with_temporal_casts`.

    Examples:
        OrderBy('amount') -> "data -> 'amount' ASC"
        OrderBy('name', collation='fr_FR.utf8') -> "(data ->> 'name') COLLATE "fr_FR.utf8" ASC"
        OrderBy('profile.age', 'desc') -> "data -> 'profile' -> 'age' DESC"
        OrderBy('amount', 'desc_nulls_last') ->
            "NULLIF(data -> 'amount', 'null'::jsonb) DESC NULLS LAST"
        OrderBy('embedding.cosine_distance', 'asc', [0.1, 0.2, 0.3]) ->
            "(data -> 'embedding') <=> '[0.1,0.2,0.3]'::vector ASC"
    """

    field: str
    direction: OrderDirection = OrderDirection.ASC
    value: Any = None
    collation: str | None = None
    temporal_cast: Literal["timestamptz", "date"] | None = None

    def _collated(self, expr: sql.Composed | sql.SQL) -> sql.Composed | sql.SQL:
        """Append ``COLLATE "name"`` to *expr*, or return it untouched.

        The collation name is rendered with :class:`~psycopg.sql.Identifier`, not
        :class:`~psycopg.sql.Literal`: PostgreSQL's syntax is ``COLLATE "name"``,
        and the name reaches here from configuration.

        Every branch of :meth:`to_sql` that can carry a collation routes through
        this, because the two flat-column branches used to return before the
        collation was applied at all (#476).
        """
        if self.collation is None:
            return expr
        return expr + sql.SQL(" COLLATE ") + sql.Identifier(self.collation)

    def _direction_sql(self) -> sql.SQL:
        """Render the sort direction, accepting either the enum or a bare string."""
        return direction_to_sql(self.direction)

    def _flat_column(
        self,
        native_columns: set[str] | None,
        column_mapping: dict[str, str] | None,
    ) -> str | None:
        """Return the flat column this instruction sorts on, or None for JSONB.

        Shares :func:`resolve_native_column` with the GROUP BY builders, because
        the two must agree: PostgreSQL requires a sort key to be grouped or
        functionally determined by the grouping, and two different expressions
        for one logical field is how that constraint gets violated.

        ``native_measures`` is deliberately not passed. A measure is aggregated
        in the SELECT list, so resolving a sort key to its raw column would
        produce an ungrouped reference.
        """
        from fraiseql.sql.native_columns import resolve_native_column

        return resolve_native_column(
            self.field, native_columns=native_columns, column_mapping=column_mapping
        )

    def to_sql(
        self,
        table_ref: str = "t",
        native_columns: set[str] | None = None,
        column_mapping: dict[str, str] | None = None,
    ) -> sql.Composed:
        """Generate ORDER BY clause using JSONB numeric extraction or vector distance.

        Args:
            table_ref: Table alias or column name to use for JSONB access (default: "t")
            native_columns: Set of column names that are native SQL columns on the
                view (not inside JSONB). These use ``t."col"`` instead of JSONB
                extraction for correct index usage (#337).
            column_mapping: Map of dotted field path → flat SQL column name, as
                declared by ``column_mapping=`` / ``native_dimension_mapping``.
                Reaches deep paths ``native_columns`` cannot express (#467).

        Uses data -> 'field' instead of data ->> 'field' to preserve proper
        numeric ordering. JSONB extraction (data->'field') maintains the
        original data type for comparison, while text extraction (data->>'field')
        converts everything to text causing lexicographic sorting.

        For nested fields like 'profile.age', uses:
        {table_ref} -> 'profile' -> 'age' (all JSONB extraction)

        For vector distance operations like 'embedding.cosine_distance', uses:
        ({table_ref} -> 'embedding') <=> '[0.1,0.2,...]'::vector
        """
        # Flat column short-circuit: use t."col" instead of JSONB extraction.
        # A collation applies here exactly as it would to any text column.
        flat_column = self._flat_column(native_columns, column_mapping)
        if flat_column is not None:
            col_expr = sql.SQL("{}.{}").format(sql.Identifier("t"), sql.Identifier(flat_column))
            return self._collated(col_expr) + sql.SQL(" ") + self._direction_sql()

        # Check if this is a vector distance operation
        if "." in self.field and self.value is not None:
            parts = self.field.split(".")
            if len(parts) == 2:  # field.operator format
                field_name, operator = parts
                if operator in VECTOR_DISTANCE_OPERATORS:
                    return self._build_vector_distance_sql(
                        field_name, operator, self.value, table_ref, column_mapping
                    )

        # Standard JSONB extraction for regular fields.
        #
        # The leaf is extracted with -> (jsonb) so numbers sort numerically
        # rather than lexicographically -- except when a collation is asked
        # for. jsonb has no collation, so the leaf must come out as text for
        # the request to mean anything, and the whole extraction has to be
        # parenthesised: COLLATE binds tighter than ->, so the unparenthesised
        # `data -> 'name' COLLATE "x"` parses as `data -> ('name' COLLATE "x")`,
        # attaching the collation to the *key literal*. PostgreSQL accepts that
        # and silently ignores it, which is how it went unnoticed (#476).
        #
        # Asking for a collation is asking for a text ordering, so -> is only
        # traded for ->> on the branch that requested one; an uncollated sort
        # keeps its previous SQL byte for byte.
        #
        # A datetime / date field is extracted as text and cast, the way the
        # where side compares it: (data ->> 'created_at')::timestamptz.
        path = self.field.split(".")
        json_path = sql.SQL(" -> ").join(sql.Literal(p) for p in path[:-1])
        last_key = sql.Literal(path[-1])
        as_text = self.collation is not None or self.temporal_cast is not None
        leaf_op = sql.SQL(" ->> ") if as_text else sql.SQL(" -> ")
        if path[:-1]:
            # For nested fields: {table_ref} -> 'profile' -> 'age'
            data_expr = sql.SQL(table_ref + " -> ") + json_path + leaf_op + last_key
        else:
            # For simple fields: {table_ref} -> 'field'
            data_expr = sql.SQL(table_ref) + leaf_op + last_key

        if self.temporal_cast is not None:
            return (
                sql.SQL("({})::{} ").format(data_expr, sql.SQL(self.temporal_cast))
                + self._direction_sql()
            )

        if self.collation is not None:
            data_expr = sql.SQL("({})").format(data_expr)
        elif _normalize_order_direction(self.direction).nulls is not None:
            # A JSON null is a jsonb value, below every other one: only as SQL
            # NULL does it sort with an absent key, where NULLS FIRST/LAST says.
            data_expr = sql.SQL("NULLIF({}, 'null'::jsonb)").format(data_expr)

        return self._collated(data_expr) + sql.SQL(" ") + self._direction_sql()

    def _build_vector_distance_sql(
        self,
        field_name: str,
        operator: str,
        value: Any,
        table_ref: str = "t",
        column_mapping: dict[str, str] | None = None,
    ) -> sql.Composed:
        """Build SQL for vector distance ordering.

        Generates: (t."field") <operator> '[0.1,0.2,...]'::vector on a view
        without a JSONB column, ("field") <operator> ... on one with it.

        The vector is always a column of the view: a vector inside the JSONB
        document can't be sorted by distance, so a view with a ``data`` column
        exposes it beside ``data``, as ``where`` expects. This used to render
        ``data."field"``, which PostgreSQL reads as a table named ``data``.

        Args:
            field_name: The vector field name (e.g., 'embedding')
            operator: One of :data:`VECTOR_DISTANCE_OPERATORS`
            value: The vector to compare against: a list, a ``VectorDistanceInput``
                (``{"dense": [...]}``, as GraphQL sends it), or a bit string
            table_ref: ``"t"`` for a view without a JSONB column (selected
                ``AS t``), otherwise the JSONB column's name
            column_mapping: Declared field → column names; a mapped vector
                field sorts on its column

        Returns:
            SQL fragment for vector distance ordering
        """
        # Set to a function name by any operator that must render as a call rather
        # than an infix operator; pg_operator_sql is None in exactly those cases.
        pg_function_sql = None

        value = unpack_vector_operand(value)
        is_sparse = isinstance(value, dict)
        if is_sparse:
            # A sparsevec literal needs the column's dimension, which neither input
            # carries: guessing it from the indices made the sort fail on any
            # column whose dimension the guess missed.
            msg = (
                f"order_by: {self.field!r} needs a dense vector; "
                "db.find can't order by a sparse one"
            )
            raise ValueError(msg)

        literal_value = "[" + ",".join(str(v) for v in value) + "]"
        if operator == "cosine_distance":
            pg_operator_sql = sql.SQL("<=>")
            type_cast = sql.SQL("::vector")
        elif operator == "l2_distance":
            pg_operator_sql = sql.SQL("<->")
            type_cast = sql.SQL("::vector")
        elif operator == "l1_distance":
            pg_operator_sql = sql.SQL("<+>")
            type_cast = sql.SQL("::vector")
        elif operator == "inner_product":
            pg_operator_sql = sql.SQL("<#>")
            type_cast = sql.SQL("::vector")
        elif operator == "hamming_distance":
            pg_operator_sql = sql.SQL("<~>")
            literal_value = str(value)  # value is already a string for binary operators
            type_cast = _bit_cast(literal_value)
        elif operator == "jaccard_distance":
            # Rendered as jaccard_distance(col, lit), not as the <%> operator.
            # psycopg scans a statement for placeholders whenever parameters
            # accompany it, and rejects `%>` as one; escaping to `<%%>` only
            # moves the failure to the no-parameter statements, which are sent
            # verbatim and then have no such operator. The function form is the
            # one spelling correct under both, at the cost of the
            # bit_jaccard_ops index, which cannot match a function call (#495).
            pg_operator_sql = None
            pg_function_sql = sql.SQL("jaccard_distance")
            literal_value = str(value)  # value is already a string for binary operators
            type_cast = _bit_cast(literal_value)
        else:
            raise ValueError(f"Unknown vector distance operator: {operator}")

        # Build SQL: ({table_ref}."field") <operator> 'literal'::type ASC
        # or, where pg_operator_sql is None: func({table_ref}."field", 'literal'::type) ASC

        direction_sql = self._direction_sql()
        column = (column_mapping or {}).get(field_name, field_name)
        if table_ref == "t":
            column_sql = sql.Composed([sql.SQL("t."), sql.Identifier(column)])
        else:
            # The FROM clause has no alias here, and table_ref names the JSONB
            # column, not a table.
            column_sql = sql.Composed([sql.Identifier(column)])
        if pg_operator_sql is None:
            return sql.Composed(
                [
                    pg_function_sql,
                    sql.SQL("("),
                    column_sql,
                    sql.SQL(", "),
                    sql.Literal(literal_value),
                    type_cast,
                    sql.SQL(") "),
                    direction_sql,
                ]
            )
        return sql.Composed(
            [
                sql.SQL("("),
                column_sql,
                sql.SQL(")"),
                sql.SQL(" "),
                pg_operator_sql,
                sql.SQL(" "),
                sql.Literal(literal_value),
                type_cast,
                sql.SQL(" "),
                direction_sql,
            ]
        )


@dataclass(frozen=True)
class OrderBySet:
    """Represents a set of ORDER BY instructions for SQL query construction.

    Attributes:
        instructions: A sequence of `OrderBy` instances representing individual
            ORDER BY clauses to be combined.
    """

    instructions: Sequence[OrderBy]

    def to_sql(
        self,
        table_ref: str = "t",
        native_columns: set[str] | None = None,
        column_mapping: dict[str, str] | None = None,
    ) -> sql.Composed:
        """Compile the ORDER BY instructions into a psycopg SQL Composed object.

        Args:
            table_ref: Table alias or column name to use for field access (default: "t")
            native_columns: Set of native SQL column names to use column refs
                instead of JSONB extraction (#337).
            column_mapping: Map of dotted field path → flat SQL column name, for
                deep paths ``native_columns`` cannot express (#467).

        Returns:
            A `psycopg.sql.Composed` instance representing the full ORDER BY
            clause. Returns an empty SQL fragment if no instructions exist.
        """
        if not self.instructions:
            return sql.Composed([])  # Return empty Composed to satisfy Pyright
        clauses = sql.SQL(", ").join(
            instr.to_sql(table_ref, native_columns=native_columns, column_mapping=column_mapping)
            for instr in self.instructions
        )
        return sql.SQL("ORDER BY ") + clauses

    def with_temporal_casts(self, source_type: type | None) -> "OrderBySet":
        """Return this set with ``temporal_cast`` set on its datetime / date keys.

        A key gets the cast when *source_type* declares its path ``datetime`` or
        ``date`` (unwrapping ``X | None``, following nested types), resolved as
        the where side resolves it. A vector distance key (it carries a value),
        a key with a collation (a text ordering was asked for) and a key that
        does not resolve keep their SQL. A key that renders as a flat column
        ignores the cast, so a real timestamptz column is unchanged.
        """
        if source_type is None:
            return self

        from fraiseql.where_normalization import _declared_temporal_cast

        instructions = [
            replace(instr, temporal_cast=cast)
            if instr.value is None
            and instr.collation is None
            and instr.temporal_cast is None
            and (cast := _declared_temporal_cast(source_type, instr.field.split(".")))
            else instr
            for instr in self.instructions
        ]
        if all(new is old for new, old in zip(instructions, self.instructions, strict=True)):
            return self
        return replace(self, instructions=instructions)

    def uses_flat_columns(
        self,
        native_columns: set[str] | None = None,
        column_mapping: dict[str, str] | None = None,
    ) -> bool:
        """True when any instruction sorts on a flat column rather than JSONB.

        A flat column renders as ``t."col"``, so the caller must make sure the
        FROM clause actually carries the ``t`` alias. Aggregated queries always
        do; a plain ``SELECT data::text FROM view`` does not until a mapping
        makes one of its sort keys native.
        """
        return any(
            instr._flat_column(native_columns, column_mapping) is not None
            for instr in self.instructions
        )
