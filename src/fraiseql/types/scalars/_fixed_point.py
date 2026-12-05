"""Fixed-point text for the number-like scalars (Money, Percentage, ExchangeRate...)."""

from decimal import Decimal


def fixed_point_text(value: float | Decimal, places: int) -> str | None:
    """Write a number as plain fixed-point text, without rounding it.

    A float is read from its shortest repr, so ``19.99`` stays ``19.99``.
    Trailing zeros are dropped (``1.2300`` is ``1.23``) and an exponent is
    written out (``1E+2`` is ``100``).

    Returns:
        The text, or None if the value has more than ``places`` decimal places,
        is not finite, or is a bool.
    """
    if isinstance(value, bool):
        return None
    number = Decimal(repr(value)) if isinstance(value, float) else Decimal(value)
    if not number.is_finite():
        return None
    exponent = number.normalize().as_tuple().exponent
    if isinstance(exponent, int) and -exponent > places:
        return None
    text = f"{number:.{places}f}"
    return text.rstrip("0").rstrip(".") if places else text
