"""The SQL a null placement renders to, on every path that sorts (#631)."""

from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock

import pytest

import fraiseql
from fraiseql.caching.repository_integration import _arguments_fingerprint
from fraiseql.cqrs.pagination import PaginationParams
from fraiseql.db import (
    FraiseQLRepository,
    _aggregated_order_sql,
    _build_jsonb_field_expr,
    _union_order_terms,
)
from fraiseql.sql.graphql_order_by_generator import create_graphql_order_by_input
from fraiseql.sql.order_by_generator import OrderBy, OrderBySet, OrderDirection
from fraiseql.sql.sql_generator import build_sql_query

PLACEMENTS = ["ASC_NULLS_FIRST", "ASC_NULLS_LAST", "DESC_NULLS_FIRST", "DESC_NULLS_LAST"]


def _order_by(direction: Any, field: str = "n", **kwargs: Any) -> str:
    return OrderBy(field, direction, **kwargs).to_sql("data").as_string(None)


def _flat(direction: Any) -> str:
    return OrderBy("n", direction).to_sql("data", native_columns={"n"}).as_string(None)


def _aggregated(direction: Any) -> str:
    order_by = OrderBySet([OrderBy("n", direction)])
    order_sql = _aggregated_order_sql(order_by, [("n", _build_jsonb_field_expr("n"))])
    assert order_sql is not None
    return order_sql.as_string(None).removeprefix("ORDER BY ")


def _union(direction: Any) -> str:
    _, terms = _union_order_terms(OrderBySet([OrderBy("n", direction)]), ["n"], {})
    return terms[0].as_string(None)


def _sql_query(order_by: Any) -> str:
    return build_sql_query("v", [], order_by=order_by).as_string(None).split(" ORDER BY ")[1]


# Paths whose expression is the same with and without a placement: a missing
# value is already SQL NULL there, or (aggregated) must stay the grouped expression.
SUFFIX_ONLY: dict[str, tuple[Callable[[Any], str], str]] = {
    "temporal": (lambda d: _order_by(d, temporal_cast="date"), "(data ->> 'n')::date"),
    "collated": (lambda d: _order_by(d, collation="C"), "(data ->> 'n') COLLATE \"C\""),
    "flat": (_flat, '"t"."n"'),
    "aggregated": (_aggregated, "\"data\"->>'n'"),
    "union": (_union, '"u"."s0"'),
    "vector": (
        lambda d: _order_by(d, "e.cosine_distance", value=[1.0]),
        "(\"e\") <=> '[1.0]'::vector",
    ),
    "vector-function": (
        lambda d: _order_by(d, "e.jaccard_distance", value="10"),
        "jaccard_distance(\"e\", '10'::bit(2))",
    ),
    "query-tuples": (lambda d: _sql_query([("n", d)]), "data->>'n'"),
    "query-dict": (lambda d: _sql_query({"n": d}), "data->>'n'"),
    "query-set": (lambda d: _sql_query(OrderBySet([OrderBy("n", d)])), "data->>'n'"),
}
JSONB = {"top-level": ("n", "data -> 'n'"), "nested": ("p.n", "data -> 'p' -> 'n'")}


@pytest.mark.parametrize("path", SUFFIX_ONLY)
@pytest.mark.parametrize("name", ["ASC", "DESC", *PLACEMENTS])
def test_suffix_only_paths(path: str, name: str) -> None:
    render, expression = SUFFIX_ONLY[path]
    assert render(OrderDirection[name]) == f"{expression} {name.replace('_', ' ')}"


@pytest.mark.parametrize("path", JSONB)
@pytest.mark.parametrize("name", ["ASC", "DESC"])
def test_jsonb_without_a_placement_is_the_bare_key(path: str, name: str) -> None:
    field, expression = JSONB[path]
    assert _order_by(OrderDirection[name], field) == f"{expression} {name}"


@pytest.mark.parametrize("path", JSONB)
@pytest.mark.parametrize("name", PLACEMENTS)
def test_jsonb_with_a_placement_reads_json_null_as_sql_null(path: str, name: str) -> None:
    """A JSON null is a value to PostgreSQL: NULLS LAST alone leaves it in the sort."""
    field, expression = JSONB[path]
    expected = f"NULLIF({expression}, 'null'::jsonb) {name.replace('_', ' ')}"
    assert _order_by(OrderDirection[name], field) == expected


@pytest.mark.parametrize("direction", ["desc_nulls_last", "DESC NULLS LAST"])
def test_a_string_direction_renders_like_the_enum(direction: str) -> None:
    assert _order_by(direction) == _order_by(OrderDirection.DESC_NULLS_LAST)
    assert _sql_query([("n", direction)]) == "data->>'n' DESC NULLS LAST"


@pytest.mark.parametrize("direction", ["", "NULLS LAST", "desc; select 1"])
@pytest.mark.parametrize(
    "render", [_order_by, _flat, SUFFIX_ONLY["vector"][0], SUFFIX_ONLY["query-tuples"][0]]
)
def test_an_unreadable_direction_never_reaches_the_sql(
    render: Callable[[Any], str], direction: str
) -> None:
    with pytest.raises(ValueError, match="direction"):
        render(direction)


@pytest.mark.parametrize("direction", ["DESC_NULLS_LAST", "descending", ""])
def test_cursor_pagination_takes_only_asc_or_desc(direction: str) -> None:
    """It compared as DESC and sorted ASC: wrong pages, without an error."""
    with pytest.raises(ValueError, match="order_direction must be 'ASC' or 'DESC'"):
        PaginationParams(order_direction=direction)


@pytest.mark.parametrize("direction", ["asc", "DESC"])
def test_cursor_pagination_takes_either_case(direction: str) -> None:
    assert PaginationParams(order_direction=direction).order_direction == direction.upper()


@pytest.mark.asyncio
async def test_repository_pagination_refuses_a_null_placement() -> None:
    with pytest.raises(ValueError, match="order_direction must be 'ASC' or 'DESC'"):
        await FraiseQLRepository(MagicMock()).paginate("v", order_direction="DESC_NULLS_LAST")


@pytest.mark.parametrize("shape", ["dict", "generated-input"])
def test_each_direction_has_its_own_cache_entry(shape: str) -> None:
    @fraiseql.type
    class Counter:
        n: int

    make: Callable[[Any], Any] = (
        (lambda d: {"n": d.value})
        if shape == "dict"
        else (lambda d: create_graphql_order_by_input(Counter)(n=d))
    )
    prints = {_arguments_fingerprint({"order_by": make(d)}) for d in OrderDirection}
    assert len(prints) == len(OrderDirection)
