"""Null placement in ``order_by``: the direction values that carry it (#631)."""

from typing import Any

import pytest

import fraiseql
from fraiseql.sql.graphql_order_by_generator import (
    OrderByItem,
    _convert_order_by_input_to_sql,
    create_graphql_order_by_input,
)
from fraiseql.sql.order_by_generator import OrderDirection

PLACEMENTS = [
    ("ASC_NULLS_FIRST", "ASC", "FIRST"),
    ("ASC_NULLS_LAST", "ASC", "LAST"),
    ("DESC_NULLS_FIRST", "DESC", "FIRST"),
    ("DESC_NULLS_LAST", "DESC", "LAST"),
]
NAMES = [name for name, _, _ in PLACEMENTS]


def _pairs(order_by: Any) -> list[tuple[str, OrderDirection]]:
    order_set = _convert_order_by_input_to_sql(order_by)
    assert order_set is not None
    return [(instr.field, instr.direction) for instr in order_set.instructions]


class TestOrderDirection:
    def test_graphql_enum_offers_every_placement(self) -> None:
        assert list(OrderDirection.__graphql_type__.values) == ["ASC", "DESC", *NAMES]

    @pytest.mark.parametrize(
        ("name", "base", "nulls"), [("ASC", "ASC", None), ("DESC", "DESC", None), *PLACEMENTS]
    )
    def test_base_and_nulls(self, name: str, base: str, nulls: str | None) -> None:
        direction = OrderDirection[name]
        assert (direction.base, direction.nulls) == (base, nulls)


@pytest.mark.parametrize("name", NAMES)
class TestEveryShapeAcceptsAPlacement:
    @pytest.mark.parametrize(
        "spell",
        [
            lambda name: OrderDirection[name],
            lambda name: name,
            str.lower,  # the enum's value, which GraphQL hands over
            lambda name: name.replace("_", " "),
            lambda name: f"  {name.replace('_', '   ').lower()} ",
        ],
        ids=["enum", "name", "value", "sql", "sql-loose-whitespace"],
    )
    def test_spellings(self, name: str, spell: Any) -> None:
        assert _pairs({"count": spell(name)}) == [("count", OrderDirection[name])]

    @pytest.mark.parametrize(
        ("shape", "field"),
        [
            (lambda d: {"lastSeen": d}, "last_seen"),
            (lambda d: {"profile": {"lastSeen": d}}, "profile.last_seen"),
            (lambda d: [{"lastSeen": d}], "last_seen"),
            (lambda d: [("lastSeen", d)], "last_seen"),
            (lambda d: [OrderByItem(field="last_seen", direction=d)], "last_seen"),
            (lambda d: OrderByItem(field="last_seen", direction=d), "last_seen"),
        ],
        ids=["dict", "nested-dict", "list-of-dicts", "tuple", "list-of-items", "item"],
    )
    def test_shapes(self, name: str, shape: Any, field: str) -> None:
        assert _pairs(shape(name.lower())) == [(field, OrderDirection[name])]

    def test_generated_input(self, name: str) -> None:
        @fraiseql.type
        class Counter:
            count: int

        order_by = create_graphql_order_by_input(Counter)(count=OrderDirection[name])
        assert _pairs(order_by) == [("count", OrderDirection[name])]


@pytest.mark.parametrize(
    "direction",
    ["", "NULLS LAST", "NULLS_LAST", "DESC NULLS", "DESC LAST", "DESC NULLS MIDDLE", "DESC; x"],
)
def test_unreadable_direction_raises_and_lists_the_accepted_values(direction: str) -> None:
    with pytest.raises(ValueError, match="direction") as error:
        _convert_order_by_input_to_sql({"count": direction})
    assert all(name in str(error.value) for name in ["ASC", "DESC", *NAMES])
