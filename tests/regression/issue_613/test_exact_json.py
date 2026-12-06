"""Issue #613: decoding a field's rows in Python keeps every digit of a JSON number.

A multi-field query decodes each field's rows and encodes them again for the
Rust merge. Decoded as a float, ``123456789012345.1234`` came back as
``123456789012345.12``. A number a float holds exactly stays a float; any other
is decoded as a ``Decimal`` and written back with every digit.
"""

from decimal import Decimal

import pytest

from fraiseql.core.exact_json import dumps_exact, loads_exact


@pytest.mark.parametrize(
    "text",
    [
        "123456789012345.1234",
        "12.345678901234567890123",
        "1e400",
        "-1e400",
        "0.1000000000000000000001",
    ],
)
def test_number_beyond_a_float_round_trips(text: str) -> None:
    document = f'[{{"amount": {text}, "nested": {{"values": [{text}]}}}}]'

    decoded = loads_exact(document)

    assert decoded[0]["amount"] == Decimal(text)
    assert loads_exact(dumps_exact(decoded[0]))["nested"]["values"] == [Decimal(text)]


@pytest.mark.parametrize("text", ["19.99", "0.1", "1.5", "-0.0", "1e-05", "19.9900"])
def test_number_a_float_holds_stays_a_float(text: str) -> None:
    value = loads_exact(f'{{"v": {text}}}')["v"]

    assert type(value) is float
    assert value == float(text)


def test_dumps_writes_a_decimal_as_a_number() -> None:
    row = {"a": Decimal("123456789012345.1234"), "b": [1, "x", None, True, 0.5]}

    assert dumps_exact(row) == '{"a": 123456789012345.1234, "b": [1, "x", null, true, 0.5]}'


def test_dumps_matches_json_dumps_without_decimals() -> None:
    import json

    row = {"s": 'quote " and \\u00e9 é', "n": [1, 2.5, None], "o": {"k": False}}

    assert dumps_exact(row) == json.dumps(row)
