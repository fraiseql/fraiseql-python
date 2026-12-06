"""Issue #613: every scalar marker exported from ``fraiseql.types`` builds.

``fraiseql.types`` exports a marker per scalar (``Money``, ``URL``, ``Date``...).
Each one must build wherever an annotation can appear: an output field, an
optional field, a list field, an ``@fraiseql.input`` field, a query argument,
and a generated ``WhereInput``. The markers are discovered from the package, so
a marker added later without a mapping fails here.
"""

import datetime as dt
import decimal
import inspect
from typing import Any

import pytest
from graphql import GraphQLList, GraphQLNonNull, GraphQLScalarType, get_named_type

import fraiseql
import fraiseql.types as fraiseql_types
from fraiseql import build_fraiseql_schema
from fraiseql.sql import create_graphql_where_input
from fraiseql.types.definitions import ScalarMarker
from fraiseql.types.scalars.graphql_utils import convert_scalar_to_graphql

MARKERS: dict[str, type] = {
    name: obj
    for name in sorted(fraiseql_types.__all__)
    if isinstance(obj := getattr(fraiseql_types, name), type) and issubclass(obj, ScalarMarker)
}


def _holder_schema(markers: dict[str, type]) -> Any:
    """Build a schema that uses each marker in every position an annotation can take."""
    output_fields: dict[str, Any] = {"id": int}
    input_fields: dict[str, Any] = {}
    defaults: dict[str, Any] = {}
    for name, marker in markers.items():
        key = name.lower()
        positions = {key: marker, f"{key}_opt": marker | None, f"{key}_list": list[marker]}
        output_fields |= positions
        input_fields |= positions
        defaults[f"{key}_opt"] = None

    holder = fraiseql.type(sql_source="v_holder")(
        type("Holder", (), {"__annotations__": output_fields})
    )
    holder_input = fraiseql.input(
        type("HolderInput", (), {"__annotations__": input_fields, **defaults})
    )
    holder_where = create_graphql_where_input(holder)

    async def holders(info, **kwargs) -> list:
        return []

    # One argument per marker
    annotations = {
        "filters": holder_input,
        "where": holder_where | None,
        **{f"arg_{name.lower()}": marker | None for name, marker in markers.items()},
    }
    keyword = inspect.Parameter.POSITIONAL_OR_KEYWORD
    holders.__signature__ = inspect.Signature(
        [inspect.Parameter("info", keyword)]
        + [
            inspect.Parameter(arg, keyword, annotation=hint, default=None)
            for arg, hint in annotations.items()
        ]
    )
    holders.__annotations__ = {**annotations, "return": list[holder]}
    return build_fraiseql_schema(query_types=[holder, fraiseql.query(holders)])


def test_markers_are_discovered() -> None:
    assert len(MARKERS) == 53


@pytest.mark.usefixtures("clear_registry")
@pytest.mark.parametrize("name", list(MARKERS))
def test_marker_maps_to_a_scalar(name: str) -> None:
    assert isinstance(convert_scalar_to_graphql(MARKERS[name]), GraphQLScalarType)


@pytest.mark.usefixtures("clear_registry")
@pytest.mark.parametrize("name", list(MARKERS))
def test_marker_builds_in_every_position(name: str) -> None:
    schema = _holder_schema({name: MARKERS[name]})
    scalar = convert_scalar_to_graphql(MARKERS[name])
    key = name.lower()

    holder = schema.get_type("Holder")
    assert get_named_type(holder.fields[key].type) is scalar
    assert isinstance(holder.fields[f"{key}List"].type.of_type, GraphQLList)
    assert not isinstance(holder.fields[f"{key}Opt"].type, GraphQLNonNull)
    holder_input = schema.get_type("HolderInput")
    assert get_named_type(holder_input.fields[key].type) is scalar
    holders = schema.query_type.fields["holders"]
    assert get_named_type(holders.args[f"arg{key.capitalize()}"].type) is scalar
    assert key in schema.get_type("HolderWhereInput").fields


@pytest.mark.usefixtures("clear_registry")
def test_every_marker_in_one_schema() -> None:
    """Every scalar name is unique: one schema holds all the markers together."""
    schema = _holder_schema(MARKERS)

    assert schema.get_type("Holder") is not None


@pytest.mark.usefixtures("clear_registry")
def test_python_dates_and_date_markers_share_their_scalars() -> None:
    @fraiseql.type(sql_source="v_event")
    class Event:
        id: int
        on: dt.date
        on_marker: fraiseql_types.Date
        at: dt.datetime
        at_marker: fraiseql_types.DateTime
        amount: decimal.Decimal

    @fraiseql.query
    async def events(info) -> list[Event]:
        return []

    schema = build_fraiseql_schema(query_types=[Event, events])
    fields = schema.get_type("Event").fields

    assert get_named_type(fields["on"].type) is get_named_type(fields["onMarker"].type)
    assert get_named_type(fields["at"].type) is get_named_type(fields["atMarker"].type)
