"""Issue #613: number-like scalars reject excess digits instead of rounding them.

``Money`` formatted numbers with ``:.4f``, so ``1.23456`` became ``1.2346``
without an error, while the error message promised "up to 4 decimal places".
``Percentage`` (2 places) and ``ExchangeRate`` (8 places) did the same. Each now
rejects a number with more places than it holds. ``Latitude`` and ``Longitude``
serialized a float with ``str``, so a JSONB ``0.00001`` became ``1e-05`` and
failed their own pattern.
"""

from decimal import Decimal

import pytest
from graphql import GraphQLError, GraphQLScalarType

from fraiseql.types import ExchangeRate, Latitude, Longitude, Money, Percentage
from fraiseql.types.scalars import (
    ExchangeRateScalar,
    LatitudeScalar,
    LongitudeScalar,
    MoneyScalar,
    PercentageScalar,
)

# scalar, marker, places it holds, a value with one place too many
FIXED_POINT = [
    (MoneyScalar, Money, "1.23456"),
    (PercentageScalar, Percentage, "12.345"),
    (ExchangeRateScalar, ExchangeRate, "1.123456789"),
]
IDS = ["Money", "Percentage", "ExchangeRate"]


@pytest.mark.parametrize(("scalar", "marker", "excess"), FIXED_POINT, ids=IDS)
class TestExcessPlacesAreRejected:
    def test_parse_value_rejects_a_float(self, scalar, marker, excess) -> None:
        with pytest.raises(GraphQLError, match=r"decimal places|between"):
            scalar.parse_value(float(excess))

    def test_parse_value_rejects_a_decimal(self, scalar, marker, excess) -> None:
        with pytest.raises(GraphQLError):
            scalar.parse_value(Decimal(excess))

    def test_parse_value_rejects_a_string(self, scalar, marker, excess) -> None:
        with pytest.raises(GraphQLError):
            scalar.parse_value(excess)

    def test_serialize_rejects_a_float(self, scalar, marker, excess) -> None:
        with pytest.raises(GraphQLError):
            scalar.serialize(float(excess))

    def test_serialize_rejects_a_decimal(self, scalar, marker, excess) -> None:
        with pytest.raises(GraphQLError):
            scalar.serialize(Decimal(excess))

    def test_marker_rejects_a_float(self, scalar, marker, excess) -> None:
        with pytest.raises(ValueError, match=r"decimal places|between"):
            marker(float(excess))

    def test_marker_rejects_a_decimal(self, scalar, marker, excess) -> None:
        with pytest.raises(ValueError, match=r"decimal places|between"):
            marker(Decimal(excess))


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (19.99, "19.99"),
        (0.1, "0.1"),
        (Decimal("1.2345"), "1.2345"),
        (Decimal("1.23450000"), "1.2345"),  # trailing zeros are not places
        (Decimal("1E+2"), "100"),
        (100, "100"),
        (-999.9999, "-999.9999"),
        (Decimal("123456789012345.1234"), "123456789012345.1234"),
    ],
)
def test_money_keeps_every_digit(value, expected: str) -> None:
    assert MoneyScalar.serialize(value) == expected
    assert MoneyScalar.parse_value(value) == expected
    assert Money(value) == expected


@pytest.mark.parametrize("scalar", [MoneyScalar, PercentageScalar, ExchangeRateScalar])
@pytest.mark.parametrize("value", [True, Decimal("NaN"), Decimal("Infinity"), float("inf")])
def test_non_finite_and_booleans_are_rejected(scalar: GraphQLScalarType, value) -> None:
    with pytest.raises(GraphQLError):
        scalar.parse_value(value)


@pytest.mark.parametrize(
    ("scalar", "value", "expected"),
    [
        (LatitudeScalar, 0.00001, "0.00001"),
        (LatitudeScalar, 40.7128, "40.7128"),
        (LatitudeScalar, Decimal("-33.8688"), "-33.8688"),
        (LongitudeScalar, -0.00001, "-0.00001"),
        (LongitudeScalar, 151, "151"),
    ],
)
def test_coordinates_serialize_numbers_in_fixed_point(
    scalar: GraphQLScalarType, value, expected: str
) -> None:
    assert scalar.serialize(value) == expected


@pytest.mark.parametrize("scalar", [LatitudeScalar, LongitudeScalar])
def test_coordinates_reject_excess_places(scalar: GraphQLScalarType) -> None:
    with pytest.raises(GraphQLError):
        scalar.serialize(1.123456789)


def test_markers_hold_text() -> None:
    assert isinstance(Latitude("1.5"), str)
    assert isinstance(Longitude("1.5"), str)
