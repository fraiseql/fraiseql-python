"""Issue #614: domain scalars accept the values their standard allows, and only those.

Each case runs through the scalar's ``parse_value``, its ``serialize`` and its
marker class, which share one validation.
"""

from decimal import Decimal

import pytest
from graphql import GraphQLError, GraphQLScalarType

import fraiseql.types as fraiseql_types
from fraiseql.types.scalars import (
    CUSIPScalar,
    DurationScalar,
    FileScalar,
    FlightNumberScalar,
    ImageScalar,
    LatitudeScalar,
    LEIScalar,
    LocaleCodeScalar,
    LongitudeScalar,
    MimeTypeScalar,
    SEDOLScalar,
    TimeScalar,
    TimezoneScalar,
)

VALID = [
    (TimezoneScalar, "UTC"),
    (TimezoneScalar, "Etc/GMT+5"),
    (TimezoneScalar, "Etc/GMT-14"),
    (TimezoneScalar, "America/Port-au-Prince"),
    (TimezoneScalar, "America/Argentina/Buenos_Aires"),
    (TimezoneScalar, "EST5EDT"),
    (FlightNumberScalar, "U21234"),
    (FlightNumberScalar, "9W123"),
    (FlightNumberScalar, "BA117"),
    (MimeTypeScalar, "application/vnd.api+json"),
    (MimeTypeScalar, "application/vnd.ms-excel"),
    (MimeTypeScalar, "text/html; charset=utf-8"),
    (MimeTypeScalar, 'multipart/form-data; boundary="a b"'),
    (DurationScalar, "PT0.5S"),
    (DurationScalar, "PT1,5S"),
    (DurationScalar, "-P1D"),
    (DurationScalar, "P1Y2M3DT4H5M6.789S"),
    (DurationScalar, "P2W"),
    (TimeScalar, "14:30:00.123"),
    (TimeScalar, "14:30:00.123456"),
    (LocaleCodeScalar, "zh-Hant-TW"),
    (LocaleCodeScalar, "zh-Hant"),
    (LocaleCodeScalar, "es-419"),
    (LocaleCodeScalar, "fil-PH"),
    (FileScalar, "s3://bucket/doc.pdf"),
    (FileScalar, "gs://bucket/doc.pdf"),
    (FileScalar, "sftp://host/path/doc.pdf"),
    (ImageScalar, "https://cdn.example.com/a.png?w=100"),
    (ImageScalar, "https://cdn.example.com/a.webp#top"),
    (CUSIPScalar, "037833100"),
    (CUSIPScalar, "38259P508"),
    (SEDOLScalar, "0263494"),
    (SEDOLScalar, "B0YBKJ7"),
    (LEIScalar, "5493001KJTIIGC8Y1R12"),
    (LEIScalar, "529900T8BM49AURSDO55"),
]

INVALID = [
    (TimezoneScalar, "Europe//Paris"),
    (TimezoneScalar, "Europe/Paris/"),
    (TimezoneScalar, "../etc/passwd"),
    (FlightNumberScalar, "12345"),  # a designator is not two digits
    (MimeTypeScalar, "application/"),
    (MimeTypeScalar, "text/html;"),
    (DurationScalar, "P"),
    (DurationScalar, "PT"),
    (DurationScalar, "P1DT"),
    (DurationScalar, "-P"),
    (DurationScalar, "P0.5D"),
    (TimeScalar, "14:30.5"),
    (TimeScalar, "14:30:00."),
    (LocaleCodeScalar, "en_US"),  # POSIX, not BCP 47
    (LocaleCodeScalar, "zh-hant-TW"),
    (FileScalar, "javascript://%0aalert(1)"),
    (FileScalar, "data://text/html,x"),
    (ImageScalar, "https://cdn.example.com/a.png.exe"),
    (ImageScalar, "https://cdn.example.com/a.exe?x=.png"),
    (CUSIPScalar, "037833101"),
    (SEDOLScalar, "0263495"),
    (SEDOLScalar, "B0YBKJ8"),
    (LEIScalar, "5493001KJTIIGC8Y1R13"),
]


def _marker(scalar: GraphQLScalarType) -> type:
    return getattr(fraiseql_types, scalar.name)


def _id(case: tuple[GraphQLScalarType, str]) -> str:
    return f"{case[0].name}:{case[1]}"


@pytest.mark.parametrize("case", VALID, ids=_id)
def test_valid_value_is_accepted(case: tuple[GraphQLScalarType, str]) -> None:
    scalar, value = case

    assert scalar.parse_value(value) == value
    assert scalar.serialize(value) == value
    assert _marker(scalar)(value) == value


@pytest.mark.parametrize("case", INVALID, ids=_id)
def test_invalid_value_is_rejected(case: tuple[GraphQLScalarType, str]) -> None:
    scalar, value = case

    with pytest.raises(GraphQLError):
        scalar.parse_value(value)
    with pytest.raises(GraphQLError):
        scalar.serialize(value)
    with pytest.raises(ValueError, match="Invalid"):
        _marker(scalar)(value)


@pytest.mark.parametrize(
    ("scalar", "value", "expected"),
    [
        (LatitudeScalar, 40.7128, "40.7128"),
        (LatitudeScalar, Decimal("-33.8688"), "-33.8688"),
        (LatitudeScalar, 0, "0"),
        (LongitudeScalar, -74.006, "-74.006"),
        (LongitudeScalar, 0.00001, "0.00001"),
    ],
)
def test_coordinate_accepts_a_number(scalar: GraphQLScalarType, value, expected: str) -> None:
    assert scalar.parse_value(value) == expected
    assert _marker(scalar)(value) == expected


@pytest.mark.parametrize("scalar", [LatitudeScalar, LongitudeScalar])
@pytest.mark.parametrize("value", [True, 200, 1.123456789, float("nan")])
def test_coordinate_rejects_a_bad_number(scalar: GraphQLScalarType, value) -> None:
    with pytest.raises(GraphQLError):
        scalar.parse_value(value)


def test_timezone_validates_without_a_host_zone_database() -> None:
    """The Docker image (Alpine) has no zone database: the tzdata package supplies it."""
    import os
    import subprocess
    import sys

    code = (
        "from fraiseql.types.scalars import TimezoneScalar as t\n"
        "assert t.parse_value('UTC') == 'UTC'\n"
        "assert t.parse_value('Etc/GMT+5') == 'Etc/GMT+5'\n"
        "try:\n    t.parse_value('PST')\nexcept Exception:\n    pass\n"
        "else:\n    raise SystemExit('PST accepted')\n"
    )
    env = {**os.environ, "PYTHONTZPATH": ""}  # zoneinfo then reads no system directory

    result = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, check=False
    )

    assert result.returncode == 0, result.stderr
