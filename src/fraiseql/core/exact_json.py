"""JSON decoding and encoding that keeps every digit of a number.

``json.loads`` reads every JSON number with a fraction or an exponent as a
float, so a JSONB ``numeric`` wider than a float (``123456789012345.1234``)
loses digits when Python decodes rows and encodes them again. Here a number a
float holds exactly stays a float, and any other is a ``Decimal``, written back
as a JSON number with its digits.
"""

import json
import math
from decimal import Decimal
from typing import Any


def _parse_float(text: str) -> float | Decimal:
    number = float(text)
    if math.isfinite(number) and (repr(number) == text or Decimal(repr(number)) == Decimal(text)):
        return number
    return Decimal(text)


def loads_exact(data: str | bytes) -> Any:
    """Decode JSON, reading a number a float can't hold exactly as a ``Decimal``."""
    return json.loads(data, parse_float=_parse_float)


def _encode(value: Any) -> str:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        items = ", ".join(f"{json.dumps(str(k))}: {_encode(v)}" for k, v in value.items())
        return "{" + items + "}"
    if isinstance(value, list | tuple):
        return "[" + ", ".join(_encode(v) for v in value) + "]"
    return json.dumps(value)


def dumps_exact(value: Any) -> str:
    """Encode JSON as ``json.dumps`` does, writing a ``Decimal`` as a number."""
    try:
        return json.dumps(value)
    except TypeError:  # a Decimal from loads_exact: json.dumps can't write one
        return _encode(value)
