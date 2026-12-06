"""Timezone scalar type for IANA timezone identifier validation."""

import zoneinfo
from functools import cache
from typing import Any, Self

from graphql import GraphQLError, GraphQLScalarType
from graphql.language import StringValueNode

from fraiseql.types.definitions import ScalarMarker


@cache
def _zone_names() -> frozenset[str]:
    # From the tzdata package (a dependency) when the host has no zone database
    return frozenset(zoneinfo.available_timezones())


def _is_timezone(value: str) -> bool:
    """Whether the value names a zone in the IANA tz database (UTC, Europe/Paris)."""
    return value in _zone_names()


def serialize_timezone(value: Any) -> str | None:
    """Serialize timezone to string."""
    if value is None:
        return None

    value_str = str(value)

    if not _is_timezone(value_str):
        raise GraphQLError(
            f"Invalid timezone: {value}. Must be IANA timezone identifier "
            "(e.g., 'America/New_York', 'Europe/Paris')"
        )

    return value_str


def parse_timezone_value(value: Any) -> str:
    """Parse timezone from variable value."""
    if not isinstance(value, str):
        raise GraphQLError(f"Timezone must be a string, got {type(value).__name__}")

    if not _is_timezone(value):
        raise GraphQLError(
            f"Invalid timezone: {value}. Must be IANA timezone identifier "
            "(e.g., 'America/New_York', 'Europe/Paris')"
        )

    return value


def parse_timezone_literal(ast: Any, _variables: dict[str, Any] | None = None) -> str:
    """Parse timezone from AST literal."""
    if not isinstance(ast, StringValueNode):
        raise GraphQLError("Timezone must be a string")

    return parse_timezone_value(ast.value)


TimezoneScalar = GraphQLScalarType(
    name="Timezone",
    description=(
        "IANA timezone database identifier, case-sensitive. "
        "Examples: America/New_York, Europe/Paris, Etc/GMT+5, UTC. "
        "See: https://en.wikipedia.org/wiki/List_of_tz_database_time_zones"
    ),
    serialize=serialize_timezone,
    parse_value=parse_timezone_value,
    parse_literal=parse_timezone_literal,
)


class TimezoneField(str, ScalarMarker):
    """IANA timezone identifier for timezone-aware applications.

    This scalar accepts the names in the IANA timezone database:
    - Area/Location names (America/New_York, Europe/Paris) and the others
      it holds (UTC, Etc/GMT+5); abbreviations like PST are not zones
    - Case-sensitive (standard capitalization required)
    - Handles daylight saving time transitions correctly
    - Better than UTC offsets (which don't handle DST)

    Example:
        >>> from fraiseql.types import Timezone
        >>>
        >>> @fraiseql.type
        ... class User:
        ...     timezone: Timezone
        ...
        >>> @fraiseql.input
        ... class ScheduleEvent:
        ...     start_time: DateTime
        ...     timezone: Timezone  # for display in user's local time
    """

    __slots__ = ()

    def __new__(cls, value: str) -> Self:
        """Create a new TimezoneField instance with validation."""
        if not _is_timezone(value):
            raise ValueError(
                f"Invalid timezone: {value}. Must be IANA timezone identifier "
                "(e.g., 'America/New_York', 'Europe/Paris')"
            )
        return super().__new__(cls, value)
