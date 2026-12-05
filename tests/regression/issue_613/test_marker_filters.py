"""Issue #613: number-like and date-like markers get filters that compare as values.

``Money``, ``Percentage``, ``ExchangeRate``, ``Latitude`` and ``Longitude``
subclass ``str``. Under the ``StringFilter`` default, ``gt`` compared text, and
``"10" < "9"``. They filter with ``DecimalFilter``, whose values reach SQL as
``Decimal`` and cast the JSONB text to ``numeric``. ``Date`` filters as a date.
"""

import pytest

from fraiseql.sql.graphql_where_generator import (
    DateFilter,
    DateTimeFilter,
    DecimalFilter,
    StringFilter,
    _get_filter_type_for_field,
)
from fraiseql.types import (
    URL,
    Date,
    DateTime,
    ExchangeRate,
    Latitude,
    Longitude,
    Money,
    Percentage,
    Time,
)

NUMERIC = [Money, Percentage, ExchangeRate, Latitude, Longitude]


@pytest.mark.parametrize("marker", NUMERIC, ids=lambda m: m.__name__)
def test_number_like_marker_filters_as_decimal(marker: type) -> None:
    assert _get_filter_type_for_field(marker) is DecimalFilter


@pytest.mark.parametrize("marker", NUMERIC, ids=lambda m: m.__name__)
def test_optional_number_like_marker_filters_as_decimal(marker: type) -> None:
    assert _get_filter_type_for_field(marker | None) is DecimalFilter


@pytest.mark.parametrize(
    ("marker", "expected"),
    [(Date, DateFilter), (DateTime, DateTimeFilter), (Time, StringFilter), (URL, StringFilter)],
    ids=["Date", "DateTime", "Time", "URL"],
)
def test_marker_filter(marker: type, expected: type) -> None:
    assert _get_filter_type_for_field(marker) is expected
