"""Database utilities and repository layer for FraiseQL using psycopg and connection pooling."""

import json
import logging
import re
import types
import warnings
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from collections.abc import Set as AbstractSet
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC
from typing import Any, Optional, TypeVar, Union, get_args, get_origin

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.sql import SQL, Composed
from psycopg_pool import AsyncConnectionPool

from fraiseql.audit import get_security_logger
from fraiseql.core.rust_pipeline import (
    RustResponseBytes,
    execute_via_rust_pipeline,
)
from fraiseql.sql.identifiers import qualified_identifier
from fraiseql.sql.native_columns import resolve_native_column
from fraiseql.types.scalars.vector import is_float_vector_type
from fraiseql.utils.casing import to_snake_case
from fraiseql.where_clause import WhereClause
from fraiseql.where_normalization import (
    _apply_column_mapping,
    annotate_temporal_casts,
    normalize_dict_where,
    normalize_whereinput,
)

logger = logging.getLogger(__name__)

T = TypeVar("T")

# Type registry for development mode
_type_registry: dict[str, type] = {}

# Table metadata registry - stores column information at registration time
# This avoids expensive runtime introspection
_table_metadata: dict[str, dict[str, Any]] = {}

# Development mode: the multi-word JSONB keys already probed for a camelCase
# spelling, as (view, JSONB column, parent path, snake_case key). Each is probed
# once per process; see FraiseQLRepository._warn_on_camel_case_keys.
_camel_case_key_probes: set[tuple[str, str, tuple[str, ...], str]] = set()

# Null response cache for RustResponseBytes optimization
# Preloaded with common field name patterns (90%+ hit rate expected)
_NULL_RESPONSE_CACHE: set[bytes] = {
    b'{"data":{"user":[]}}',
    b'{"data":{"users":[]}}',
    b'{"data":{"customer":[]}}',
    b'{"data":{"customers":[]}}',
    b'{"data":{"product":[]}}',
    b'{"data":{"products":[]}}',
    b'{"data":{"order":[]}}',
    b'{"data":{"orders":[]}}',
    b'{"data":{"item":[]}}',
    b'{"data":{"items":[]}}',
    b'{"data":{"result":[]}}',
    b'{"data":{"data":[]}}',
}


# Valid SQL column name pattern for mandatory_filters validation
_SAFE_COLUMN = re.compile(r"^[a-z_][a-z0-9_]{0,62}$", re.IGNORECASE)

# Request-context keys behind the built-in ``app.*`` session variables. The keys mapped
# in ``config.session_variables`` are forwarded alongside them.
_SESSION_CONTEXT_KEYS = ("tenant_id", "contact_id", "user_id", "roles")

_STARTED_AT_SETTING = "set_config('fraiseql.started_at', clock_timestamp()::text, true)"


def _has_super_admin_role(roles: Any) -> bool:
    """Whether ``roles`` (role names or ``{"name": ...}`` dicts) include ``super_admin``."""
    if not isinstance(roles, list):
        return False
    return any(
        (role.get("name") if isinstance(role, Mapping) else role) == "super_admin" for role in roles
    )


def _make_mandatory_conditions(
    filters: dict[str, Any],
) -> tuple[list[Composed], list[Any]]:
    """Convert {column: value} dict into raw SQL equality conditions.

    Each column name is validated as a safe SQL identifier. Values are always
    parameterised — never interpolated into the SQL string.

    Returns:
        (where_parts, params) in the same format as _build_where_clause output.

    Raises:
        ValueError: If a column name contains unsafe characters.
    """
    from psycopg.sql import Identifier

    parts: list[Composed] = []
    params: list[Any] = []
    for col, val in filters.items():
        if not _SAFE_COLUMN.fullmatch(col):
            msg = f"mandatory_filters key is not a valid column name: {col!r}"
            raise ValueError(msg)
        parts.append(Composed([Identifier(col), SQL(" = "), SQL("%s")]))
        params.append(val)
    return parts, params


def _where_sql(where_parts: list[Any]) -> SQL | Composed:
    """`` WHERE a AND b`` from a read helper's WHERE parts, or nothing."""
    if not where_parts:
        return SQL("")
    return SQL(" WHERE ") + SQL(" AND ").join(where_parts)


class _FunctionResult(dict):
    """The JSON object a function returned, read from its one column.

    ``SELECT * FROM fn(...)`` names a scalar result's column after the function,
    and execute_function used to return that row, ``{"fn_name": {...}}``. The
    old key still answers, with the object itself, and a DeprecationWarning.
    """

    def __init__(self, data: dict[str, Any], column: str) -> None:
        super().__init__(data)
        self._column = column

    def __missing__(self, key: Any) -> Any:
        if key == self._column:
            warnings.warn(
                f"execute_function returns the object {self._column}() returned; "
                f'read its keys directly instead of result["{self._column}"]',
                DeprecationWarning,
                stacklevel=2,
            )
            return self
        raise KeyError(key)


def _function_result(function_name: str, row: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return execute_function's result for the row ``SELECT * FROM fn(...)`` gave.

    A function returning a JSON object (``RETURNS jsonb``) comes back as one column
    named after the function: that object is the result. Any other row (OUT
    parameters, ``RETURNS TABLE``, a composite type) is returned as is.
    """
    if not row:
        return {}
    column = function_name.rsplit(".", 1)[-1].lower()
    if len(row) == 1 and isinstance(row.get(column), dict):
        return _FunctionResult(row[column], column)
    return dict(row)


def _root_response_key(info: Any) -> str | None:
    """The response key (alias, or field name) of a root field's info, else None.

    db.find's response is served as the whole HTTP body for a lone root field, so
    its key must be the one the client asked for, not the ``field_name`` argument
    (``"post_comments"`` for ``postComments``) or the field's name under an alias.
    """
    path = getattr(info, "path", None)
    if path is None or path.prev is not None or not isinstance(path.key, str):
        return None
    return path.key


def _response_goes_out_as_is(info: Any) -> bool:
    """Whether db.find's response reaches the client as Rust writes it.

    True for a root field answered alone: its fields are keyed by their response
    keys (aliases). Below the root, or with several root fields (the response is
    merged and completed again), graphql-core reads the fields by name.
    """
    if _root_response_key(info) is None:
        return False
    context = getattr(info, "context", None)
    return not (isinstance(context, dict) and context.get("__has_multiple_root_fields__"))


async def _typed_find_rows(conn: Any, query: "DatabaseQuery", row_type: type) -> list[Any]:
    """The rows of a find query, each built as ``row_type`` (``from_dict``).

    The query selects one JSON column per row, the one Rust builds the response
    from; here graphql-core completes the objects instead.
    """
    from fraiseql.core.field_resolvers import typed_rows

    async with conn.cursor() as cursor:
        if query.params:
            await cursor.execute(query.statement, query.params)
        else:
            await cursor.execute(query.statement)
        rows = await cursor.fetchall()
    values = [
        json.loads(row[0]) if isinstance(row[0], str | bytes) else row[0]
        for row in rows
        if row[0] is not None
    ]
    return typed_rows(values, row_type)


def _is_rust_response_null(response: RustResponseBytes) -> bool:
    """Check if RustResponseBytes contains empty array (null result).

    Rust's build_graphql_response returns {"data":{"field":[]}} for null.
    This function detects that pattern WITHOUT JSON parsing overhead.

    Performance: O(1) byte pattern matching (12x faster than JSON parsing)
    - Fast path: 5 constant-time checks
    - Cache: 90%+ hit rate on common field names
    - Overhead: < 0.1ms per check (vs 0.6ms for JSON parsing)

    Args:
        response: RustResponseBytes to check

    Returns:
        True if the response contains null (empty array), False otherwise

    Examples:
        >>> _is_rust_response_null(RustResponseBytes(b'{"data":{"user":[]}}'))
        True
        >>> _is_rust_response_null(RustResponseBytes(b'{"data":{"user":{"id":"123"}}}'))
        False
    """
    data = response.bytes

    # Fast path: O(1) checks without JSON parsing
    # 1. Length check: Null format is {"data":{"field":[]}}
    #    Min: {"data":{"a":[]}} = 17 bytes
    #    Max: ~200 bytes for very long field names (rare)
    length = len(data)
    if length < 17 or length > 200:
        return False

    # 2. Must end with closing braces
    if not data.endswith(b"}}"):
        return False

    # 3. Signature pattern: ":[]}" indicates empty array
    if b":[]" not in data:
        return False

    # 4. Cache lookup for common patterns (90%+ hit rate)
    if data in _NULL_RESPONSE_CACHE:
        return True

    # 5. Structural validation for uncommon field names
    #    Pattern: {"data":{"<field_name>":[]}}
    if data.startswith(b'{"data":{"') and data.endswith(b":[]}}"):
        start = 10  # After '{"data":{"'
        end = data.rfind(b'":[]}')

        if end > start:
            # Extract field name
            field_name = data[start:end]

            # Field name should not contain quotes (basic validation)
            if b'"' not in field_name:
                # Cache for next time (bounded to prevent unbounded growth)
                if len(_NULL_RESPONSE_CACHE) < 100:
                    _NULL_RESPONSE_CACHE.add(data)
                return True

    return False


@dataclass
class DatabaseQuery:
    """Encapsulates a SQL query, parameters, and fetch flag."""

    statement: Composed | SQL
    params: Mapping[str, object]
    fetch_result: bool = True


# Allowed SQL aggregation functions for group_by queries (Issue #315)
_ALLOWED_AGGREGATION_FUNCS = frozenset(
    {
        "SUM",
        "AVG",
        "COUNT",
        "MIN",
        "MAX",
        "ARRAY_AGG",
        "STRING_AGG",
        "BOOL_AND",
        "BOOL_OR",
        "JSON_AGG",
        "JSONB_AGG",
    }
)

# Aggregation functions that require numeric cast on JSONB text values
_NUMERIC_AGGREGATION_FUNCS = frozenset({"SUM", "AVG"})


_AGGREGATION_RE = re.compile(r"^(\w+)\((.+)\)$")


def _parse_aggregation_expr(expr: str) -> tuple[str, str]:
    """Parse an aggregation expression like 'SUM(cost)' into (func, field_path).

    Validates the function name against an allowlist to prevent SQL injection.

    Returns:
        Tuple of (function_name, field_path) e.g. ("SUM", "cost")

    Raises:
        ValueError: If expression format is invalid or function not allowed.
    """
    match = _AGGREGATION_RE.match(expr.strip())
    if not match:
        msg = (
            f"Invalid aggregation expression: {expr!r}. "
            "Expected format: FUNC(field), e.g. SUM(cost)"
        )
        raise ValueError(msg)
    func = match.group(1).upper()
    field = match.group(2).strip()
    if func not in _ALLOWED_AGGREGATION_FUNCS:
        msg = (
            f"Aggregation function {func!r} not allowed. "
            f"Allowed: {sorted(_ALLOWED_AGGREGATION_FUNCS)}"
        )
        raise ValueError(msg)
    return func, field


# One sort key of a string ``order_by``: a column name, optionally qualified
# (``t.col``, ``s.t.col``), then optional ASC/DESC and NULLS FIRST/LAST. A name
# is a plain ASCII identifier or a double-quoted one ("" escapes a quote).
_ORDER_NAME = r'(?:[A-Za-z_][A-Za-z0-9_$]*|"(?:[^"\x00]|"")+")'
_ORDER_KEY_RE = re.compile(
    rf"\s*(?P<name>{_ORDER_NAME}(?:\s*\.\s*{_ORDER_NAME}){{0,2}})"
    r"(?:\s+(?P<direction>ASC|DESC)\b)?"
    r"(?:\s+NULLS\s+(?P<nulls>FIRST|LAST)\b)?"
    r"\s*(?P<sep>,|\Z)",
    re.IGNORECASE,
)
_ORDER_NAME_RE = re.compile(_ORDER_NAME)


def _order_by_string_sql(order_by: str) -> Composed:
    """Parse a string ``order_by`` into ``ORDER BY`` with each column name quoted.

    The string is comma-separated sort keys, each ``name [ASC|DESC] [NULLS
    FIRST|LAST]``, where ``name`` is a column, optionally qualified (``t.date``).
    An unquoted name is folded to lower case, as PostgreSQL folds it, so
    ``"createdAt DESC"`` sorts on the same column it always did; write
    ``'"createdAt" DESC'`` for a mixed-case column.

    The string never reaches the SQL as written: an expression, a JSONB path, a
    position or anything else raises ``ValueError``.

    Raises:
        ValueError: If the string is not a list of sort keys.
    """
    from psycopg.sql import Identifier

    keys: list[Composed] = []
    pos = 0
    while True:
        match = _ORDER_KEY_RE.match(order_by, pos)
        if match is None:
            msg = (
                f"order_by: cannot read {order_by!r} as a list of columns. A string "
                "order_by takes comma-separated column names, each optionally followed "
                "by ASC or DESC and NULLS FIRST or NULLS LAST, e.g. 'created_at DESC, id'. "
                "To sort on a JSONB field, pass a dict or a list of dicts instead, "
                "e.g. order_by={'created_at': 'DESC'}."
            )
            raise ValueError(msg)
        names = [
            name[1:-1].replace('""', '"') if name.startswith('"') else name.lower()
            for name in _ORDER_NAME_RE.findall(match["name"])
        ]
        key: list[Any] = [Identifier(*names)]
        if match["direction"]:
            key.append(SQL(" " + match["direction"].upper()))
        if match["nulls"]:
            key.append(SQL(" NULLS " + match["nulls"].upper()))
        keys.append(Composed(key))
        if not match["sep"]:
            break
        pos = match.end()
    return Composed([SQL("ORDER BY "), SQL(", ").join(keys)])


def _build_jsonb_field_expr(field_path: str, jsonb_ref: str = "data") -> Composed:
    """Build a JSONB accessor expression for a field path.

    Args:
        field_path: Dot-separated field path, e.g. "date" or "date_info.date"
        jsonb_ref: The JSONB column name, e.g. "data"

    Returns:
        psycopg Composed expression like: data->>'date' or data->'date_info'->>'date'
    """
    from psycopg import sql
    from psycopg.sql import SQL

    parts = field_path.split(".")
    if len(parts) == 1:
        return SQL("{}->>{}").format(sql.Identifier(jsonb_ref), sql.Literal(parts[0]))
    # Nested: data->'a'->'b'->>'leaf'
    expr: SQL | Composed = sql.Identifier(jsonb_ref)
    for part in parts[:-1]:
        expr = SQL("{}->{}").format(expr, sql.Literal(part))
    return SQL("{}->>{}").format(expr, sql.Literal(parts[-1]))


def _build_nested_json_object(
    entries: list[tuple[str, SQL | Composed]],
) -> SQL | Composed:
    """Build nested json_build_object() from dot-separated paths.

    Groups paths into a tree and generates nested json_build_object() calls.
    For example, entries [("a.b.x", expr1), ("a.b.y", expr2), ("a.c", expr3)]
    produce: json_build_object('a', json_build_object('b', json_build_object(
        'x', expr1, 'y', expr2), 'c', expr3))

    Args:
        entries: List of (dot_separated_path, sql_expression) pairs.

    Returns:
        A psycopg SQL/Composed expression for the nested json_build_object.
    """
    from psycopg.sql import Literal as Lit

    # Build tree: each node is {key: subtree_or_leaf}
    # Leaves are SQL expressions, branches are dicts
    tree: dict[str, Any] = {}
    for path, expr in entries:
        parts = path.split(".")
        node = tree
        for part in parts[:-1]:
            if part not in node or not isinstance(node[part], dict):
                node[part] = {}
            node = node[part]
        node[parts[-1]] = expr

    def _render(node: dict[str, Any]) -> SQL | Composed:
        pairs: list[SQL | Composed] = []
        for key, value in node.items():
            if pairs:
                pairs.append(SQL(", "))
            if isinstance(value, dict):
                pairs.extend([Lit(key), SQL(", "), _render(value)])
            else:
                pairs.extend([Lit(key), SQL(", "), value])
        return SQL("json_build_object({})").format(SQL("").join(pairs))

    return _render(tree)


def _build_non_jsonb_field_expr(field_path: str, table_alias: str = "t") -> Composed:
    """Build a column reference for non-JSONB tables.

    Args:
        field_path: Field name (nested paths not supported for non-JSONB)
        table_alias: Table alias, e.g. "t"

    Returns:
        psycopg Composed expression like: t."date"
    """
    from psycopg.sql import SQL, Identifier

    return SQL("{}.{}").format(Identifier(table_alias), Identifier(field_path))


def _derive_auto_aggregation(
    field_paths: list[list[str]],
    aggregation_meta: dict[str, Any],
) -> tuple[list[str], dict[str, str], set[str], dict[str, str]] | None:
    """Derive group_by and aggregations from field selection + metadata.

    Returns (group_by, aggregations, native_dimensions, native_dimension_mapping)
    if auto-aggregation
    should be applied, or None if the query should not be aggregated (e.g.
    'id' is selected).

    Args:
        field_paths: Field paths from GraphQL AST, e.g. [["dimensions","date"],["measures","cost"]]
        aggregation_meta: The "aggregation" dict from register_type_for_view.

    Returns:
        A 4-tuple of (group_by, aggregations, native_dimensions, native_dimension_mapping) where
        native_dimensions is the set of group_by entries that correspond to
        native SQL columns (not JSONB-extracted), and native_dimension_mapping is
        a dict mapping JSONB dimension paths to native column names, or None to skip aggregation.
    """
    measures_meta: dict[str, str] = aggregation_meta.get("measures", {})
    dimensions_prefix: str = aggregation_meta.get("dimensions", "dimensions")
    native_dims: set[str] = set(aggregation_meta.get("native_dimensions", []))
    native_dim_mapping: dict[str, str] = aggregation_meta.get("native_dimension_mapping", {})

    # Check if any top-level identity field is selected — if so, skip aggregation
    skip_fields = aggregation_meta.get("skip_when", {"id", "tenant_id"})
    for fp in field_paths:
        if len(fp) == 1 and fp[0] in skip_fields:
            return None

    # Native dimensions always land in GROUP BY regardless of field selection.
    # Without this, a query selecting dimensions.dateInfo.date but not the
    # top-level date field would omit date from GROUP BY, making ORDER BY date
    # illegal (PostgreSQL rejects columns in ORDER BY that are absent from
    # GROUP BY and not functionally determined by it).
    group_by: list[str] = list(native_dims)
    aggregations: dict[str, str] = {}
    native_found: set[str] = set(native_dims)

    for fp in field_paths:
        dot_path = ".".join(fp)

        # Skip native dimensions — already added above
        if len(fp) == 1 and fp[0] in native_dims:
            continue

        # Check if this is a dimension field
        if fp[0] == dimensions_prefix:
            group_by.append(dot_path)
            continue

        # Check if this is a measure field (match by dot-path)
        if dot_path in measures_meta:
            func = measures_meta[dot_path]
            aggregations[dot_path] = f"{func}({dot_path})"
            continue

        # Check prefix match for measures (e.g. "measures" container)
        for measure_path, func in measures_meta.items():
            if dot_path == measure_path or measure_path.startswith(dot_path + "."):
                # Selecting a parent of a measure — include all child measures
                aggregations[measure_path] = f"{func}({measure_path})"

    if not group_by:
        return None

    return group_by, aggregations, native_found, native_dim_mapping


def _build_trunc_expr(trunc: str, col_id: Any) -> Any:
    """Return a SQL expression that truncates a date column to the given granularity.

    For standard PostgreSQL intervals, uses date_trunc().
    For non-standard intervals (semester, half_month), generates equivalent expressions.
    """
    from psycopg.sql import SQL, Literal

    if trunc in ("day", "week", "month", "quarter", "year"):
        return SQL("date_trunc({}, t.{})::date").format(Literal(trunc), col_id)

    if trunc == "semester":
        return SQL(
            "MAKE_DATE("
            "EXTRACT(YEAR FROM t.{col})::int, "
            "CASE WHEN EXTRACT(MONTH FROM t.{col}) <= 6 THEN 1 ELSE 7 END, "
            "1)"
        ).format(col=col_id)

    if trunc == "half_month":
        return SQL(
            "CASE WHEN EXTRACT(DAY FROM t.{col}) <= 15 "
            "THEN date_trunc('month', t.{col})::date "
            "ELSE date_trunc('month', t.{col})::date + 15 "
            "END"
        ).format(col=col_id)

    msg = f"Unsupported time_grain_trunc: {trunc!r}"
    raise ValueError(msg)


def _branch_sort_exprs(
    entries: list[tuple[str, Any]],
    order_keys: list[str] | None,
) -> list[Any]:
    """Return the branch expressions the outer ORDER BY sorts on, in order.

    A UNION branch projects exactly one column — the ``json_build_object(...)::text``
    the Rust pipeline reads — so ``ORDER BY`` on a dimension has nothing to
    reference. Each requested key is therefore projected alongside it, using the
    branch's *own* expression for that entry: the fine-grain branch truncates its
    date where the coarse branch reads the column, and sorting has to follow the
    same expression the branch grouped by.

    *order_keys* is always a subset of the entry names — ``_union_order_terms``
    resolves it against the same ``group_by`` and ``aggregations`` the entries are
    built from, and drops anything an aggregated query cannot sort on. A missing
    key would silently misalign the wrapper's column list, so it raises here
    instead.
    """
    if not order_keys:
        return []
    by_key = dict(entries)
    return [by_key[key] for key in order_keys]


def _build_fine_grain_branch(
    *,
    fine_grain_view: str,
    time_grain_column: str,
    time_grain_trunc: str,
    date_gte: Any,
    date_lt: Any,
    group_by: list[str],
    aggregations: dict[str, str],
    native_dimensions: set[str],
    native_measures: dict[str, str] | None,
    native_dimension_mapping: dict[str, str] | None,
    jsonb_col: str,
    extra_where_sql: Any | None,
    order_keys: list[str] | None = None,
) -> tuple[Any, list[Any]]:
    """Build one fine-grain branch of the UNION ALL query.

    Returns (branch_sql, branch_params).  Date bounds are embedded as Literals.
    ``extra_where_sql`` is a Composed fragment produced by WhereClause.to_sql()
    (may be None when no extra conditions).  ``order_keys`` names the projected
    entries the caller wants to sort on — see ``_branch_sort_exprs`` (#468).
    """
    from psycopg.sql import SQL, Composed, Identifier, Literal

    table_id = qualified_identifier(fine_grain_view)
    col_id = Identifier(time_grain_column)

    def build_field(fp: str) -> SQL | Composed:
        if fp == time_grain_column:
            return _build_trunc_expr(time_grain_trunc, col_id)
        column = resolve_native_column(
            fp,
            native_columns=native_dimensions,
            column_mapping=native_dimension_mapping,
            native_measures=native_measures,
        )
        if column is not None:
            return _build_non_jsonb_field_expr(column, "t")
        return _build_jsonb_field_expr(fp, jsonb_col)

    # Build entries for json_build_object
    entries: list[tuple[str, SQL | Composed]] = []
    group_by_exprs: list[SQL | Composed] = []

    for fp in group_by:
        expr = build_field(fp)
        entries.append((fp, expr))
        group_by_exprs.append(expr)

    if aggregations:
        for alias, agg_expr_str in aggregations.items():
            func, field = _parse_aggregation_expr(agg_expr_str)
            field_expr = build_field(field) if field != "*" else SQL("*")
            is_native = (
                resolve_native_column(
                    field,
                    native_columns=native_dimensions,
                    column_mapping=native_dimension_mapping,
                    native_measures=native_measures,
                )
                is not None
            )
            if func in _NUMERIC_AGGREGATION_FUNCS and not is_native:
                agg_sql = SQL("{}(({})::{})").format(SQL(func), field_expr, SQL("numeric"))
            else:
                agg_sql = SQL("{}({})").format(SQL(func), field_expr)
            entries.append((alias, agg_sql))

    nested_obj = _build_nested_json_object(entries)

    # WHERE clause parts
    where_parts: list[SQL | Composed] = [
        SQL("{} >= {}").format(SQL("t.") + col_id, Literal(date_gte)),
        SQL("{} < {}").format(SQL("t.") + col_id, Literal(date_lt)),
    ]
    if extra_where_sql is not None:
        where_parts.append(extra_where_sql)

    branch_parts: list[SQL | Composed] = [SQL("SELECT "), nested_obj, SQL("::text")]
    for sort_expr in _branch_sort_exprs(entries, order_keys):
        branch_parts.extend([SQL(", "), sort_expr])
    branch_parts.extend(
        [
            SQL(" FROM "),
            table_id,
            SQL(" AS t WHERE "),
            SQL(" AND ").join(where_parts),
        ]
    )

    if group_by_exprs:
        branch_parts.extend([SQL(" GROUP BY "), SQL(", ").join(group_by_exprs)])

    return Composed(branch_parts), []


def _build_coarse_branch(
    *,
    coarse_view: str,
    time_grain_column: str,
    date_gte: Any,
    date_lt: Any,
    group_by: list[str],
    aggregations: dict[str, str],
    native_dimensions: set[str],
    native_measures: dict[str, str] | None,
    native_dimension_mapping: dict[str, str] | None,
    jsonb_col: str,
    extra_where_sql: Any | None,
    order_keys: list[str] | None = None,
) -> tuple[Any, list[Any]]:
    """Build the coarse-grain branch of the UNION ALL query.

    Returns (branch_sql, branch_params).  ``order_keys`` names the projected
    entries the caller wants to sort on — see ``_branch_sort_exprs`` (#468).
    """
    from psycopg.sql import SQL, Composed, Identifier, Literal

    table_id = qualified_identifier(coarse_view)
    col_id = Identifier(time_grain_column)

    def build_field(fp: str) -> SQL | Composed:
        column = resolve_native_column(
            fp,
            native_columns=native_dimensions,
            column_mapping=native_dimension_mapping,
            native_measures=native_measures,
        )
        if column is not None:
            return _build_non_jsonb_field_expr(column, "t")
        return _build_jsonb_field_expr(fp, jsonb_col)

    entries: list[tuple[str, SQL | Composed]] = []
    group_by_exprs: list[SQL | Composed] = []
    for fp in group_by:
        expr = build_field(fp)
        entries.append((fp, expr))
        group_by_exprs.append(expr)

    if aggregations:
        for alias, agg_expr_str in aggregations.items():
            func, field = _parse_aggregation_expr(agg_expr_str)
            field_expr = build_field(field) if field != "*" else SQL("*")
            is_native = (
                resolve_native_column(
                    field,
                    native_columns=native_dimensions,
                    column_mapping=native_dimension_mapping,
                    native_measures=native_measures,
                )
                is not None
            )
            if func in _NUMERIC_AGGREGATION_FUNCS and not is_native:
                agg_sql = SQL("{}(({})::{})").format(SQL(func), field_expr, SQL("numeric"))
            else:
                agg_sql = SQL("{}({})").format(SQL(func), field_expr)
            entries.append((alias, agg_sql))

    nested_obj = _build_nested_json_object(entries)

    where_parts: list[SQL | Composed] = [
        SQL("{} >= {}").format(SQL("t.") + col_id, Literal(date_gte)),
        SQL("{} < {}").format(SQL("t.") + col_id, Literal(date_lt)),
    ]
    if extra_where_sql is not None:
        where_parts.append(extra_where_sql)

    branch_parts: list[SQL | Composed] = [SQL("SELECT "), nested_obj, SQL("::text")]
    for sort_expr in _branch_sort_exprs(entries, order_keys):
        branch_parts.extend([SQL(", "), sort_expr])
    branch_parts.extend(
        [
            SQL(" FROM "),
            table_id,
            SQL(" AS t WHERE "),
            SQL(" AND ").join(where_parts),
        ]
    )

    if group_by_exprs:
        branch_parts.extend([SQL(" GROUP BY "), SQL(", ").join(group_by_exprs)])

    return Composed(branch_parts), []


def _aggregated_order_sql(order_by: Any, projected: list[tuple[str, Any]]) -> Composed | None:
    """Render ``ORDER BY`` for an aggregated query from its SELECT list (#610).

    PostgreSQL sorts an aggregated query only on a grouped expression, an
    aggregate, or an expression built from them. So each instruction sorts on
    the expression *projected* renders for its key: the GROUP BY expression of
    a dimension, the aggregate of a measure. A key that is neither cannot be
    sorted and is dropped, as the partial-period UNION path drops it
    (``_union_order_terms``, #468).

    *projected* is the SELECT list's ``(key, expression)`` entries. A sort key
    arrives snake_cased, so a key is also matched by its snake_case spelling:
    an aggregation alias ``totalCount`` is sorted as ``total_count``.

    A collation is applied to the parenthesised expression: ``COLLATE`` binds
    tighter than ``->>``.

    Returns:
        The ``ORDER BY ...`` clause, or None when no instruction is sortable.
    """
    from psycopg.sql import SQL

    from fraiseql.utils.casing import to_snake_case

    by_key = dict(projected)
    for key, expr in projected:
        by_key.setdefault(".".join(to_snake_case(part) for part in key.split(".")), expr)

    terms = []
    for instr in getattr(order_by, "instructions", None) or ():
        expr = by_key.get(instr.field)
        if expr is None:
            continue
        if instr.collation is not None:
            expr = instr._collated(SQL("({})").format(expr))
        terms.append(expr + SQL(" ") + instr._direction_sql())
    if not terms:
        return None
    return SQL("ORDER BY ") + SQL(", ").join(terms)


def _union_order_terms(
    order_by: Any | None,
    group_by: list[str],
    aggregations: dict[str, str],
) -> tuple[list[str], list[Any]]:
    """Resolve an ``OrderBySet`` into projected sort keys and outer ORDER BY terms.

    Returns ``(order_keys, order_terms)``.  ``order_keys`` are the entry names every
    branch has to project, in projection order; ``order_terms`` are the matching
    ``"u"."sN" [COLLATE …] ASC|DESC`` fragments for the wrapper's ORDER BY.

    An aggregated query can only sort on a grouped key or a measure, so an
    instruction naming anything else is dropped and the statement falls back to its
    positional sort. Both lists are empty when nothing is sortable, which is what
    keeps a query with no usable ``order_by`` byte-identical to the unwrapped form.
    """
    from psycopg.sql import SQL, Identifier

    instructions = getattr(order_by, "instructions", None) or ()
    if not instructions:
        return [], []

    projectable = set(group_by) | set(aggregations or {})
    order_keys: list[str] = []
    order_terms: list[Any] = []

    for instr in instructions:
        if instr.field not in projectable:
            continue
        if instr.field not in order_keys:
            order_keys.append(instr.field)
        term = Identifier("u", f"s{order_keys.index(instr.field)}")
        if instr.collation is not None:
            term = term + SQL(" COLLATE ") + Identifier(instr.collation)
        order_terms.append(term + SQL(" ") + instr._direction_sql())

    return order_keys, order_terms


def _build_partial_period_union_query(
    *,
    coarse_view: str,
    fine_grain_view: str,
    time_grain_column: str,
    time_grain_trunc: str,
    lower_bound: Any,  # date
    group_by: list[str],
    aggregations: dict[str, str],
    native_dimensions: set[str],
    native_measures: dict[str, str] | None,
    native_dimension_mapping: dict[str, str] | None,
    jsonb_col: str,
    extra_where: Any | None,  # WhereClause | None
    upper_bound_exclusive: Any | None = None,  # date | None (exclusive)
    today: Any | None = None,  # date | None
    order_by: Any | None = None,  # OrderBySet | None
) -> "DatabaseQuery":
    """Build a UNION ALL query for partial-period awareness.

    A date filter on a coarse-grain (pre-aggregated) view may straddle a period
    boundary at either edge of the requested window.  This builder partitions
    the half-open window ``[lower_bound, upper)`` into up to three contiguous,
    non-overlapping segments and reads each from the appropriate view:

      - Leading partial period (fine-grain): the portion of the first period
        below ``lower_bound``'s period boundary, present only when
        ``lower_bound`` is not period-aligned.
      - Complete periods (coarse-grain): whole periods that fall entirely inside
        the window and have already ended (strictly before the current period).
      - Upper-edge / current period (fine-grain): the trailing partial period
        that straddles the upper bound, and/or the current in-progress period,
        recomputed from the fine-grain view.

    The effective exclusive upper bound is ``upper_bound_exclusive`` when
    supplied, capped at ``today + 1 day`` (no data exists beyond today, and the
    coarse view's "complete period" guarantee only holds for periods before the
    current one).  When ``upper_bound_exclusive`` is None the window runs through
    today, preserving the original behaviour.

    All date values are embedded as SQL Literals, so the returned statement
    can be rendered via ``as_string(None)`` in tests without a connection.

    Args:
        coarse_view:             Name of the pre-aggregated view.
        fine_grain_view:         Name of the fine-grain view.
        time_grain_column:       SQL column holding the period date (e.g. "date").
        time_grain_trunc:        One of "day", "week", "half_month", "month",
                                 "quarter", "semester", "year".
        lower_bound:             Effective inclusive lower-bound date.
        group_by:                Dimension field paths for GROUP BY.
        aggregations:            Map of measure alias → aggregation expression.
        native_dimensions:       Set of group_by fields that are native SQL columns.
        native_measures:         Map of measure path → SQL column name (or None).
        native_dimension_mapping: Map of JSONB path → SQL column name (or None).
        jsonb_col:               JSONB column name for JSONB extraction.
        extra_where:             Additional WhereClause conditions (no date filter).
                                 Pass None when there are no extra conditions.
        upper_bound_exclusive:   Effective exclusive upper-bound date, or None to
                                 run through today.
        today:                   Override today's date (for deterministic testing).
                                 Defaults to ``date.today()``.
        order_by:                Resolved ``OrderBySet``, or None to keep the
                                 default positional sort on the projected column.

    Returns:
        DatabaseQuery with a UNION ALL Composed statement and params list.
    """
    from datetime import datetime, timedelta

    from psycopg.sql import SQL, Composed, Identifier

    from fraiseql.partial_period import (
        _is_period_aligned,
        _next_period_start,
        _period_start,
    )

    if today is None:
        today = datetime.now(tz=UTC).date()

    # Exclusive "tomorrow" makes "date < today_exclusive" ≡ "date <= today".
    today_exclusive = today + timedelta(days=1)
    current_ps = _period_start(today, time_grain_trunc)

    lo = lower_bound
    # Effective exclusive upper bound of the window, capped at today_exclusive:
    # no data exists beyond today, and coarse rows are only reliable before the
    # current period (handled via coarse_end below).
    if upper_bound_exclusive is None:
        hi = today_exclusive
    else:
        hi = min(upper_bound_exclusive, today_exclusive)

    # Lower edge: coarse data can start at the lower bound when it is
    # period-aligned; otherwise the leading partial period is recomputed from
    # the fine-grain view up to the next period start.
    if _is_period_aligned(lo, time_grain_trunc):
        coarse_start = lo
    else:
        coarse_start = _next_period_start(lo, time_grain_trunc)

    # Upper edge: when the window ends exactly on a period boundary the final
    # period is complete (coarse-safe); otherwise it straddles the upper bound
    # and must be recomputed from the fine-grain view.
    if _is_period_aligned(hi, time_grain_trunc):
        upper_coarse_end = hi
    else:
        upper_coarse_end = _period_start(hi - timedelta(days=1), time_grain_trunc)

    # Coarse rows are only reliable for periods strictly before the current one.
    coarse_end = min(upper_coarse_end, current_ps)

    # Partition [lo, hi) into at most three contiguous, non-overlapping segments:
    #   [p0, p1) fine-grain leading partial period
    #   [p1, p2) coarse-grain complete periods
    #   [p2, p3) fine-grain upper-edge / current in-progress period
    # Clamping keeps the cut points ordered (p0 ≤ p1 ≤ p2 ≤ p3) even for tiny
    # windows that fall inside a single period.
    p0 = lo
    p1 = min(max(coarse_start, p0), hi)
    p2 = min(max(coarse_end, p1), hi)
    p3 = hi

    # Build extra_where SQL once (used in all branches)
    extra_where_sql = None
    extra_where_params: list[Any] = []
    if extra_where is not None:
        ew_sql, ew_params = extra_where.to_sql()
        if ew_sql is not None:
            extra_where_sql = ew_sql
            extra_where_params = list(ew_params)

    # Sort keys have to be projected per branch before the branches are built:
    # ORDER BY over a UNION can only reference an output column (#468).
    order_keys, order_terms = _union_order_terms(order_by, group_by, aggregations)

    common = {
        "time_grain_column": time_grain_column,
        "order_keys": order_keys,
        "group_by": group_by,
        "aggregations": aggregations,
        "native_dimensions": native_dimensions,
        "native_measures": native_measures,
        "native_dimension_mapping": native_dimension_mapping,
        "jsonb_col": jsonb_col,
        "extra_where_sql": extra_where_sql,
    }

    branches: list[Any] = []
    all_params: list[Any] = []

    def _add_fine(date_gte: Any, date_lt: Any) -> None:
        branch_sql, branch_params = _build_fine_grain_branch(
            fine_grain_view=fine_grain_view,
            time_grain_trunc=time_grain_trunc,
            date_gte=date_gte,
            date_lt=date_lt,
            **common,
        )
        branches.append(branch_sql)
        all_params.extend(branch_params)
        all_params.extend(extra_where_params)

    def _add_coarse(date_gte: Any, date_lt: Any) -> None:
        branch_sql, branch_params = _build_coarse_branch(
            coarse_view=coarse_view,
            date_gte=date_gte,
            date_lt=date_lt,
            **common,
        )
        branches.append(branch_sql)
        all_params.extend(branch_params)
        all_params.extend(extra_where_params)

    # Branch 1: fine-grain leading partial period
    if p1 > p0:
        _add_fine(p0, p1)
    # Branch 2: coarse-grain complete periods
    if p2 > p1:
        _add_coarse(p1, p2)
    # Branch 3: fine-grain upper-edge / current in-progress period
    if p3 > p2:
        _add_fine(p2, p3)

    # Degenerate window (hi ≤ lo): emit a single empty fine-grain branch so the
    # statement stays valid and simply returns no rows.
    if not branches:
        _add_fine(lo, lo)

    # Join branches with UNION ALL
    if len(branches) == 1:
        union_sql: Any = branches[0]
    else:
        union_parts: list[Any] = []
        for i, branch in enumerate(branches):
            if i > 0:
                union_parts.append(SQL(" UNION ALL "))
            union_parts.append(branch)
        union_sql = Composed(union_parts)

    if not order_terms:
        # No sort requested: order on the single projected column, positionally.
        statement = Composed([union_sql, SQL(" ORDER BY 1")])
    else:
        # Wrap so the statement still yields exactly one column: the sort keys are
        # projected by every branch but must not reach the Rust pipeline, which
        # reads ``row[0]``. Naming the subquery's columns means the branches
        # themselves need no aliases.
        column_aliases = SQL(", ").join(
            [Identifier("d"), *(Identifier(f"s{i}") for i in range(len(order_keys)))]
        )
        statement = Composed(
            [
                SQL("SELECT "),
                Identifier("u", "d"),
                SQL(" FROM ("),
                union_sql,
                SQL(") AS "),
                Identifier("u"),
                SQL("("),
                column_aliases,
                SQL(") ORDER BY "),
                SQL(", ").join(order_terms),
            ]
        )

    return DatabaseQuery(statement=statement, params=all_params, fetch_result=True)


def _normalize_mapping_keys(mapping: dict[str, str]) -> dict[str, str]:
    """Return *mapping* with every key's segments in database (snake_case) spelling.

    Mapping keys are matched against dotted field paths built with
    ``transform_path=to_snake_case``, so a key in GraphQL spelling
    (``dimensions.dateInfo.date``) could never match one and the entry would
    silently never fire. Normalizing each segment at registration accepts both
    spellings and leaves every consumer looking at the same dict.
    """
    return {
        ".".join(to_snake_case(segment) for segment in path.split(".")): column
        for path, column in mapping.items()
    }


# The aggregation entries keyed by dotted field paths. Every one of them is
# matched against paths built with ``transform_path=to_snake_case``, so every one
# of them needs its keys normalized or the entry silently never fires.
_PATH_KEYED_AGGREGATION_ENTRIES = ("native_dimension_mapping", "measures", "native_measures")


def _normalize_aggregation_mapping_keys(aggregation: dict[str, Any]) -> dict[str, Any]:
    """Return ``aggregation`` with its path-keyed entries in one spelling.

    ``native_dimension_mapping`` maps dimension paths to columns (#467),
    ``measures`` maps measure paths to aggregate functions, and
    ``native_measures`` maps those same measure paths to columns.

    The two measure dicts have to move together (#477). A camelCase ``measures``
    key derives no aggregation at all in :func:`_derive_auto_aggregation`, so
    normalizing ``native_measures`` alone would leave a correct mapping with
    nothing to attach to — the same invisible no-op, minus the obvious
    explanation.

    The caller's dict is never mutated: a new dict is returned when anything
    changed, and the original is returned untouched otherwise.
    """
    normalized_entries: dict[str, dict[str, str]] = {}

    for entry in _PATH_KEYED_AGGREGATION_ENTRIES:
        mapping: dict[str, str] = aggregation.get(entry) or {}
        if not mapping:
            continue
        normalized = _normalize_mapping_keys(mapping)
        if normalized != mapping:
            normalized_entries[entry] = normalized

    if not normalized_entries:
        return aggregation
    return {**aggregation, **normalized_entries}


def _aggregation_mapping_error(
    view_name: str,
    meta_key: str,
    declared: str,
    column: str,
    table_columns: set[str],
) -> str:
    """Build the message for an aggregation entry naming a non-existent column.

    Mirrors the wording of the ``fk_relationships`` guard so the two read as one
    voice: what was declared, what is missing, and the two ways to fix it.
    """
    subject = (
        f"Entry '{column}'"
        if declared == column
        else f"Path '{declared}' mapped to column '{column}'"
    )
    return (
        f"Invalid {meta_key} for {view_name}: "
        f"{subject}, but '{column}' not in table_columns: {sorted(table_columns)}. "
        f"Either add '{column}' to table_columns or fix {meta_key}. "
        f"To allow this (not recommended), set validate_fk_strict=False."
    )


def _validate_aggregation_mapping(
    view_name: str,
    aggregation: dict[str, Any],
    table_columns: set[str] | None,
    *,
    strict: bool,
) -> None:
    """Validate that aggregation metadata only names columns that exist.

    ``native_dimension_mapping`` and ``native_measures`` map JSONB paths to flat
    columns; ``native_dimensions`` names columns directly. A value that is not a
    real column makes the entry silently dead — the query falls back to JSONB
    extraction and nothing says why. Same class of declaration as
    ``fk_relationships``, so the same treatment.

    With no columns registered there is nothing to validate against: warn once
    naming the view, never raise.

    Args:
        view_name: The database view the metadata was registered against
        aggregation: The ``aggregation`` dict from ``register_type_for_view``
        table_columns: Actual database columns for the view, if known
        strict: Raise ``ValueError`` when True, log a warning when False
    """
    declarations: list[tuple[str, str, str]] = []

    mapping: dict[str, str] = aggregation.get("native_dimension_mapping") or {}
    declarations += [("native_dimension_mapping", path, col) for path, col in mapping.items()]

    measures: dict[str, str] = aggregation.get("native_measures") or {}
    declarations += [("native_measures", path, col) for path, col in measures.items()]

    dimensions: list[str] = list(aggregation.get("native_dimensions") or [])
    declarations += [("native_dimensions", col, col) for col in dimensions]

    _validate_mapping_declarations(view_name, declarations, table_columns, strict=strict)
    _warn_unreachable_mapping_keys(view_name, aggregation)


def _validate_mapping_declarations(
    view_name: str,
    declarations: list[tuple[str, str, str]],
    table_columns: set[str] | None,
    *,
    strict: bool,
) -> None:
    """Check that every ``(meta_key, declared, column)`` triple names a real column.

    With no columns registered there is nothing to validate against: warn once
    naming the view, never raise.
    """
    if not declarations:
        return

    if not table_columns:
        logger.warning(
            f"No table_columns registered for {view_name} - "
            f"aggregation mapping validation disabled. Call register_type_for_view()."
        )
        return

    for meta_key, declared, column in declarations:
        if column in table_columns:
            continue
        error_msg = _aggregation_mapping_error(view_name, meta_key, declared, column, table_columns)
        if strict:
            raise ValueError(error_msg)
        logger.warning("%s", error_msg)


def _validate_column_mapping(
    view_name: str,
    column_mapping: dict[str, str],
    table_columns: set[str] | None,
    *,
    strict: bool,
) -> None:
    """Validate a top-level ``column_mapping`` against the view's real columns.

    Same class of declaration as ``fk_relationships``, so the same treatment. The
    unreachable-key warning is deliberately *not* applied: it is specific to
    aggregation dimension paths, and a peer of ``fk_relationships`` may
    legitimately name any path in the type.
    """
    declarations = [("column_mapping", path, col) for path, col in column_mapping.items()]
    _validate_mapping_declarations(view_name, declarations, table_columns, strict=strict)


def _warn_unreachable_mapping_keys(view_name: str, aggregation: dict[str, Any]) -> None:
    """Warn about ``native_dimension_mapping`` keys no dimension path can produce.

    GROUP BY entries are dotted field paths rooted at the configured dimensions
    prefix, so a key rooted anywhere else can never match one. This is a warning
    rather than an error: a mapping may legitimately anticipate a field that is
    not selected by any query yet.
    """
    mapping: dict[str, str] = aggregation.get("native_dimension_mapping") or {}
    if not mapping:
        return

    prefix: str = aggregation.get("dimensions", "dimensions")
    accepted_roots = {prefix, to_snake_case(prefix)}
    for path in mapping:
        if path.split(".", 1)[0] in accepted_roots:
            continue
        logger.warning(
            f"Unreachable native_dimension_mapping key for {view_name}: "
            f"'{path}' is not rooted at the configured dimensions prefix '{prefix}', "
            f"so it can never match a dimension path and will never fire. "
            f"Either re-root the key at '{prefix}' or fix the 'dimensions' prefix."
        )


def _view_column_mapping(view_name: str) -> dict[str, str]:
    """Return the declared field path → column mapping for *view_name*.

    Two declarations feed one resolver: the top-level ``column_mapping``, which
    is the peer of ``fk_relationships``, and the older
    ``aggregation["native_dimension_mapping"]``, which it supersedes. Both are
    normalized to snake_case keys at registration, so they merge directly; the
    explicit peer wins where they name the same path.
    """
    metadata = _table_metadata.get(view_name)
    if not metadata:
        return {}
    aggregation = metadata.get("aggregation") or {}
    return {
        **(aggregation.get("native_dimension_mapping") or {}),
        **(metadata.get("column_mapping") or {}),
    }


def _sort_native_columns(
    view_name: str | None,
    jsonb_column: str | None,
    native_dimensions: AbstractSet[str] | None,
    *,
    aggregated: bool = False,
    order_set: Any = None,
) -> set[str] | None:
    """Return the top-level sort fields that are columns of *view_name* (#609).

    The single source of ``native_columns`` for every ORDER BY consumer: the
    sort itself, the ``AS t`` alias check and the JSONB-key collector. A field
    in this set sorts on ``t."col"``, which is the column ``where`` already
    compares for a field registered in ``table_columns``.

    It is ``native_dimensions`` plus the view's registered ``table_columns``,
    minus the JSONB column. The registered columns are left out when:

    - the query is aggregated: GROUP BY reads those fields from JSONB, and
      PostgreSQL rejects a sort key that is not the grouped expression;
    - the view was registered with ``order_by_columns=False``.

    A field that an instruction of *order_set* collates is left out too. A
    collation asks for a text sort, and a registered column need not be text:
    ``COLLATE`` on an ``inet``, ``numeric`` or ``uuid`` column is an error, and
    ``default_string_collation`` collates every ``str`` field. Such a field
    keeps its JSONB text sort. ``native_dimensions`` is an explicit declaration
    and is kept as given.

    Returns None when no field is a column, so the caller renders as before.
    """
    columns = set(native_dimensions or ())
    metadata = _table_metadata.get(view_name) if view_name else None
    if metadata and not aggregated and metadata.get("order_by_columns", True):
        collated = {
            instr.field
            for instr in getattr(order_set, "instructions", None) or ()
            if instr.collation is not None
        }
        registered = set(metadata.get("columns") or ()) - {jsonb_column or "data"}
        columns |= registered - collated
    return columns or None


def _apply_view_column_mapping(
    clause: WhereClause,
    view_name: str,
    table_columns: set[str] | None,
) -> WhereClause:
    """Re-resolve a view's declared field paths onto flat columns (issue #467).

    The single site where the mapping is applied. Both query paths funnel
    through :meth:`FraiseQLRepository._normalize_where` — the standard builder
    via ``_build_where_clause``, and the partial-period UNION dispatch via its
    own bound probe — so one call here covers both.

    It runs on the finished clause rather than inside the recursive walk: that
    walk is prefix-unaware and only the completed ``field_path`` carries the
    dotted path a mapping key is written against.
    """
    mapping = _view_column_mapping(view_name)
    if not mapping:
        return clause

    metadata = _table_metadata.get(view_name) or {}
    if table_columns is None:
        # Mirror normalize_dict_where: fall back to the registered columns so the
        # resolution-time guard checks against what the walk itself used.
        table_columns = metadata.get("columns")

    return _apply_column_mapping(
        clause,
        mapping,
        table_columns,
        strict=metadata.get("validate_fk_strict", True),
    )


def register_type_for_view(
    view_name: str,
    type_class: type,
    table_columns: set[str] | None = None,
    has_jsonb_data: bool | None = None,
    jsonb_column: str | None = None,
    fk_relationships: dict[str, str] | None = None,
    validate_fk_strict: bool = True,
    aggregation: dict[str, Any] | None = None,
    column_mapping: dict[str, str] | None = None,
    order_by_columns: bool = True,
) -> None:
    """Register a type class for a specific view name with optional metadata.

    This is used in development mode to instantiate proper types from view data.
    Storing metadata at registration time avoids expensive runtime introspection.

    Args:
        view_name: The database view name
        type_class: The Python type class decorated with @fraise_type
        table_columns: Optional set of actual database columns (for hybrid tables).
            A top-level field named like one of these columns is read from the
            column, not from the JSONB document: ``where`` compares it and, on
            a non-aggregated query, ``order_by`` sorts on it, so the sort follows
            the column's type (``inet``, ``numeric``, ``date``...), its collation
            and SQL NULL placement.
        has_jsonb_data: Optional flag indicating if table has a JSONB 'data' column
        jsonb_column: Optional name of the JSONB column (defaults to "data")
        fk_relationships: Map GraphQL field name → FK column name.
            Example: {"machine": "machine_id", "printer": "printer_id"}
            If not specified, uses convention: field + "_id"
        validate_fk_strict: If True, raise error on FK validation failures.
            If False, only warn (useful for legacy code migration).
        column_mapping: Map a dotted field path → flat SQL column name.
            Example: {"dimensions.item.model.category": "model_category"}
            A peer of ``fk_relationships``: it declares that a field the JSONB
            snapshot also carries lives in a real column, so GROUP BY, WHERE and
            ORDER BY all read the column instead of extracting from JSONB. All
            three go through one resolver
            (``fraiseql.sql.native_columns.resolve_native_column``) so they cannot
            disagree — two expressions for one logical field is a query that
            fails to plan. Unlike
            ``fk_relationships`` and the ``<parent>_id`` convention — which reach
            only a leaf literally named ``id`` — it reaches any depth and any
            leaf name. Applied unconditionally, aggregated query or not. Keys
            accept either spelling (GraphQL or database) and are normalized
            segment-wise to snake_case at registration, and may name any path in
            the type. Supersedes ``aggregation["native_dimension_mapping"]``,
            which keeps working and feeds the same resolver; where both declare
            the same path, ``column_mapping`` wins.
        order_by_columns: If False, ``order_by`` keeps sorting a field on the
            JSONB document even when ``table_columns`` lists a column of the
            same name. For a view whose column deliberately holds a different
            value from its JSONB key. ``where`` is not affected.
        aggregation: Optional aggregation metadata for auto-aggregation.
            Example: {"measures": {"measures.cost": "SUM", "measures.volume": "SUM"},
                      "dimensions": "dimensions",
                      "native_dimensions": ["period_date", "category_id"],
                      "native_measures": {"measures.volume": "volume"},
                      "native_dimension_mapping": {"dimensions.category.id": "category_id"}}
            When present, db.find() will auto-aggregate when the field selection
            contains only dimensions and measures (no identity fields like 'id').
            The ``native_dimensions`` key lists SQL columns that should be grouped
            via ``t."col"`` instead of JSONB extraction, enabling btree index
            usage and correct ORDER BY behavior (#337).
            The ``native_measures`` key maps JSONB measure paths to flat SQL column
            names, allowing SUM operations on native numeric columns instead of
            JSONB-extracted values, avoiding ::numeric casts and improving performance.
            The ``native_dimension_mapping`` key maps deep JSONB dimension paths
            to flat SQL column names, enabling GROUP BY on native columns for
            complex nested dimension paths. Its keys accept either spelling —
            GraphQL (``dimensions.dateInfo.date``) or database
            (``dimensions.date_info.date``) — and are normalized segment-wise to
            snake_case at registration, which is the spelling field paths use.

    Raises:
        ValueError: If ``fk_relationships``, ``column_mapping`` or the
            aggregation metadata names a column absent from ``table_columns``,
            unless ``validate_fk_strict`` is False (which downgrades all of them
            to warnings).
    """
    _type_registry[view_name] = type_class
    logger.debug(f"Registered type {type_class.__name__} for view {view_name}")

    # Validate time_grain_trunc early (fast-fail before any query is built)
    if aggregation and "time_grain_trunc" in aggregation:
        from fraiseql.partial_period import _validate_grain_trunc

        _validate_grain_trunc(aggregation["time_grain_trunc"])

    # Initialize FK relationships
    fk_relationships = fk_relationships or {}

    # Validate FK relationships if strict mode
    if validate_fk_strict and fk_relationships and table_columns:
        for field_name, fk_column in fk_relationships.items():
            if fk_column not in table_columns:
                raise ValueError(
                    f"Invalid FK relationship for {view_name}: "
                    f"Field '{field_name}' mapped to FK column '{fk_column}', "
                    f"but '{fk_column}' not in table_columns: {table_columns}. "
                    f"Either add '{fk_column}' to table_columns or fix fk_relationships. "
                    f"To allow this (not recommended), set validate_fk_strict=False."
                )

    # Validate aggregation metadata against real columns (same class as FK)
    if aggregation:
        aggregation = _normalize_aggregation_mapping_keys(aggregation)
        _validate_aggregation_mapping(
            view_name, aggregation, table_columns, strict=validate_fk_strict
        )

    # Same for the top-level column mapping, the peer of fk_relationships (#467)
    if column_mapping:
        column_mapping = _normalize_mapping_keys(column_mapping)
        _validate_column_mapping(
            view_name, column_mapping, table_columns, strict=validate_fk_strict
        )

    # Store metadata if provided
    if (
        table_columns is not None
        or has_jsonb_data is not None
        or jsonb_column is not None
        or fk_relationships
        or aggregation
        or column_mapping
    ):
        metadata = {
            "columns": table_columns or set(),
            "has_jsonb_data": has_jsonb_data or False,
            "jsonb_column": jsonb_column,  # Always store the jsonb_column value
            "fk_relationships": fk_relationships,
            "validate_fk_strict": validate_fk_strict,
            "aggregation": aggregation,
            "column_mapping": column_mapping or {},
            "order_by_columns": order_by_columns,
        }
        _table_metadata[view_name] = metadata
        logger.debug(
            f"Registered metadata for {view_name}: {len(table_columns or set())} columns, "
            f"jsonb={has_jsonb_data}, jsonb_column={jsonb_column}"
        )


class FraiseQLRepository:
    """Asynchronous repository for executing SQL queries via a pooled psycopg connection.

    Rust-first architecture (v1+): Always uses Rust transformer for optimal performance.
    No mode detection or branching - single execution path.
    """

    def __init__(self, pool: AsyncConnectionPool, context: Optional[dict[str, Any]] = None) -> None:
        """Initialize with an async connection pool and optional context."""
        self._pool = pool
        self.context = context or {}
        # Get query timeout from context or use default (30 seconds)
        self.query_timeout = self.context.get("query_timeout", 30)
        # Cache for type names to avoid repeated registry lookups
        self._type_name_cache: dict[str, Optional[str]] = {}

    def _consume_mandatory_filters(self, kwargs: dict[str, Any]) -> dict[str, Any] | None:
        """Pop the caller's ``mandatory_filters`` and AND-merge authorization filters.

        Operation-level authorization (issue #362) writes row-scoping filters into the
        repository context, keyed by the current root field, via the query resolver.
        This helper merges them with any explicit ``mandatory_filters`` the caller passed,
        so every read method applies both. Column safety and parameterization remain in
        :func:`_make_mandatory_conditions`.

        Overlapping columns between the caller's filters and the authorization filters
        are rejected loudly — silently overwriting one with the other would quietly widen
        or contradict an authorization scope.

        Returns:
            The merged ``{column: value}`` dict, or ``None`` when neither source applies.
        """
        explicit = kwargs.pop("mandatory_filters", None) or {}
        auth = (self.context.get("_fraiseql_auth_filters") or {}).get(
            self.context.get("graphql_field_name")
        ) or {}
        if not auth:
            return explicit or None
        overlap = set(explicit) & set(auth)
        if overlap:
            from graphql import GraphQLError

            msg = f"authorization filter conflicts with caller mandatory_filters: {sorted(overlap)}"
            raise GraphQLError(msg)
        merged = {**explicit, **auth}
        return merged or None

    def _get_cached_type_name(self, view_name: str) -> Optional[str]:
        """Get cached type name for a view, or lookup and cache it if not found.

        This avoids repeated registry lookups for the same view across multiple queries.
        """
        # Check cache first
        if view_name in self._type_name_cache:
            return self._type_name_cache[view_name]

        # Lookup and cache the type name
        type_name = None
        try:
            type_class = self._get_type_for_view(view_name)
            if hasattr(type_class, "__name__"):
                type_name = type_class.__name__
        except Exception:
            # If we can't get the type, continue without type name
            pass

        # Cache the result (including None for failed lookups)
        self._type_name_cache[view_name] = type_name
        return type_name

    def _projects_for_view(self, info: Any, view_name: str) -> bool:
        """Whether info's selection describes the rows of view_name.

        False when info's field returns another type: a resolver reading a view to
        build some other object (``return NotePage(notes=await db.find("v_note"))``,
        or a mutation's success type). Its selection would project the rows onto
        the wrong fields, so the rows are read whole. True when that can't be told.
        """
        type_name = self._get_cached_type_name(view_name)
        return_type = getattr(info, "return_type", None)
        schema = getattr(info, "schema", None)
        if not type_name or return_type is None or schema is None:
            return True
        view_type = schema.get_type(type_name)
        if view_type is None:
            return True

        from graphql import get_named_type, is_abstract_type

        named = get_named_type(return_type)
        if named is view_type:
            return True
        if is_abstract_type(named):
            return view_type in schema.get_possible_types(named)
        return False

    def _resolver_row_type(self, info: Any, view_name: str) -> type | None:
        """The class to build view_name's rows as, when info selects a field resolver.

        None when it selects none: the rows go out as Rust writes them. A field
        resolver (``@fraiseql.field``, ``@fraiseql.dataloader_field``) of the type
        or of a type below it runs with the row as ``self``, so graphql-core has
        to complete typed objects.
        """
        from fraiseql.core.field_resolvers import python_type, selects_field_resolver

        if not selects_field_resolver(info):
            return None
        row_type = _type_registry.get(view_name) or python_type(
            info.schema, getattr(info, "return_type", None)
        )
        if row_type is None or not hasattr(row_type, "from_dict"):
            logger.warning(
                "%s selects a field resolver, but no type is registered for %r "
                "(@fraiseql.type(sql_source=%r)): the rows go out as the view has "
                "them, and the field resolver is not run.",
                getattr(info, "field_name", view_name),
                view_name,
                view_name,
            )
            return None
        return row_type

    def _adopt_session_context(self, request_context: Mapping[str, Any]) -> None:
        """Copy the request values that session variables are read from.

        :meth:`_set_session_variables` reads this repository's own context, which the
        FastAPI integration builds from configuration only. This copies the built-in
        keys (``tenant_id``, ``contact_id``, ``user_id``, ``roles``) and every key mapped
        in ``config.session_variables`` from the request context. ``user`` is left out:
        in the FastAPI context it is the ``UserContext`` object, not an id.
        """
        keys = set(_SESSION_CONTEXT_KEYS)
        config = self.context.get("config")
        if config and hasattr(config, "session_variables"):
            keys.update(config.session_variables)
        for key in keys:
            if key in request_context:
                self.context[key] = request_context[key]

    def _session_settings(self) -> list[tuple[str, str]]:
        """Map this repository's context to ``(variable, value)`` session settings.

        The built-ins come first: ``app.tenant_id``, ``app.contact_id`` (falling back to
        ``user``), ``app.user_id`` and ``app.is_super_admin``. Every key mapped in
        ``config.session_variables`` follows (issue #310). A ``None`` value counts as
        absent.
        """
        context = self.context
        settings: list[tuple[str, str]] = []

        def add(variable: str, value: Any) -> None:
            if value is not None:
                settings.append((variable, str(value)))

        add("app.tenant_id", context.get("tenant_id"))
        contact_id = context.get("contact_id")
        add("app.contact_id", context.get("user") if contact_id is None else contact_id)
        add("app.user_id", context.get("user_id"))

        # Row-Level Security flag. Without roles in context it is false: fail closed.
        roles = context.get("roles")
        if roles is not None or context.get("user_id") is not None:
            add("app.is_super_admin", "true" if _has_super_admin_role(roles) else "false")

        config = context.get("config")
        if config and hasattr(config, "session_variables"):
            for context_key, variable in config.session_variables.items():
                add(variable, context.get(context_key))

        return settings

    async def _set_session_variables(
        self, cursor_or_conn: Any, extra_settings: list[tuple[str, str]] | None = None
    ) -> None:
        """Set this context's PostgreSQL session variables in a single round trip.

        Every setting from :meth:`_session_settings`, then ``fraiseql.started_at``, is
        applied with ``set_config(name, value, true)``, the function form of
        ``SET LOCAL``: each value lasts until the end of the current transaction. They
        go out as one ``SELECT`` whose names and values are bind parameters.

        ``fraiseql.started_at`` is last so its timestamp is taken as close as possible
        to the query that follows. SQL functions can compute elapsed time via:
            clock_timestamp() - current_setting('fraiseql.started_at', true)::timestamptz

        Args:
            cursor_or_conn: Either a psycopg cursor or an asyncpg connection
            extra_settings: ``(name, value)`` settings applied first, the same way
                (``statement_timeout`` for :meth:`_session_connection`)
        """
        settings = [*(extra_settings or []), *self._session_settings()]
        params = [part for setting in settings for part in setting]

        # Check if this is a cursor (psycopg) or connection (asyncpg)
        is_cursor = hasattr(cursor_or_conn, "execute") and hasattr(cursor_or_conn, "fetchone")
        if is_cursor:
            calls = ["set_config(%s, %s, true)"] * len(settings)
        else:
            calls = [f"set_config(${i}, ${i + 1}, true)" for i in range(1, len(params), 2)]
        statement = "SELECT " + ", ".join([*calls, _STARTED_AT_SETTING])

        if not params:
            await cursor_or_conn.execute(statement)
        elif is_cursor:
            await cursor_or_conn.execute(statement, params)
        else:
            await cursor_or_conn.execute(statement, *params)

    @asynccontextmanager
    async def _session_connection(self) -> AsyncIterator[AsyncConnection]:
        """Check out a pool connection with this context's session variables set on it.

        ``statement_timeout`` (from ``query_timeout``) goes first, in the same
        statement. The settings are transaction-local. A pool connection is not in
        autocommit, so they open the transaction the caller's query then runs in,
        which ends when the connection goes back to the pool. Nothing extra is sent
        when there is no timeout and the context maps no session variable.
        """
        async with self._pool.connection() as conn:
            timeout = self._statement_timeout_settings()
            if self._session_settings():
                async with conn.cursor() as cursor:
                    await self._set_session_variables(cursor, timeout)
            elif timeout:
                await conn.execute(
                    "SELECT set_config(%s, %s, true)", [part for pair in timeout for part in pair]
                )
            yield conn

    def _statement_timeout_settings(self) -> list[tuple[str, str]]:
        """``statement_timeout`` from ``query_timeout`` (seconds), unless it is unset or 0."""
        if not self.query_timeout:
            return []
        return [("statement_timeout", f"{int(self.query_timeout * 1000)}ms")]

    def _jsonb_key_paths(
        self, view_name: str, jsonb_column: str | None, kwargs: Mapping[str, Any]
    ) -> set[tuple[str, tuple[str, ...]]]:
        """``(JSONB column, key path)`` of each JSONB key the query filters or sorts on.

        Paths are spelled as the SQL looks them up: snake_case, as ``where`` and
        ``order_by`` convert every field name before extracting it.
        """
        paths: set[tuple[str, tuple[str, ...]]] = set()

        where = kwargs.get("where")
        if where:
            table_columns = None
            if view_name in _table_metadata:
                table_columns = _table_metadata[view_name].get("columns")
            try:
                clauses = [self._normalize_where(where, view_name, table_columns)]
            except Exception:
                clauses = []  # the query itself reports an unusable where
            while clauses:
                clause = clauses.pop()
                paths.update(
                    (condition.target_column, tuple(condition.jsonb_path))
                    for condition in clause.conditions
                    if condition.lookup_strategy == "jsonb_path" and condition.jsonb_path
                )
                clauses.extend(clause.nested_clauses)
                if clause.not_clause is not None:
                    clauses.append(clause.not_clause)

        order_by = kwargs.get("order_by")
        if order_by and jsonb_column is not None:
            from fraiseql.sql.where.operators.vectors import VECTOR_DISTANCE_OPERATORS

            try:
                order_set = self._resolve_order_by_set(order_by, view_name)
            except Exception:
                order_set = None
            native_columns = _sort_native_columns(
                view_name,
                jsonb_column,
                kwargs.get("native_dimensions"),
                aggregated=bool(kwargs.get("group_by")),
                order_set=order_set,
            )
            column_mapping = _view_column_mapping(view_name) or None
            for instruction in getattr(order_set, "instructions", ()):
                if instruction._flat_column(native_columns, column_mapping) is not None:
                    continue
                path = instruction.field.split(".")
                if instruction.value is not None and path[-1] in VECTOR_DISTANCE_OPERATORS:
                    path = path[:-1]  # 'embedding.cosine_distance' sorts on 'embedding'
                paths.add((jsonb_column, tuple(path)))

        return paths

    async def _warn_on_camel_case_keys(
        self,
        conn: AsyncConnection,
        view_name: str,
        jsonb_column: str | None,
        kwargs: Mapping[str, Any],
    ) -> None:
        """In development, warn when a view's JSONB spells a filtered key in camelCase.

        ``where`` and ``order_by`` read ``data ->> 'created_at'``. A view built
        with ``jsonb_build_object('createdAt', ...)`` has no such key, so the
        filter matches nothing and the sort does nothing, without an error. The
        first query on each multi-word key probes one row of the view for the
        camelCase key without the snake_case one, and logs a warning if so.
        Every key is probed once per process; outside development, never.
        """
        config = self.context.get("config")
        if getattr(config, "environment", None) != "development":
            return

        from psycopg.sql import Identifier, Literal

        from fraiseql.utils.casing import to_camel_case

        probes = []
        for column, path in self._jsonb_key_paths(view_name, jsonb_column, kwargs):
            for depth, key in enumerate(path):
                probe = (view_name, column, path[:depth], key)
                if "_" in key.strip("_") and probe not in _camel_case_key_probes:
                    _camel_case_key_probes.add(probe)
                    probes.append(probe)
        if not probes:
            return

        # NULL (no such parent object) reads as "no warning"
        checks = [
            SQL("{obj} ? {camel} AND NOT {obj} ? {snake}").format(
                obj=SQL("({} #> {})").format(Identifier(column), Literal(list(parent))),
                camel=Literal(to_camel_case(key)),
                snake=Literal(key),
            )
            for _, column, parent, key in probes
        ]
        statement = SQL("SELECT {} FROM {} LIMIT 1").format(
            SQL(", ").join(checks), qualified_identifier(view_name)
        )
        try:
            # A savepoint inside the query's transaction: a failed probe rolls
            # back alone and leaves the query to run.
            async with conn.transaction(), conn.cursor() as cursor:
                await cursor.execute(statement)
                row = await cursor.fetchone()
        except Exception:
            logger.debug("camelCase key probe failed for %s", view_name, exc_info=True)
            return

        for (_, column, parent, key), camel_only in zip(probes, row or (), strict=False):
            if camel_only:
                logger.warning(
                    "View %r has the JSONB key %r in %s but not %r, the key where and "
                    "orderBy on %r look up: they match nothing. Build the view's JSONB "
                    "with snake_case keys (jsonb_build_object(%r, ...)).",
                    view_name,
                    ".".join((*parent, to_camel_case(key))),
                    column,
                    key,
                    ".".join((*parent, key)),
                    key,
                )

    async def run(self, query: DatabaseQuery) -> list[dict[str, object]]:
        """Execute a SQL query using a connection from the pool.

        Args:
            query: SQL statement, parameters, and fetch flag.

        Returns:
            List of rows as dictionaries if `fetch_result` is True, else an empty list.
        """
        try:
            async with (
                self._pool.connection() as conn,
                conn.cursor(row_factory=dict_row) as cursor,
            ):
                # Set statement timeout for this query
                if self.query_timeout:
                    # Use literal value, not prepared statement parameters
                    # PostgreSQL doesn't support parameters in SET LOCAL
                    timeout_ms = int(self.query_timeout * 1000)
                    await cursor.execute(
                        f"SET LOCAL statement_timeout = '{timeout_ms}ms'",
                    )

                # Set session variables from context
                await self._set_session_variables(cursor)

                # Handle statement execution based on type and parameter presence
                if isinstance(query.statement, Composed) and not query.params:
                    # Composed objects without params have only embedded literals
                    # This fixes the "%r" placeholder bug from WHERE clause generation
                    await cursor.execute(query.statement)
                elif isinstance(query.statement, (Composed, SQL)) and query.params:
                    # Composed/SQL objects with params - pass parameters normally
                    # This handles legitimate cases like SQL.format() with remaining placeholders
                    await cursor.execute(query.statement, query.params)
                elif isinstance(query.statement, SQL):
                    # SQL objects without params execute directly
                    await cursor.execute(query.statement)
                else:
                    # String statements use parameters normally
                    await cursor.execute(query.statement, query.params)
                if query.fetch_result:
                    return await cursor.fetchall()
                return []
        except Exception as e:
            logger.exception("❌ Database error executing query")

            # Log query timeout specifically
            error_msg = str(e)
            if "statement timeout" in error_msg or "canceling statement" in error_msg:
                security_logger = get_security_logger()
                security_logger.log_query_timeout(
                    user_id=self.context.get("user_id"),
                    execution_time=self.query_timeout,
                    metadata={
                        "error": str(e),
                        "query_type": "database_query",
                    },
                )

            raise

    async def run_in_transaction(
        self,
        func: Callable[..., Awaitable[T]],
        *args: object,
        **kwargs: object,
    ) -> T:
        """Run a user function inside a transaction with a connection from the pool.

        The given `func` must accept the connection as its first argument.
        On exception, the transaction is rolled back.

        Example:
            async def do_stuff(conn):
                await conn.execute("...")
                return ...

            await repo.run_in_transaction(do_stuff)

        Returns:
            Result of the function, if successful.
        """
        async with self._pool.connection() as conn, conn.transaction():
            return await func(conn, *args, **kwargs)

    def get_pool(self) -> AsyncConnectionPool:
        """Expose the underlying connection pool."""
        return self._pool

    async def execute_function(
        self,
        function_name: str,
        input_data: dict[str, object],
    ) -> dict[str, object]:
        """Execute a PostgreSQL function and return the result.

        Args:
            function_name: Fully qualified function name (e.g., 'graphql.create_user')
            input_data: Dictionary to pass as JSONB to the function

        Returns:
            The function's result: the JSON object a ``RETURNS jsonb`` function
            returned, or the row of a function with OUT parameters or a composite
            result (such as ``mutation_response``). ``{}`` when it returns no row.
        """
        import json

        # Check if this is psycopg pool or asyncpg pool
        if hasattr(self._pool, "connection"):
            # psycopg pool
            async with (
                self._pool.connection() as conn,
                conn.cursor(row_factory=dict_row) as cursor,
            ):
                # Set statement timeout for this query
                if self.query_timeout:
                    # Use literal value, not prepared statement parameters
                    # PostgreSQL doesn't support parameters in SET LOCAL
                    timeout_ms = int(self.query_timeout * 1000)
                    await cursor.execute(
                        f"SET LOCAL statement_timeout = '{timeout_ms}ms'",
                    )

                # Set session variables from context
                await self._set_session_variables(cursor)

                # Validate function name to prevent SQL injection
                if not function_name.replace("_", "").replace(".", "").isalnum():
                    msg = f"Invalid function name: {function_name}"
                    raise ValueError(msg)

                await cursor.execute(
                    f"SELECT * FROM {function_name}(%s::jsonb)",
                    (json.dumps(input_data),),
                )
                result = await cursor.fetchone()
                return _function_result(function_name, result)
        else:
            # asyncpg pool
            async with self._pool.acquire() as conn:
                # Set up JSON codec for asyncpg
                await conn.set_type_codec(
                    "jsonb",
                    encoder=json.dumps,
                    decoder=json.loads,
                    schema="pg_catalog",
                )
                # Validate function name to prevent SQL injection
                if not function_name.replace("_", "").replace(".", "").isalnum():
                    msg = f"Invalid function name: {function_name}"
                    raise ValueError(msg)

                result = await conn.fetchrow(
                    f"SELECT * FROM {function_name}($1::jsonb)",
                    input_data,  # Pass the dict directly, asyncpg will encode it
                )
                return _function_result(function_name, dict(result) if result else None)

    async def execute_function_with_context(
        self,
        function_name: str,
        context_args: list[object],
        input_data: dict[str, object],
    ) -> dict[str, object]:
        """Execute a PostgreSQL function with context parameters.

        Args:
            function_name: Fully qualified function name (e.g., 'app.create_location')
            context_args: List of context arguments (e.g., [tenant_id, user_id])
            input_data: Dictionary to pass as JSONB to the function

        Returns:
            Dictionary result from the function (mutation_result type)
        """
        import json

        # Validate function name to prevent SQL injection
        if not function_name.replace("_", "").replace(".", "").isalnum():
            msg = f"Invalid function name: {function_name}"
            raise ValueError(msg)

        # Build parameter placeholders
        param_count = len(context_args) + 1  # +1 for the JSONB parameter

        # Check if this is psycopg pool or asyncpg pool
        if hasattr(self._pool, "connection"):
            # psycopg pool
            if context_args:
                placeholders = ", ".join(["%s"] * len(context_args)) + ", %s::jsonb"
            else:
                placeholders = "%s::jsonb"
            params = [*list(context_args), json.dumps(input_data)]

            async with (
                self._pool.connection() as conn,
                conn.cursor(row_factory=dict_row) as cursor,
            ):
                # Set statement timeout for this query
                if self.query_timeout:
                    # Use literal value, not prepared statement parameters
                    # PostgreSQL doesn't support parameters in SET LOCAL
                    timeout_ms = int(self.query_timeout * 1000)
                    await cursor.execute(
                        f"SET LOCAL statement_timeout = '{timeout_ms}ms'",
                    )

                # Set session variables from context
                await self._set_session_variables(cursor)

                await cursor.execute(
                    f"SELECT * FROM {function_name}({placeholders})",
                    tuple(params),
                )
                result = await cursor.fetchone()
                return _function_result(function_name, result)
        else:
            # asyncpg pool
            if context_args:
                placeholders = (
                    ", ".join([f"${i + 1}" for i in range(len(context_args))])
                    + f", ${param_count}::jsonb"
                )
            else:
                placeholders = "$1::jsonb"
            params = [*list(context_args), input_data]

            async with self._pool.acquire() as conn:
                # Set up JSON codec for asyncpg
                await conn.set_type_codec(
                    "jsonb",
                    encoder=json.dumps,
                    decoder=json.loads,
                    schema="pg_catalog",
                )

                # Set session variables from context
                await self._set_session_variables(conn)

                result = await conn.fetchrow(
                    f"SELECT * FROM {function_name}({placeholders})",
                    *params,
                )
                return _function_result(function_name, dict(result) if result else None)

    async def find(
        self, view_name: str, field_name: str | None = None, info: Any = None, **kwargs: Any
    ) -> RustResponseBytes:
        """Find records using unified Rust-first pipeline.

        PostgreSQL → Rust → HTTP (zero Python string operations).

        Args:
            view_name: Database table/view name
            field_name: GraphQL field name for response wrapping
            info: Optional GraphQL resolve info for field selection
            **kwargs: Query parameters (where, limit, offset, order_by, group_by, aggregations).
                A string ``order_by`` is column names only (``"created_at DESC, id"``);
                anything else in a string raises ``ValueError``.

        Returns:
            RustResponseBytes ready for HTTP response
        """
        # Auto-extract info from context if not explicitly provided
        if info is None and "graphql_info" in self.context:
            info = self.context["graphql_info"]

        # where/order_by/limit/offset the client passed to a list query whose
        # resolver doesn't take them (fraiseql adds them to every list query).
        # What the caller passes explicitly wins.
        if info is not None:
            from fraiseql.gql.list_arguments import held_list_arguments

            for name, value in held_list_arguments(info, view_name).items():
                kwargs.setdefault(name, value)

        # Extract mandatory_filters before any dispatch path (#344)
        mandatory_filters = self._consume_mandatory_filters(kwargs)
        mandatory_parts, mandatory_params = (
            _make_mandatory_conditions(mandatory_filters) if mandatory_filters else ([], [])
        )

        # 1. Extract field paths and build field selections from GraphQL info
        field_paths = None
        field_selections_json = None
        row_type = None
        if info and self._projects_for_view(info, view_name):
            from fraiseql.core.ast_parser import extract_field_paths_from_info
            from fraiseql.core.selection_tree import named_object_type, rust_field_selections
            from fraiseql.utils.casing import to_snake_case

            field_path_objects = extract_field_paths_from_info(info, transform_path=to_snake_case)
            # A selected field resolver needs typed rows, not Rust's
            row_type = self._resolver_row_type(info, view_name)
            # Convert from list[FieldPath] to list[list[str]] for Rust (backward compatibility)
            if field_path_objects:
                field_paths = [fp.path for fp in field_path_objects]

                # The selection Rust projects the rows on. A view without a
                # registered type is read as the type the field returns.
                parent_type = self._get_cached_type_name(view_name) or named_object_type(
                    getattr(info, "return_type", None)
                )
                if parent_type and info.schema and row_type is None:
                    field_selections_json = rust_field_selections(
                        field_path_objects,
                        info.schema,
                        parent_type,
                        by_alias=_response_goes_out_as_is(info),
                    )

                    # Store field selections in context for nested resolvers
                    # This allows nested_field_resolver to apply field filtering to embedded JSONB
                    if hasattr(info, "context") and isinstance(info.context, dict):
                        if "_fraiseql_field_selections" not in info.context:
                            info.context["_fraiseql_field_selections"] = {}

                        # Store by parent type name for nested resolver lookup
                        info.context["_fraiseql_field_selections"][parent_type] = {
                            "selections": field_selections_json,
                            "paths": field_paths,
                        }

        # 2. Get JSONB column from cached metadata (NO sample query!)
        jsonb_column = None  # default to None (use row_to_json)
        if view_name in _table_metadata:
            metadata = _table_metadata[view_name]
            # For hybrid tables with JSONB data, always use the data column
            if metadata.get("has_jsonb_data", False):
                jsonb_column = metadata.get("jsonb_column") or "data"
            elif "jsonb_column" in metadata:
                jsonb_column = metadata["jsonb_column"]

        # 2b. Auto-aggregation: derive group_by/aggregations from metadata (#322)
        if not kwargs.get("group_by") and field_paths and view_name in _table_metadata:
            agg_meta = _table_metadata[view_name].get("aggregation")
            if agg_meta:
                result = _derive_auto_aggregation(field_paths, agg_meta)
                if result is not None:
                    (
                        kwargs["group_by"],
                        kwargs["aggregations"],
                        native_dims,
                        _agg_mapping,
                    ) = result
                    if native_dims:
                        kwargs["native_dimensions"] = native_dims
                    # Both declarations feed one resolver (#467), so GROUP BY
                    # reads the same merged mapping the WHERE rewrite does —
                    # otherwise column_mapping= would work in WHERE and silently
                    # no-op in the one place the mechanism already worked.
                    native_dim_mapping = _view_column_mapping(view_name)
                    if native_dim_mapping:
                        kwargs["native_dimension_mapping"] = native_dim_mapping
                    native_meas = agg_meta.get("native_measures")
                    if native_meas:
                        kwargs["native_measures"] = native_meas

        # 3. Build SQL query
        # When group_by is used, the output structure differs from the view,
        # so Rust-side field projection must be skipped (#319)
        if kwargs.get("group_by"):
            field_paths = None
            field_selections_json = None

        # 2c. Partial-period UNION ALL dispatch (#341)
        # When a coarse view has fine_grain_view metadata AND the query has a date
        # lower bound, route through _build_partial_period_union_query instead of
        # the standard _build_find_query.
        use_union_all = False
        upper_bound_exclusive = None
        if kwargs.get("group_by") and view_name in _table_metadata:
            agg_meta = _table_metadata[view_name].get("aggregation") or {}
            fine_grain_view = agg_meta.get("fine_grain_view")
            time_grain_column = agg_meta.get("time_grain_column")
            time_grain_trunc = agg_meta.get("time_grain_trunc")
            if fine_grain_view and time_grain_column and time_grain_trunc:
                where_obj = kwargs.get("where")
                if where_obj is not None:
                    table_columns = (
                        _table_metadata[view_name].get("columns")
                        if view_name in _table_metadata
                        else None
                    )
                    try:
                        where_clause_for_pp = self._normalize_where(
                            where_obj, view_name, table_columns
                        )
                        from fraiseql.partial_period import (
                            _extract_lower_date_bound,
                            _extract_upper_date_bound,
                        )

                        # The builder re-encodes the bounds as per-branch AND
                        # literals, so it may only rewrite a bound that is itself a
                        # top-level conjunct. `_extract_lower_date_bound` already
                        # ignores nested clauses; OR-joined top-level conditions
                        # have to be excluded here, or `date >= X OR status = 'a'`
                        # would become `date in [branch] AND status = 'a'` and drop
                        # every row that matched on the date alone (#468).
                        lower_bound = (
                            _extract_lower_date_bound(where_clause_for_pp, time_grain_column)
                            if where_clause_for_pp.logical_op == "AND"
                            else None
                        )
                        if lower_bound is not None:
                            use_union_all = True
                            # Honour the upper bound (lte/lt) symmetrically so a
                            # bounded range does not run through to today (#341).
                            upper_bound_exclusive = _extract_upper_date_bound(
                                where_clause_for_pp, time_grain_column
                            )
                    except Exception:
                        pass

        if use_union_all:
            # Everything but the time-grain bounds (those are encoded per-branch in
            # the UNION builder), plus mandatory_filters as FieldConditions (#344).
            # One construction site: rebuilding the clause from its conditions alone
            # is what dropped every OR/NOT group (#468).
            from fraiseql.partial_period import _build_extra_where
            from fraiseql.where_clause import FieldCondition

            mandatory_fc = [
                FieldCondition(
                    field_path=[col],
                    operator="eq",
                    value=val,
                    lookup_strategy="sql_column",
                    target_column=col,
                )
                for col, val in (mandatory_filters or {}).items()
            ]
            extra_where = _build_extra_where(where_clause_for_pp, time_grain_column, mandatory_fc)

            # Collect kwargs that affect the query structure
            union_group_by = kwargs.get("group_by") or []
            union_aggregations = kwargs.get("aggregations") or {}
            union_native_dims = kwargs.get("native_dimensions") or set()
            union_native_measures = kwargs.get("native_measures")
            union_native_dim_mapping = kwargs.get("native_dimension_mapping")
            union_jsonb_col = jsonb_column or "data"
            union_order_by = self._resolve_order_by_set(kwargs.get("order_by"), view_name)

            query = _build_partial_period_union_query(
                coarse_view=view_name,
                fine_grain_view=fine_grain_view,
                time_grain_column=time_grain_column,
                time_grain_trunc=time_grain_trunc,
                lower_bound=lower_bound,
                group_by=union_group_by,
                aggregations=union_aggregations,
                native_dimensions=union_native_dims,
                native_measures=union_native_measures,
                native_dimension_mapping=union_native_dim_mapping,
                jsonb_col=union_jsonb_col,
                extra_where=extra_where,
                upper_bound_exclusive=upper_bound_exclusive,
                order_by=union_order_by,
            )
        else:
            # Inject mandatory conditions for _build_where_clause consumption (#344)
            kwargs["_mandatory_parts"] = mandatory_parts
            kwargs["_mandatory_params"] = mandatory_params
            query = self._build_find_query(
                view_name,
                field_paths=field_paths,
                info=info,
                jsonb_column=jsonb_column,
                **kwargs,
            )

        # 4. Get type name for Rust transformation
        type_name = self._get_cached_type_name(view_name)

        # Extract field_name from info if not explicitly provided
        if not field_name and info and hasattr(info, "field_name"):
            field_name = info.field_name
        # A root field's response passes through as is: key it as the client asked
        field_name = _root_response_key(info) or field_name

        # 5. Execute via Rust pipeline (ALWAYS)
        # Check if this is part of a multi-field query to use field-only mode
        include_wrapper = True
        if info and hasattr(info, "context") and isinstance(info.context, dict):
            include_wrapper = not info.context.get("__has_multiple_root_fields__", False)

        async with self._session_connection() as conn:
            await self._warn_on_camel_case_keys(conn, view_name, jsonb_column, kwargs)
            if row_type is not None:
                # graphql-core completes these, running the selected field resolvers
                return await _typed_find_rows(conn, query, row_type)
            result = await execute_via_rust_pipeline(
                conn,
                query.statement,
                query.params,
                field_name or view_name,  # Use view_name as default field_name
                type_name,
                is_list=True,
                field_paths=field_paths,  # NEW: Pass field paths for Rust-side projection!
                field_selections=field_selections_json,  # NEW: Pass field selections with aliases!
                include_graphql_wrapper=include_wrapper,  # Field-only mode for multi-field
                # Sent as is, the response holds the selected fields only; else
                # graphql-core reads each object's __typename (unions, interfaces)
                inject_typename=not _response_goes_out_as_is(info),
            )

            # Store RustResponseBytes in context for direct path
            if info and hasattr(info, "context"):
                if "_rust_response" not in info.context:
                    info.context["_rust_response"] = {}
                info.context["_rust_response"][field_name or view_name] = result

            return result

    async def find_one(
        self, view_name: str, field_name: str | None = None, info: Any = None, **kwargs: Any
    ) -> RustResponseBytes | None:
        """Find single record using unified Rust-first pipeline.

        Args:
            view_name: Database table/view name
            field_name: GraphQL field name for response wrapping
            info: Optional GraphQL resolve info
            **kwargs: Query parameters: ``where`` and ``mandatory_filters`` (column
                equality, e.g. ``mandatory_filters={"id": id}``). A bare filter such
                as ``id=id`` raises TypeError.

        Returns:
            RustResponseBytes for non-null results, None for null results (no record found)

        Note:
            When no record is found, Rust returns {"data":{"field":[]}}. This method
            detects that pattern and returns None to match Python/GraphQL semantics.
        """
        # Auto-extract info from context if not explicitly provided
        if info is None and "graphql_info" in self.context:
            info = self.context["graphql_info"]

        # Extract mandatory_filters before it reaches kwargs (#344)
        mandatory_filters = self._consume_mandatory_filters(kwargs)
        if mandatory_filters:
            mandatory_parts, mandatory_params = _make_mandatory_conditions(mandatory_filters)
            kwargs["_mandatory_parts"] = mandatory_parts
            kwargs["_mandatory_params"] = mandatory_params

        # 1. Extract field paths and build field selections from GraphQL info
        field_paths = None
        field_selections_json = None
        row_type = None
        if info and self._projects_for_view(info, view_name):
            from fraiseql.core.ast_parser import extract_field_paths_from_info
            from fraiseql.core.selection_tree import named_object_type, rust_field_selections
            from fraiseql.utils.casing import to_snake_case

            field_path_objects = extract_field_paths_from_info(info, transform_path=to_snake_case)
            # A selected field resolver needs a typed row, not Rust's
            row_type = self._resolver_row_type(info, view_name)
            # Convert from list[FieldPath] to list[list[str]] for Rust (backward compatibility)
            if field_path_objects:
                field_paths = [fp.path for fp in field_path_objects]

                # The selection Rust projects the row on. A view without a
                # registered type is read as the type the field returns.
                parent_type = self._get_cached_type_name(view_name) or named_object_type(
                    getattr(info, "return_type", None)
                )
                if parent_type and info.schema and row_type is None:
                    field_selections_json = rust_field_selections(
                        field_path_objects,
                        info.schema,
                        parent_type,
                        by_alias=_response_goes_out_as_is(info),
                    )

        # 2. Get JSONB column from cached metadata
        jsonb_column = None  # default to None (use row_to_json)
        if view_name in _table_metadata:
            metadata = _table_metadata[view_name]
            # For hybrid tables with JSONB data, always use the data column
            if metadata.get("has_jsonb_data", False):
                jsonb_column = metadata.get("jsonb_column") or "data"
            elif "jsonb_column" in metadata:
                jsonb_column = metadata["jsonb_column"]

        # 3. Build query (automatically adds LIMIT 1)
        query = self._build_find_one_query(
            view_name,
            field_paths=field_paths,
            info=info,
            jsonb_column=jsonb_column,
            **kwargs,
        )

        # 4. Get type name
        type_name = self._get_cached_type_name(view_name)

        # Extract field_name from info if not explicitly provided
        if not field_name and info and hasattr(info, "field_name"):
            field_name = info.field_name
        # A root field's response passes through as is: key it as the client asked
        field_name = _root_response_key(info) or field_name

        # 5. Execute via Rust pipeline (ALWAYS)
        # Check if this is part of a multi-field query to use field-only mode
        include_wrapper = True
        if info and hasattr(info, "context") and isinstance(info.context, dict):
            include_wrapper = not info.context.get("__has_multiple_root_fields__", False)

        async with self._session_connection() as conn:
            await self._warn_on_camel_case_keys(conn, view_name, jsonb_column, kwargs)
            if row_type is not None:
                # graphql-core completes it, running the selected field resolvers
                rows = await _typed_find_rows(conn, query, row_type)
                return rows[0] if rows else None
            result = await execute_via_rust_pipeline(
                conn,
                query.statement,
                query.params,
                field_name or view_name,  # Use view_name as default field_name
                type_name,
                is_list=False,
                field_paths=field_paths,  # NEW: Pass field paths for Rust-side projection!
                field_selections=field_selections_json,  # NEW: Pass field selections with aliases!
                include_graphql_wrapper=include_wrapper,  # Field-only mode for multi-field
                # Sent as is, the response holds the selected fields only; else
                # graphql-core reads each object's __typename (unions, interfaces)
                inject_typename=not _response_goes_out_as_is(info),
            )

            # In field-only mode (multi-field queries, include_wrapper=False),
            # execute_via_rust_pipeline returns a plain dict/list instead of
            # RustResponseBytes. _is_rust_response_null() only understands
            # RustResponseBytes (it reads .bytes), so branch on the result type to
            # avoid "'dict' object has no attribute 'bytes'" (#448).
            if isinstance(result, RustResponseBytes):
                # Rust returns {"data":{"field":[]}} for null, we convert to Python None
                if _is_rust_response_null(result):
                    return None

                # Store RustResponseBytes in context for direct path
                if info and hasattr(info, "context"):
                    if "_rust_response" not in info.context:
                        info.context["_rust_response"] = {}
                    info.context["_rust_response"][field_name or view_name] = result

                return result

            # Field-only mode: dict = found record; [] = not found (Rust's null sentinel).
            return None if result == [] else result

    async def _view_shape(self, view_name: str) -> tuple[set[str] | None, str | None]:
        """``(columns, JSONB column)`` of a view, for the read helpers below.

        A registered view answers from its registration, as ``find`` reads it
        (columns ``None`` when it registered none). An unregistered one is read
        from the catalog, once per repository: its columns, and ``data`` as its
        JSONB column when it has a ``jsonb`` column of that name. ``(None, None)``
        when the catalog doesn't know the view.
        """
        metadata = _table_metadata.get(view_name)
        if metadata is not None:
            if metadata.get("has_jsonb_data", False):
                jsonb_column = metadata.get("jsonb_column") or "data"
            else:
                jsonb_column = metadata.get("jsonb_column")
            columns = metadata.get("columns")
            return (set(columns) if columns else None), jsonb_column

        shapes: dict[str, tuple[set[str] | None, str | None]] = self.__dict__.setdefault(
            "_view_shapes", {}
        )
        if view_name not in shapes:
            from psycopg.rows import tuple_row

            names: set[str] = set()
            jsonb_column = None
            try:
                async with (
                    self._pool.connection() as conn,
                    conn.cursor(row_factory=tuple_row) as cursor,
                ):
                    await cursor.execute(
                        "SELECT attname, atttypid = 'jsonb'::regtype FROM pg_attribute "
                        "WHERE attrelid = to_regclass(%s) AND attnum > 0 AND NOT attisdropped",
                        (view_name,),
                    )
                    for name, is_jsonb in await cursor.fetchall():
                        names.add(name)
                        if name == "data" and is_jsonb:
                            jsonb_column = "data"
            except Exception:
                logger.debug("Could not read the columns of %s", view_name, exc_info=True)
                names = set()
            shapes[view_name] = (names or None, jsonb_column)
        return shapes[view_name]

    async def _helper_where(self, view_name: str, kwargs: dict[str, Any]) -> tuple[list, list]:
        """WHERE parts and parameters of a read helper (count, sum, aggregate...).

        Merges ``mandatory_filters``, then builds ``where`` as ``find`` does. On an
        unregistered view with a JSONB ``data`` column, ``where`` looks up the
        fields that aren't columns of the view in ``data``.
        """
        mandatory_filters = self._consume_mandatory_filters(kwargs)
        if mandatory_filters:
            parts, params = _make_mandatory_conditions(mandatory_filters)
            kwargs["_mandatory_parts"] = parts
            kwargs["_mandatory_params"] = params
        if kwargs.get("where") and view_name not in _table_metadata:
            columns, jsonb_column = await self._view_shape(view_name)
            if jsonb_column is not None and columns is not None:
                kwargs["_table_columns"] = columns
        return self._build_where_clause(view_name, **kwargs)

    async def _field_sql(
        self, view_name: str, field: str, *, numeric: bool = False
    ) -> tuple[Composed, bool]:
        """The SQL of a read helper's ``field``, and whether it is read from JSONB.

        A column of the view is read as is. On a view with a JSONB column (a
        registered one, or ``data`` on an unregistered one), any other field is
        the key of that name: ``data -> 'amount'``, or ``(data ->> 'amount')::numeric``
        with ``numeric``. When the view's columns are unknown, only ``id`` counts
        as a column.
        """
        from psycopg.sql import Identifier, Literal

        columns, jsonb_column = await self._view_shape(view_name)
        is_column = field == jsonb_column or (
            field in columns if columns is not None else field == "id"
        )
        if jsonb_column is None or is_column:
            return Composed([Identifier(field)]), False
        if numeric:
            template = SQL("({} ->> {})::numeric")
        else:
            template = SQL("({} -> {})")
        return template.format(Identifier(jsonb_column), Literal(field)), True

    async def _extreme(
        self, view_name: str, field: str, function: str, kwargs: dict[str, Any]
    ) -> Any:
        """``min`` / ``max``: ``MIN``/``MAX`` of a column, the first JSON value in order.

        PostgreSQL has no ``MIN(jsonb)``. A JSONB field's values are ordered as
        jsonb orders them (numbers by value, strings as text), and its JSON
        nulls and missing keys are left out, as ``MIN`` leaves out NULL.
        """
        from psycopg.sql import SQL, Composed

        field_sql, in_jsonb = await self._field_sql(view_name, field)
        where_parts, params = await self._helper_where(view_name, kwargs)
        view = qualified_identifier(view_name)
        if in_jsonb:
            where_parts = [*where_parts, SQL("jsonb_typeof({}) <> 'null'").format(field_sql)]
            direction = SQL("ASC" if function == "MIN" else "DESC")
            query = Composed(
                [
                    SQL("SELECT {} FROM {}").format(field_sql, view),
                    _where_sql(where_parts),
                    SQL(" ORDER BY 1 {} LIMIT 1").format(direction),
                ]
            )
        else:
            query = Composed(
                [
                    SQL("SELECT {}({}) FROM {}").format(SQL(function), field_sql, view),
                    _where_sql(where_parts),
                ]
            )

        async with self._session_connection() as conn, conn.cursor() as cursor:
            await cursor.execute(query, params or None)
            result = await cursor.fetchone()
            return result[0] if result else None

    async def count(
        self,
        view_name: str,
        **kwargs: Any,
    ) -> int:
        """Count records in a view with optional filtering.

        This method provides a clean API for count queries, returning a simple integer
        count instead of GraphQL response bytes. Uses the same WHERE clause logic as
        find() for consistency.

        Args:
            view_name: Database table/view name
            **kwargs: Query parameters (where, tenant_id, etc.)

        Returns:
            Integer count of matching records

        Example:
            count = await db.count("v_users", where={"status": {"eq": "active"}})
            total = await db.count("v_products")
            tenant_count = await db.count("v_orders", mandatory_filters={"tenant_id": "tenant-123"})
        """
        from psycopg.sql import SQL, Composed

        where_parts, params = await self._helper_where(view_name, kwargs)

        table_identifier = qualified_identifier(view_name)

        # Build COUNT(*) query
        query_parts = [SQL("SELECT COUNT(*) FROM "), table_identifier]

        if where_parts:
            query_parts.append(SQL(" WHERE "))
            query_parts.append(SQL(" AND ").join(where_parts))

        query = Composed(query_parts)

        # Execute query and return count
        async with self._session_connection() as conn, conn.cursor() as cursor:
            if params:
                await cursor.execute(query, params)
            else:
                await cursor.execute(query)
            result = await cursor.fetchone()
            return result[0] if result else 0

    async def paginate(
        self,
        view_name: str,
        *,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        filters: Any = None,
        order_by: str = "id",
        order_direction: str = "ASC",
        include_total: bool = True,
        info: Any = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Page a view Relay-style: ``first``/``after`` forward, ``last``/``before`` back.

        Reads a page with :meth:`find` and the total with :meth:`count`, so
        ``filters`` takes any ``where`` ``find`` takes (a dict or a WhereInput),
        and other keyword arguments (``mandatory_filters``) reach both.

        Args:
            view_name: Database view to page
            first: Number of rows after ``after`` (20 when neither first nor last is given)
            after: Cursor of the row the page starts after
            last: Number of rows before ``before``
            before: Cursor of the row the page ends before
            filters: ``where`` filter for the page and the total
            order_by: Field the rows are ordered and the cursors made from; its
                values must be unique
            order_direction: ``"ASC"`` or ``"DESC"``
            include_total: Whether to count the rows ``filters`` matches
            info: GraphQL resolve info, passed to :meth:`find`
            **kwargs: Passed to :meth:`find` and :meth:`count`

        Returns:
            ``{"edges": [{"node": row, "cursor": str}], "page_info": {...},
            "total_count": int | None}``, with each row keyed as GraphQL answers
            it; ``create_connection(result, NodeType)`` makes it a ``Connection``.

        Example:
            result = await db.paginate("v_post", first=20, after=cursor, order_by="created_at")
        """
        import base64
        import json

        if first is not None and last is not None:
            raise ValueError("Cannot specify both 'first' and 'last'")
        if (first is not None and first < 0) or (last is not None and last < 0):
            raise ValueError("'first' and 'last' must be non-negative")
        direction = order_direction.upper()
        if direction not in ("ASC", "DESC"):
            raise ValueError("order_direction must be 'ASC' or 'DESC'")
        backward = last is not None
        size = last if backward else (first if first is not None else 20)

        def decode(cursor: str) -> Any:
            try:
                return json.loads(base64.b64decode(cursor.encode(), validate=True))
            except ValueError as e:
                raise ValueError(f"Invalid cursor: {cursor!r}") from e

        # The page reads toward ``before`` when going back: reverse the order
        ascending = (direction == "ASC") != backward
        conditions: list[Any] = []
        if filters:
            if hasattr(filters, "_to_whereinput_dict"):
                filters = filters._to_whereinput_dict()
            conditions.append(filters)
        if after is not None:
            op = "gt" if direction == "ASC" else "lt"
            conditions.append({order_by: {op: decode(after)}})
        if before is not None:
            op = "lt" if direction == "ASC" else "gt"
            conditions.append({order_by: {op: decode(before)}})
        where: Any = None
        if len(conditions) == 1:
            where = conditions[0]
        elif conditions:
            where = {"AND": conditions}

        result = await self.find(
            view_name,
            info=info,
            where=where,
            order_by={order_by: "ASC" if ascending else "DESC"},
            limit=size + 1,
            **dict(kwargs),
        )
        if isinstance(result, RustResponseBytes):
            # find keeps its response for the router to send as is; this page
            # isn't the response
            resolve_info = info if info is not None else self.context.get("graphql_info")
            stored = getattr(resolve_info, "context", None)
            if isinstance(stored, dict) and isinstance(stored.get("_rust_response"), dict):
                responses = stored["_rust_response"]
                for key in [k for k, v in responses.items() if v is result]:
                    del responses[key]
            data = result.to_json().get("data") or {}
            rows = next(iter(data.values()), None) or []
        else:
            rows = result or []

        has_more = len(rows) > size
        rows = list(rows[:size])
        if backward:
            rows.reverse()

        from fraiseql.utils.casing import to_camel_case

        keys = (to_camel_case(order_by), order_by)
        edges = []
        for row in rows:
            value = next((row[k] for k in keys if k in row), None)
            cursor = base64.b64encode(json.dumps(value).encode()).decode()
            edges.append({"node": row, "cursor": cursor})

        total_count = None
        if include_total:
            total_count = await self.count(view_name, where=filters or None, **dict(kwargs))

        page_info = {
            "has_next_page": before is not None if backward else has_more,
            "has_previous_page": has_more if backward else after is not None,
            "start_cursor": edges[0]["cursor"] if edges else None,
            "end_cursor": edges[-1]["cursor"] if edges else None,
            "total_count": total_count,
        }
        return {"edges": edges, "page_info": page_info, "total_count": total_count}

    async def exists(
        self,
        view_name: str,
        **kwargs: Any,
    ) -> bool:
        """Check if any records exist matching the filter.

        More efficient than count() > 0 for existence checks.
        Uses EXISTS() SQL query for optimal performance.

        Args:
            view_name: Database table/view name (e.g., "v_users", "v_orders")
            **kwargs: Query parameters:
                - where: dict - WHERE clause filters (e.g., {"email": {"eq": "test@example.com"}})
                - tenant_id: UUID - Filter by tenant_id
                - Any other parameters supported by _build_where_clause()

        Returns:
            True if at least one record exists, False otherwise

        Example:
            # Check if email exists
            exists = await db.exists("v_users", where={"email": {"eq": "test@example.com"}})

            # Check if tenant has orders
            has_orders = await db.exists(
                "v_orders", mandatory_filters={"tenant_id": tenant_id}
            )

            # Check with multiple filters
            exists = await db.exists(
                "v_users",
                where={"email": {"eq": "test@example.com"}, "status": {"eq": "active"}}
            )
        """
        from psycopg.sql import SQL, Composed

        where_parts, params = await self._helper_where(view_name, kwargs)

        table_identifier = qualified_identifier(view_name)

        # Build EXISTS query
        query_parts = [SQL("SELECT EXISTS(SELECT 1 FROM "), table_identifier]

        if where_parts:
            query_parts.append(SQL(" WHERE "))
            query_parts.append(SQL(" AND ").join(where_parts))

        query_parts.append(SQL(")"))
        query = Composed(query_parts)

        # Execute query
        async with self._session_connection() as conn, conn.cursor() as cursor:
            if params:
                await cursor.execute(query, params)
            else:
                await cursor.execute(query)
            result = await cursor.fetchone()
            return bool(result[0]) if result else False

    async def sum(
        self,
        view_name: str,
        field: str,
        **kwargs: Any,
    ) -> float:
        """Sum a numeric field.

        Args:
            view_name: Database table/view name (e.g., "v_orders")
            field: Field name to sum (e.g., "amount", "quantity")
            **kwargs: Query parameters (where, tenant_id, etc.)

        Returns:
            Sum as float (returns 0.0 if no records)

        Example:
            # Total revenue
            total = await db.sum("v_orders", "amount")

            # Total for completed orders
            total = await db.sum(
                "v_orders",
                "amount",
                where={"status": {"eq": "completed"}}
            )

            # Total for tenant
            total = await db.sum(
                "v_orders", "amount", mandatory_filters={"tenant_id": tenant_id}
            )
        """
        from psycopg.sql import SQL, Composed

        field_sql, _ = await self._field_sql(view_name, field, numeric=True)
        where_parts, params = await self._helper_where(view_name, kwargs)
        query = Composed(
            [
                SQL("SELECT COALESCE(SUM({}), 0) FROM {}").format(
                    field_sql, qualified_identifier(view_name)
                ),
                _where_sql(where_parts),
            ]
        )

        async with self._session_connection() as conn, conn.cursor() as cursor:
            await cursor.execute(query, params or None)
            result = await cursor.fetchone()
            return float(result[0]) if result and result[0] is not None else 0.0

    async def avg(
        self,
        view_name: str,
        field: str,
        **kwargs: Any,
    ) -> float:
        """Average of a numeric field.

        Args:
            view_name: Database table/view name
            field: Field name to average
            **kwargs: Query parameters (where, tenant_id, etc.)

        Returns:
            Average as float (returns 0.0 if no records)

        Example:
            # Average order value
            avg_order = await db.avg("v_orders", "amount")

            # Average for completed orders
            avg_order = await db.avg(
                "v_orders",
                "amount",
                where={"status": {"eq": "completed"}}
            )
        """
        from psycopg.sql import SQL, Composed

        field_sql, _ = await self._field_sql(view_name, field, numeric=True)
        where_parts, params = await self._helper_where(view_name, kwargs)
        query = Composed(
            [
                SQL("SELECT COALESCE(AVG({}), 0) FROM {}").format(
                    field_sql, qualified_identifier(view_name)
                ),
                _where_sql(where_parts),
            ]
        )

        async with self._session_connection() as conn, conn.cursor() as cursor:
            await cursor.execute(query, params or None)
            result = await cursor.fetchone()
            return float(result[0]) if result and result[0] is not None else 0.0

    async def min(
        self,
        view_name: str,
        field: str,
        **kwargs: Any,
    ) -> Any:
        """Minimum value of a field.

        Args:
            view_name: Database table/view name
            field: Field name to get minimum value
            **kwargs: Query parameters (where, tenant_id, etc.)

        Returns:
            Minimum value (type depends on field), or None if no records

        Example:
            # Lowest product price
            min_price = await db.min("v_products", "price")

            # Earliest order date
            first_order = await db.min("v_orders", "created_at")
        """
        return await self._extreme(view_name, field, "MIN", kwargs)

    async def max(
        self,
        view_name: str,
        field: str,
        **kwargs: Any,
    ) -> Any:
        """Maximum value of a field.

        Args:
            view_name: Database table/view name
            field: Field name to get maximum value
            **kwargs: Query parameters (where, tenant_id, etc.)

        Returns:
            Maximum value (type depends on field), or None if no records

        Example:
            # Highest product price
            max_price = await db.max("v_products", "price")

            # Latest order date
            last_order = await db.max("v_orders", "created_at")
        """
        return await self._extreme(view_name, field, "MAX", kwargs)

    async def distinct(
        self,
        view_name: str,
        field: str,
        **kwargs: Any,
    ) -> list[Any]:
        """Get distinct values for a field.

        Args:
            view_name: Database table/view name
            field: Field name to get distinct values
            **kwargs: Query parameters (where, tenant_id, etc.)

        Returns:
            List of unique values (sorted)

        Example:
            # Get all categories
            categories = await db.distinct("v_products", "category")
            # Returns: ["books", "clothing", "electronics"]

            # Get statuses for tenant
            statuses = await db.distinct(
                "v_orders", "status", mandatory_filters={"tenant_id": tenant_id}
            )
            # Returns: ["cancelled", "completed", "pending"]
        """
        from psycopg.sql import SQL, Composed

        field_sql, in_jsonb = await self._field_sql(view_name, field)
        if in_jsonb:
            # A JSON null and a missing key are one value, as NULL is for a column
            field_sql = SQL("NULLIF({}, 'null'::jsonb)").format(field_sql)
        where_parts, params = await self._helper_where(view_name, kwargs)
        query = Composed(
            [
                SQL("SELECT DISTINCT {} FROM {}").format(
                    field_sql, qualified_identifier(view_name)
                ),
                _where_sql(where_parts),
                SQL(" ORDER BY 1"),
            ]
        )

        async with self._session_connection() as conn, conn.cursor() as cursor:
            await cursor.execute(query, params or None)
            results = await cursor.fetchall()
            return [row[0] for row in results] if results else []

    async def pluck(
        self,
        view_name: str,
        field: str,
        **kwargs: Any,
    ) -> list[Any]:
        """Extract a single field from matching records.

        More efficient than find() when you only need one field.

        Args:
            view_name: Database table/view name
            field: Field name to extract
            **kwargs: ``where``, ``mandatory_filters``, ``limit`` and ``offset``
                (no ``order_by``: the values come in the database's order)

        Returns:
            List of field values (not full objects)

        Example:
            # Get all user IDs
            user_ids = await db.pluck("v_users", "id")
            # Returns: [uuid1, uuid2, uuid3, ...]

            # Get emails for active users
            emails = await db.pluck(
                "v_users",
                "email",
                where={"status": {"eq": "active"}}
            )
            # Returns: ["user1@example.com", "user2@example.com", ...]

            # Get product names with limit
            names = await db.pluck("v_products", "name", limit=10)
        """
        from psycopg.sql import SQL, Composed, Literal

        limit = kwargs.pop("limit", None)
        offset = kwargs.pop("offset", None)

        field_sql, _ = await self._field_sql(view_name, field)
        where_parts, params = await self._helper_where(view_name, kwargs)
        query_parts = [
            SQL("SELECT {} FROM {}").format(field_sql, qualified_identifier(view_name)),
            _where_sql(where_parts),
        ]

        # Bound as literals, like find(): a string here is a value, never SQL.
        if limit is not None:
            query_parts.extend([SQL(" LIMIT "), Literal(limit)])

        if offset is not None:
            query_parts.extend([SQL(" OFFSET "), Literal(offset)])

        query = Composed(query_parts)

        async with self._session_connection() as conn, conn.cursor() as cursor:
            await cursor.execute(query, params or None)
            results = await cursor.fetchall()
            return [row[0] for row in results] if results else []

    async def aggregate(
        self,
        view_name: str,
        aggregations: dict[str, str],
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Perform multiple aggregations in a single query.

        The expressions are SQL, written into the query as they are (only the
        result names are quoted): pass constants from your code, never text
        from a request. ``find(group_by=..., aggregations=...)`` takes
        ``FUNC(field)`` checked against an allowlist instead.

        Args:
            view_name: Database table/view name
            aggregations: Dict mapping result names to SQL aggregation expressions
                (trusted input only)
            **kwargs: Query parameters (where, tenant_id, etc.)

        Returns:
            Dict with aggregation results as Python values

        Example:
            # Multiple aggregations in one query
            stats = await db.aggregate(
                "v_orders",
                aggregations={
                    "total_revenue": "SUM(amount)",
                    "avg_order": "AVG(amount)",
                    "max_order": "MAX(amount)",
                    "order_count": "COUNT(*)",
                },
                where={"status": {"eq": "completed"}}
            )
            # Returns: {
            #     "total_revenue": 125000.50,
            #     "avg_order": 250.00,
            #     "max_order": 1500.00,
            #     "order_count": 500
            # }
        """
        from psycopg.sql import SQL, Composed, Identifier

        if not aggregations:
            return {}

        where_parts, params = await self._helper_where(view_name, kwargs)

        table_identifier = qualified_identifier(view_name)

        # Build SELECT clause with all aggregations. The expressions are SQL the
        # caller writes; the result names are quoted.
        select_clause = SQL(", ").join(
            SQL("{} AS {}").format(SQL(expr), Identifier(name))
            for name, expr in aggregations.items()
        )

        # Build query
        query_parts = [SQL("SELECT "), select_clause, SQL(" FROM "), table_identifier]

        if where_parts:
            query_parts.append(SQL(" WHERE "))
            query_parts.append(SQL(" AND ").join(where_parts))

        query = Composed(query_parts)

        # Execute query
        async with self._session_connection() as conn, conn.cursor() as cursor:
            if params:
                await cursor.execute(query, params)
            else:
                await cursor.execute(query)
            result = await cursor.fetchone()

            if not result:
                return dict.fromkeys(aggregations.keys())

            # Map column names to values
            column_names = [desc[0] for desc in cursor.description]
            return dict(zip(column_names, result, strict=True))

    async def batch_exists(
        self,
        view_name: str,
        ids: list[Any],
        field: str = "id",
        **kwargs: Any,
    ) -> dict[Any, bool]:
        """Check existence of multiple records in a single query.

        Args:
            view_name: Database table/view name
            ids: List of IDs to check for existence
            field: Field name to check against (default: "id")
            **kwargs: Additional query parameters (tenant_id, etc.)

        Returns:
            Dict mapping each ID to boolean existence status

        Example:
            # Check if multiple users exist
            results = await db.batch_exists("v_users", [user_id1, user_id2, user_id3])
            # Returns: {user_id1: True, user_id2: False, user_id3: True}

            # Check by custom field
            results = await db.batch_exists("v_users", ["user1", "user2"], field="username")
        """
        from psycopg.sql import SQL, Composed, Identifier

        if not ids:
            return {}

        mandatory_filters = self._consume_mandatory_filters(kwargs)
        if mandatory_filters:
            m_parts, m_params = _make_mandatory_conditions(mandatory_filters)
            kwargs["_mandatory_parts"] = m_parts
            kwargs["_mandatory_params"] = m_params

        where_parts, where_params = self._build_where_clause(view_name, **kwargs)

        table_identifier = qualified_identifier(view_name)

        # Build query to select existing IDs
        query_parts = [SQL("SELECT "), Identifier(field), SQL(" FROM "), table_identifier]

        if where_parts:
            query_parts.append(SQL(" WHERE "))
            query_parts.append(SQL(" AND ").join(where_parts))
            query_parts.append(SQL(" AND "))
        else:
            query_parts.append(SQL(" WHERE "))

        # Add IN clause for the IDs (using Identifier for field to prevent SQL injection)
        if len(ids) == 1:
            # Single ID - use equality
            query_parts.extend([Identifier(field), SQL(" = %s")])
        else:
            # Multiple IDs - use IN clause
            placeholders = ", ".join(["%s"] * len(ids))
            query_parts.extend([Identifier(field), SQL(f" IN ({placeholders})")])

        query = Composed(query_parts)

        # Execute query
        async with self._session_connection() as conn, conn.cursor() as cursor:
            await cursor.execute(query, where_params + ids)
            results = await cursor.fetchall()

            # Extract existing IDs
            existing_ids = {row[0] for row in results} if results else set()

            # Build result dict
            return {id_val: (id_val in existing_ids) for id_val in ids}

    def _normalize_where(
        self,
        where: dict | Any,
        view_name: str,
        table_columns: set[str] | None = None,
    ) -> WhereClause:
        """Normalize WHERE clause to canonical WhereClause representation.

        This is the single entry point for WHERE normalization, handling both
        dict and WhereInput formats. Automatically converts GraphQL camelCase
        field names to database snake_case column names.

        Args:
            where: WHERE clause (dict or WhereInput object)
                  Field names can be camelCase (GraphQL) or snake_case (database)
            view_name: Table/view name for metadata lookup
            table_columns: Set of actual table column names

        Returns:
            Canonical WhereClause representation

        Raises:
            TypeError: If where is not a supported type

        Examples:
            # CamelCase input (GraphQL style) - automatically converted
            where = {"ipAddress": {"eq": "192.168.1.1"}}
            # Converted internally to: {"ip_address": {"eq": "..."}}

            # Snake_case input (already correct) - preserved as-is
            where = {"ip_address": {"eq": "192.168.1.1"}}

            # Deep nesting with mixed case - all levels converted
            where = {"machine": {"network": {"ipAddress": {"eq": "..."}}}}
        """
        # Already normalized
        if isinstance(where, WhereClause):
            return where

        jsonb_column = "data"
        if view_name in _table_metadata:
            metadata = _table_metadata[view_name]
            if metadata.get("has_jsonb_data", False):
                jsonb_column = metadata.get("jsonb_column") or "data"

        result: WhereClause | None = None

        # Dict-based WHERE
        if isinstance(where, dict):
            result = normalize_dict_where(where, view_name, table_columns, jsonb_column)
            if result is None:
                raise ValueError(f"normalize_dict_where returned None for {where!r}")

        # WhereInput-based WHERE
        elif hasattr(where, "_to_whereinput_dict"):
            result = normalize_whereinput(where, view_name, table_columns, jsonb_column)
            if result is None:
                raise ValueError(f"normalize_whereinput returned None for {where!r}")

        else:
            # Try to convert dataclass WhereInput objects to dict
            # (for dynamically created WhereInput types without _to_whereinput_dict method)
            from dataclasses import asdict, is_dataclass

            if is_dataclass(where):
                # Convert dataclass to dict, filtering out None values
                where_dict = {
                    field_name: field_value
                    for field_name, field_value in asdict(where).items()
                    if field_value is not None and field_value != {}
                }

                if where_dict:  # Only process if there are non-empty values
                    result = normalize_dict_where(
                        where_dict, view_name, table_columns, jsonb_column
                    )
                    if result is None:
                        raise ValueError(f"normalize_dict_where returned None for {where_dict!r}")

        if result is None:
            # FIX: Always raise error for unsupported types, never return None
            raise TypeError(
                f"WHERE clause must be dict, WhereClause, or WhereInput object. "
                f"Got: {type(where).__name__}"
            )

        result = _apply_view_column_mapping(result, view_name, table_columns)
        annotate_temporal_casts(
            result, _type_registry.get(view_name) or getattr(where, "_target_class", None)
        )
        return result

    def _build_where_clause(self, view_name: str, **kwargs: Any) -> tuple[list[Any], list[Any]]:
        """Build WHERE clause parts from kwargs.

        New architecture:
            1. Extract where parameter
            2. Normalize to WhereClause (single code path)
            3. Generate SQL from WhereClause
            4. Process remaining kwargs

        Returns:
            Tuple of (where_parts, params)
        """
        # Extract mandatory conditions (injected by find/find_one/count/exists)
        mandatory_parts = kwargs.pop("_mandatory_parts", [])
        mandatory_params = kwargs.pop("_mandatory_params", [])
        # The view's columns, when the caller read them (_helper_where)
        known_columns = kwargs.pop("_table_columns", None)

        where_parts = list(mandatory_parts)
        all_params = list(mandatory_params)

        # Extract where parameter
        where_obj = kwargs.pop("where", None)

        if where_obj:
            # Get table columns for normalization
            # CRITICAL: table_columns must be provided for hybrid table FK detection
            table_columns = None

            if known_columns is not None:
                table_columns = known_columns
            # Then try registered metadata
            elif view_name in _table_metadata:
                metadata = _table_metadata[view_name]
                if "columns" in metadata:
                    table_columns = metadata.get("columns")
                if not table_columns:
                    logger.warning(
                        f"No table_columns registered for {view_name} - "
                        f"FK detection may be disabled. Call register_type_for_view()."
                    )

            # SINGLE CODE PATH: Normalize to WhereClause
            try:
                where_clause = self._normalize_where(where_obj, view_name, table_columns)

                # Generate SQL from WhereClause
                sql, params = where_clause.to_sql()

                if sql:
                    all_params.extend(params)
                    where_parts.append(sql)

                    logger.debug(
                        f"WHERE clause built from {type(where_obj).__name__}",
                        extra={
                            "view_name": view_name,
                            "conditions": len(where_clause.conditions),
                            "fk_optimizations": sum(
                                1
                                for c in where_clause.conditions
                                if c.lookup_strategy == "fk_column"
                            ),
                        },
                    )
            except Exception:
                logger.exception(f"WHERE normalization failed for {view_name}")
                raise

        # Guard against unrecognised kwargs (#344)
        if kwargs:
            msg = (
                f"_build_where_clause received unexpected keyword arguments: "
                f"{set(kwargs)}. Use mandatory_filters={{col: val}} for equality filters."
            )
            raise TypeError(msg)

        return where_parts, all_params

    def _extract_type(self, field_type: type) -> Optional[type]:
        """Extract the actual type from Optional, Union, etc."""
        origin = get_origin(field_type)
        if origin is Union:
            args = get_args(field_type)
            # Filter out None type
            non_none_args = [arg for arg in args if arg is not type(None)]
            if non_none_args:
                return non_none_args[0]
        return field_type if origin is None else None

    def _row_json(self, view_name: str) -> SQL | Composed:
        """The JSON of a row of a view without a JSONB column: ``row_to_json(t)``.

        row_to_json writes a pgvector ``vector`` (or ``halfvec``) column through
        its text output, the string ``"[0.1,0.2]"``. That text is a JSON array, so
        the columns the type reads as ``list[float]`` are re-read as JSON when
        they hold such a string; an array column comes out the same either way.
        A ``bit`` column, whose distance operators the docs put on a
        ``list[float]`` field too, stays the string ``"0011"``, which isn't JSON.
        """
        from psycopg.sql import Literal

        columns = self._float_list_columns(view_name)
        if not columns:
            return SQL("row_to_json(t)")
        entries = SQL(", ").join(
            SQL(
                "{col}, CASE WHEN left(to_jsonb(t) ->> {col}, 1) = '[' "
                "AND jsonb_typeof(to_jsonb(t) -> {col}) = 'string' "
                "THEN (to_jsonb(t) ->> {col})::jsonb ELSE to_jsonb(t) -> {col} END"
            ).format(col=Literal(column))
            for column in columns
        )
        return SQL("(to_jsonb(t) || jsonb_build_object({}))").format(entries)

    def _float_list_columns(self, view_name: str) -> list[str]:
        """Columns of view_name that its registered type reads as ``list[float]``."""
        try:
            type_class = self._get_type_for_view(view_name)
        except NotImplementedError:
            return []
        fields = getattr(type_class, "__gql_fields__", None) or {}
        hints = getattr(type_class, "__gql_type_hints__", None) or {}
        known_columns = _table_metadata.get(view_name, {}).get("columns") or None

        columns = []
        for name, field in fields.items():
            field_type = getattr(field, "field_type", None) or hints.get(name)
            if get_origin(field_type) in (Union, types.UnionType):
                field_type = next((a for a in get_args(field_type) if a is not type(None)), None)
            is_float_list = is_float_vector_type(field_type) or (
                get_origin(field_type) is list and get_args(field_type) == (float,)
            )
            if is_float_list and (known_columns is None or name in known_columns):
                columns.append(name)
        return columns

    def _get_type_for_view(self, view_name: str) -> type:
        """Get the type class for a given view name."""
        # Check the global type registry
        if view_name in _type_registry:
            return _type_registry[view_name]

        # Try to find type by convention (remove _view suffix and check)
        type_name = view_name.replace("_view", "")
        for registered_view, type_class in _type_registry.items():
            if registered_view.lower().replace("_", "") == type_name.lower().replace("_", ""):
                return type_class

        # Not an error: find() asks for every view, and a view needs no registered type
        available_views = list(_type_registry.keys())
        logger.debug("No type registered for view %s", view_name)
        raise NotImplementedError(
            f"Type registry lookup for {view_name} not implemented. "
            f"Available views: {available_views}. Registry size: {len(_type_registry)}",
        )

    def _resolve_order_by_set(self, order_by: Any, view_name: str | None = None) -> Any | None:
        """Normalise any accepted ``order_by`` shape to an ``OrderBySet``.

        Three shapes reach the repository — an ``OrderBySet``, a GraphQL
        ``OrderByInput`` and dict/list input — and both the single-statement
        ORDER BY and the partial-period UNION need the resolved instructions.

        Returns:
            The ``OrderBySet``, or None for a falsy value or a shape with no
            instructions to read (a string, a list of column names that
            ``_build_find_query`` parses with ``_order_by_string_sql``).
        """
        if not order_by:
            return None

        order_set = order_by
        if isinstance(order_set, tuple):
            # ("created_at", "DESC") is one sort key; a tuple of keys is a list.
            is_one_key = len(order_set) <= 2 and isinstance(order_set[0], str)
            order_set = [order_set] if is_one_key else list(order_set)
        if not hasattr(order_set, "to_sql"):
            if hasattr(order_set, "_to_sql_order_by"):
                order_set = order_set._to_sql_order_by(config=self.context.get("config"))
            elif isinstance(order_set, (dict, list)):
                # List format: [{"age": "ASC"}, {"name": "DESC"}] - from GraphQL
                # Dict format: {"age": "ASC"} - single field, nested paths allowed
                from fraiseql.sql.graphql_order_by_generator import (
                    _convert_order_by_input_to_sql,
                )

                # The dict and list shapes carry field names and nothing else,
                # so the view's registered type is what tells the collation
                # resolver which of them are text (#482). An unregistered view
                # resolves to None, which leaves every collation alone.
                order_set = _convert_order_by_input_to_sql(
                    order_set,
                    config=self.context.get("config"),
                    source_type=_type_registry.get(view_name) if view_name else None,
                )
            elif isinstance(order_set, str):
                # A list of column names, which _build_find_query parses
                return None
            else:
                msg = (
                    f"order_by: cannot read {type(order_by).__name__}; use a dict, a list of "
                    "dicts or (field, direction) tuples, or an OrderBySet"
                )
                raise TypeError(msg)

        if not order_set or not hasattr(order_set, "to_sql"):
            return None
        # A datetime / date JSONB key sorts as its instant, not its ISO text,
        # whichever shape it arrived in (the where side does the same).
        if hasattr(order_set, "with_temporal_casts"):
            from fraiseql.sql.graphql_order_by_generator import _source_type_of

            order_set = order_set.with_temporal_casts(
                (_type_registry.get(view_name) if view_name else None) or _source_type_of(order_by)
            )
        return order_set

    def _build_order_by_sql(
        self,
        order_by: Any,
        table_ref: str,
        native_columns: set[str] | None = None,
        column_mapping: dict[str, str] | None = None,
        view_name: str | None = None,
        flat_view: bool = False,
        jsonb_column: str | None = None,
    ) -> tuple[Any | None, bool]:
        """Resolve any accepted ``order_by`` shape to SQL, once, for every shape.

        Three call sites used to render this — an ``OrderBySet``, a GraphQL
        ``OrderByInput``, and dict/list input — and each had to be kept in step
        by hand. One helper means a new resolution rule cannot reach two of the
        three (#467).

        Returns:
            ``(order_sql, needs_t_alias)``. A flat column renders ``t."col"``, so
            the caller must ensure the FROM clause carries that alias; a string
            ``order_by`` (parsed by ``_order_by_string_sql``) reports ``(None, False)``.

        ``flat_view`` is for a view without a JSONB column: it has no document to
        extract from, so each top-level sort field is one of its columns.

        ``native_columns`` are the declared ``native_dimensions``; the view's
        registered columns join them here, once the sort is resolved and its
        collations are known (``_sort_native_columns``).
        """
        order_set = self._resolve_order_by_set(order_by, view_name)
        if order_set is None:
            return None, False
        native_columns = _sort_native_columns(
            view_name, jsonb_column, native_columns, order_set=order_set
        )

        if flat_view:
            native_columns = (native_columns or set()) | {
                instr.field
                for instr in getattr(order_set, "instructions", ())
                if "." not in instr.field
            }

        order_sql = order_set.to_sql(
            table_ref, native_columns=native_columns, column_mapping=column_mapping
        )
        if not order_sql:
            return None, False

        needs_alias = hasattr(order_set, "uses_flat_columns") and order_set.uses_flat_columns(
            native_columns=native_columns, column_mapping=column_mapping
        )
        return order_sql, needs_alias

    def _build_find_query(
        self,
        view_name: str,
        field_paths: list[Any] | None = None,
        info: Any = None,
        jsonb_column: str | None = None,
        **kwargs: Any,
    ) -> DatabaseQuery:
        """Build a SELECT query for finding multiple records.

        Unified Rust-first: always SELECT jsonb_column::text
        Rust handles field projection, not PostgreSQL!

        Args:
            view_name: Name of the view to query
            field_paths: Optional field paths for projection (passed to Rust)
            info: Optional GraphQL resolve info
            jsonb_column: JSONB column name to use
            **kwargs: Query parameters (where, limit, offset, order_by, group_by, aggregations)
        """
        from psycopg.sql import SQL, Composed, Identifier, Literal

        # Convert mandatory_filters to internal parts if passed directly (#344)
        mandatory_filters = self._consume_mandatory_filters(kwargs)
        if mandatory_filters:
            m_parts, m_params = _make_mandatory_conditions(mandatory_filters)
            kwargs["_mandatory_parts"] = m_parts
            kwargs["_mandatory_params"] = m_params

        # Extract special parameters BEFORE passing to _build_where_clause
        limit = kwargs.pop("limit", None)
        offset = kwargs.pop("offset", None)
        order_by = kwargs.pop("order_by", None)
        group_by: list[str] | None = kwargs.pop("group_by", None)
        aggregations: dict[str, str] | None = kwargs.pop("aggregations", None)
        native_dimensions: set[str] = kwargs.pop("native_dimensions", None) or set()
        native_measures: dict[str, str] | None = kwargs.pop("native_measures", None)
        native_dimension_mapping: dict[str, str] | None = kwargs.pop(
            "native_dimension_mapping", None
        )
        # Resolve the declaration once (#467). SELECT/GROUP BY and ORDER BY must
        # render a mapped path identically — PostgreSQL rejects a sort key that is
        # neither grouped nor functionally determined by the grouping, and two
        # expressions for one logical field is exactly how that happens. Falling
        # back to the registration also makes column_mapping= apply to a plain
        # find(), like fk_relationships does.
        if native_dimension_mapping is None:
            native_dimension_mapping = _view_column_mapping(view_name) or None

        if aggregations and not group_by:
            msg = "aggregations requires group_by"
            raise ValueError(msg)

        # Use unified WHERE clause building (includes Issue #124 fix for hybrid tables)
        # This ensures WhereInput nested filters work correctly in all code paths
        where_parts, where_params = self._build_where_clause(view_name, **kwargs)

        # Determine table reference for ORDER BY
        # For JSONB tables, use the column name; for non-JSONB tables, use table alias "t"
        table_ref = jsonb_column if jsonb_column is not None else "t"
        # Native columns sort on t."col": native_dimensions (#337) and the
        # registered table_columns (#609), and the declared mapping covers deep
        # paths (#467).
        # An aggregated query sorts on its SELECT list instead, built below (#610).
        order_sql, order_needs_alias = None, False
        if not group_by:
            order_sql, order_needs_alias = self._build_order_by_sql(
                order_by,
                table_ref,
                native_columns=native_dimensions or None,
                column_mapping=native_dimension_mapping,
                view_name=view_name,
                flat_view=jsonb_column is None,
                jsonb_column=jsonb_column,
            )

        table_identifier = qualified_identifier(view_name)

        # Build SELECT clause — different when GROUP BY + aggregations are used
        if group_by:
            # Choose the field expression builder based on table type
            is_jsonb = jsonb_column is not None
            has_native = (
                bool(native_dimensions) or bool(native_measures) or bool(native_dimension_mapping)
            )
            jsonb_col = jsonb_column or "data"

            def build_field(fp: str) -> SQL | Composed:
                """Build field expression, dispatching native vs JSONB."""
                column = resolve_native_column(
                    fp,
                    native_columns=native_dimensions,
                    column_mapping=native_dimension_mapping,
                    native_measures=native_measures,
                )
                if column is not None:
                    return _build_non_jsonb_field_expr(column, "t")
                if is_jsonb:
                    return _build_jsonb_field_expr(fp, jsonb_col)
                return _build_non_jsonb_field_expr(fp, "t")

            # Build dimension expressions (reused in both SELECT and GROUP BY)
            group_by_exprs: list[SQL | Composed] = [build_field(fp) for fp in group_by]

            # Build entries for nested json_build_object
            entries: list[tuple[str, SQL | Composed]] = []
            for field_path, dim_expr in zip(group_by, group_by_exprs, strict=True):
                entries.append((field_path, dim_expr))

            if aggregations:
                for alias, expr in aggregations.items():
                    func, field = _parse_aggregation_expr(expr)
                    if field == "*":
                        agg_expr = SQL("{}(*)").format(SQL(func))
                    else:
                        field_expr = build_field(field)
                        is_native_field = (
                            resolve_native_column(
                                field,
                                native_columns=native_dimensions,
                                column_mapping=native_dimension_mapping,
                                native_measures=native_measures,
                            )
                            is not None
                        )
                        if is_jsonb and func in _NUMERIC_AGGREGATION_FUNCS and not is_native_field:
                            agg_expr = SQL("{}(({})::{})").format(
                                SQL(func), field_expr, SQL("numeric")
                            )
                        else:
                            agg_expr = SQL("{}({})").format(SQL(func), field_expr)
                    entries.append((alias, agg_expr))

            # Build nested json_build_object from dot-separated paths
            nested_obj = _build_nested_json_object(entries)

            if order_by is not None and not isinstance(order_by, str):
                order_sql = _aggregated_order_sql(
                    self._resolve_order_by_set(order_by, view_name), entries
                )

            # Assemble SELECT ... FROM
            # Add AS t alias for non-JSONB tables, or JSONB tables with native dims
            select_prefix = [SQL("SELECT "), nested_obj, SQL("::text FROM ")]
            if is_jsonb and not has_native:
                query_parts = [*select_prefix, table_identifier]
            else:
                query_parts = [*select_prefix, table_identifier, SQL(" AS t")]
        elif jsonb_column is None:
            # For tables with jsonb_column=None, select all columns as JSON
            # This allows the Rust pipeline to extract individual fields
            query_parts = [
                SQL("SELECT "),
                self._row_json(view_name),
                SQL("::text FROM "),
                table_identifier,
                SQL(" AS t"),
            ]
        else:
            # For JSONB tables, select the JSONB column as text
            target_jsonb_column = jsonb_column or "data"
            query_parts = [
                SQL("SELECT "),
                Identifier(target_jsonb_column),
                SQL("::text FROM "),
                table_identifier,
            ]
            # A flat sort key renders t."col", which needs the alias to exist.
            if order_needs_alias:
                query_parts.append(SQL(" AS t"))

        # Add WHERE clause
        if where_parts:
            where_sql_parts = []
            for part in where_parts:
                if isinstance(part, (SQL, Composed)):
                    where_sql_parts.append(part)
                else:
                    where_sql_parts.append(SQL(part))
            if where_sql_parts:
                query_parts.extend([SQL(" WHERE "), SQL(" AND ").join(where_sql_parts)])

        # Add GROUP BY clause (between WHERE and ORDER BY)
        if group_by:
            query_parts.extend([SQL(" GROUP BY "), SQL(", ").join(group_by_exprs)])

        # Add ORDER BY (resolved above, before the FROM clause needed its alias)
        if order_sql is not None:
            # OrderBySet.to_sql() already includes the "ORDER BY " prefix
            query_parts.append(SQL(" "))
            query_parts.append(order_sql)
        elif isinstance(order_by, str):
            # Column names only, each quoted; anything else raises ValueError.
            query_parts.extend([SQL(" "), _order_by_string_sql(order_by)])

        # Add LIMIT
        if limit is not None:
            query_parts.extend([SQL(" LIMIT "), Literal(limit)])

        # Add OFFSET
        if offset is not None:
            query_parts.extend([SQL(" OFFSET "), Literal(offset)])

        statement = SQL("").join(query_parts)
        return DatabaseQuery(statement=statement, params=where_params, fetch_result=True)

    def _build_find_one_query(
        self,
        view_name: str,
        field_paths: list[Any] | None = None,
        info: Any = None,
        jsonb_column: str | None = None,
        **kwargs: Any,
    ) -> DatabaseQuery:
        """Build a SELECT query for finding a single record."""
        # Force limit=1 for find_one
        kwargs["limit"] = 1
        return self._build_find_query(
            view_name,
            field_paths=field_paths,
            info=info,
            jsonb_column=jsonb_column,
            **kwargs,
        )

    def _build_dict_where_condition(
        self,
        field_name: str,
        operator: str,
        value: Any,
        view_name: str | None = None,
        table_columns: set[str] | None = None,
        jsonb_column: str | None = None,
    ) -> Composed | None:
        """Build a single WHERE condition using FraiseQL's operator strategy system.

        This method now uses the sophisticated operator strategy system instead of
        primitive SQL templates, enabling features like IP address type casting,
        MAC address handling, and other advanced field type detection.

        For hybrid tables (with both regular columns and JSONB data), it determines
        whether to use direct column access or JSONB path based on the actual table structure.

        Args:
            field_name: Database field name (e.g., 'ip_address', 'port', 'status')
            operator: Filter operator (eq, contains, gt, in, etc.)
            value: Filter value
            view_name: Optional view/table name for hybrid table detection
            table_columns: Optional set of actual table columns (for accurate detection)
            jsonb_column: Optional JSONB column name (if set, use JSONB paths for all non-id fields)

        Returns:
            Composed SQL condition with intelligent type casting, or None if operator not supported
        """
        from psycopg.sql import SQL, Composed, Identifier, Literal

        from fraiseql.sql.operators import get_default_registry as get_operator_registry

        try:
            # Get the operator strategy registry (contains the v0.7.1 IP filtering fixes)
            registry = get_operator_registry()

            # Determine if this field is a regular column or needs JSONB path
            use_jsonb_path = False

            # IMPORTANT: Check table_columns FIRST for hybrid tables (Issue #124)
            # For hybrid tables with FK columns, we must use the SQL FK column, not JSONB path
            if table_columns is not None and field_name in table_columns:
                # This field is a real SQL column - never use JSONB path for it
                use_jsonb_path = False
                logger.debug(f"Dict WHERE: Field '{field_name}' is a SQL column, not JSONB path")
            elif jsonb_column:
                # Explicit JSONB column specified - use JSONB paths for non-column fields
                use_jsonb_path = field_name != "id"
            elif table_columns is not None:
                # We have column info, but field is not in columns - check if it's in JSONB
                has_data_column = "data" in table_columns
                use_jsonb_path = has_data_column
            elif view_name:
                # Fall back to heuristic-based detection
                use_jsonb_path = self._should_use_jsonb_path_sync(view_name, field_name)

            if use_jsonb_path:
                # Field is in JSONB data column, use JSONB path
                jsonb_col = jsonb_column or "data"
                path_sql = Composed([Identifier(jsonb_col), SQL(" ->> "), Literal(field_name)])
            else:
                # Field is a regular column, use direct column name
                path_sql = Identifier(field_name)

            # Get the appropriate strategy for this operator
            # field_type=None triggers fallback detection (IP addresses, MAC addresses, etc.)
            strategy = registry.get_strategy(operator, field_type=None)

            if strategy is None:
                # Operator not supported by strategy system, fall back to basic handling
                return self._build_basic_dict_condition(
                    field_name, operator, value, use_jsonb_path=use_jsonb_path
                )

            # Use the strategy to build intelligent SQL with type detection
            # This is where the IP filtering fixes from v0.7.1 are applied
            sql_condition = strategy.build_sql(
                operator=operator,
                value=value,
                path_sql=path_sql,
                field_type=None,
                jsonb_column=jsonb_column if use_jsonb_path else None,
            )

            return sql_condition

        except Exception as e:
            # If strategy system fails, fall back to basic condition building
            logger.warning(f"Operator strategy failed for {field_name} {operator} {value}: {e}")
            return self._build_basic_dict_condition(field_name, operator, value)

    def _build_basic_dict_condition(
        self, field_name: str, operator: str, value: Any, use_jsonb_path: bool = False
    ) -> Composed | None:
        """Fallback method for basic WHERE condition building.

        This provides basic SQL generation when the operator strategy system
        is not available or fails. Used as a safety fallback.
        """
        from psycopg.sql import SQL, Composed, Identifier, Literal

        # Basic operator templates for fallback scenarios
        basic_operators = {
            "eq": lambda path, val: Composed([path, SQL(" = "), Literal(val)]),
            "neq": lambda path, val: Composed([path, SQL(" != "), Literal(val)]),
            "gt": lambda path, val: Composed([path, SQL(" > "), Literal(val)]),
            "gte": lambda path, val: Composed([path, SQL(" >= "), Literal(val)]),
            "lt": lambda path, val: Composed([path, SQL(" < "), Literal(val)]),
            "lte": lambda path, val: Composed([path, SQL(" <= "), Literal(val)]),
            "ilike": lambda path, val: Composed([path, SQL(" ILIKE "), Literal(val)]),
            "like": lambda path, val: Composed([path, SQL(" LIKE "), Literal(val)]),
            "isnull": lambda path, val: Composed(
                [path, SQL(" IS NULL" if val else " IS NOT NULL")]
            ),
        }

        if operator not in basic_operators:
            return None

        # Build path based on whether this is a JSONB field or regular column
        if use_jsonb_path:
            # Use JSONB path for fields in data column
            path_sql = Composed([SQL("data"), SQL(" ->> "), Literal(field_name)])
        else:
            # Use direct column name for regular columns
            path_sql = Identifier(field_name)

        # Generate basic condition
        return basic_operators[operator](path_sql, value)

    def _should_use_jsonb_path_sync(self, view_name: str, field_name: str) -> bool:
        """Check if a field should use JSONB path or direct column access.

        PERFORMANCE OPTIMIZED:
        - Uses metadata from registration time (no DB queries)
        - Single cache lookup per field
        - Fast path for registered tables
        """
        # Fast path: use cached decision if available
        if not hasattr(self, "_field_path_cache"):
            self._field_path_cache = {}

        cache_key = f"{view_name}:{field_name}"
        cached_result = self._field_path_cache.get(cache_key)
        if cached_result is not None:
            return cached_result

        # BEST CASE: Check registration-time metadata first (no DB query needed)
        if view_name in _table_metadata:
            metadata = _table_metadata[view_name]
            columns = metadata.get("columns", set())
            has_jsonb = metadata.get("has_jsonb_data", False)

            # Use JSONB path only if: has data column AND field is not a regular column
            use_jsonb = has_jsonb and field_name not in columns
            self._field_path_cache[cache_key] = use_jsonb
            return use_jsonb

        # Fallback: Use fast heuristic for known patterns
        # PERFORMANCE: This avoids DB queries for common cases
        if not hasattr(self, "_table_has_jsonb"):
            self._table_has_jsonb = {}

        if view_name not in self._table_has_jsonb:
            # Quick pattern matching for known table types
            known_hybrid_patterns = ("jsonb", "hybrid")
            known_regular_patterns = ("test_product", "test_item", "users", "companies", "orders")

            view_lower = view_name.lower()
            if any(p in view_lower for p in known_regular_patterns):
                self._table_has_jsonb[view_name] = False
            elif any(p in view_lower for p in known_hybrid_patterns):
                self._table_has_jsonb[view_name] = True
            else:
                # Conservative default: assume regular table
                self._table_has_jsonb[view_name] = False

        # If no JSONB data column, always use direct access
        if not self._table_has_jsonb[view_name]:
            self._field_path_cache[cache_key] = False
            return False

        # For hybrid tables, use a small set of known regular columns
        # PERFORMANCE: Using frozenset for O(1) lookup
        REGULAR_COLUMNS = frozenset(
            {
                "id",
                "tenant_id",
                "created_at",
                "updated_at",
                "name",
                "status",
                "type",
                "category_id",
                "identifier",
                "is_active",
                "is_featured",
                "is_available",
                "is_deleted",
                "start_date",
                "end_date",
                "created_date",
                "modified_date",
            }
        )

        use_jsonb = field_name not in REGULAR_COLUMNS
        self._field_path_cache[cache_key] = use_jsonb
        return use_jsonb

    def _convert_field_name_to_database(self, field_name: str) -> str:
        """Convert GraphQL field name to database field name.

        Automatically converts camelCase to snake_case while preserving
        existing snake_case names for backward compatibility.

        Args:
            field_name: GraphQL field name (camelCase or snake_case)

        Returns:
            Database field name in snake_case

        Examples:
            'ipAddress' -> 'ip_address'
            'status' -> 'status' (unchanged)
        """
        if not field_name or not isinstance(field_name, str):
            return field_name or ""

        # Preserve existing snake_case for backward compatibility
        if "_" in field_name:
            return field_name

        # Convert camelCase to snake_case
        return to_snake_case(field_name)
