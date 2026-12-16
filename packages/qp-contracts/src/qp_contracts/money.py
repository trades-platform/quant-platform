"""Fixed-point int64 money and price arithmetic (doc/02 §2.2; bit-exact parity with qmt-gateway)."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Literal

from qp_contracts.ids import INT64_MAX, INT64_MIN

E4: int = 10_000
E8: int = 100_000_000
CENT_E4: int = 100
MAX_VALID_LIMIT_PRICE_E4: int = 1_000_000 * E4

_DEC_E4 = Decimal(E4)
_DEC_INT64_MIN = Decimal(INT64_MIN)
_DEC_INT64_MAX = Decimal(INT64_MAX)

MoneyErrorKind = Literal["TYPE", "INVALID", "NON_FINITE", "PRECISION", "RANGE"]


class MoneyError(ValueError):
    """Raised on invalid fixed-point decimal conversion."""

    def __init__(self, kind: MoneyErrorKind, message: str) -> None:
        super().__init__(message)
        self.kind: MoneyErrorKind = kind


def _parse_decimal(value: object) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, Decimal)):
        raise MoneyError("TYPE", f"expected str or Decimal, got {type(value).__name__}")
    try:
        dec = Decimal(value.strip()) if isinstance(value, str) else value
    except InvalidOperation as exc:
        raise MoneyError("INVALID", f"invalid decimal value: {value!r}") from exc
    if not dec.is_finite():
        raise MoneyError("NON_FINITE", f"non-finite decimal value: {value!r}")
    return dec


def to_e4(value: str | Decimal) -> int:
    """Convert an exact decimal str or Decimal (<= 4 significant fractional digits) into int64 _e4."""
    dec = _parse_decimal(value)
    exponent = dec.normalize().as_tuple().exponent
    if isinstance(exponent, int) and exponent < -4:
        raise MoneyError("PRECISION", f"decimal precision exceeds 4 places: {value!r}")
    scaled = (dec * _DEC_E4).to_integral_value(rounding=ROUND_HALF_UP)
    if scaled < _DEC_INT64_MIN or scaled > _DEC_INT64_MAX:
        raise MoneyError("RANGE", f"e4 value out of int64 range: {value!r}")
    return int(scaled)


def notional_e4(price_e4: int, qty: int) -> int:
    """Exact integer notional in _e4."""
    return price_e4 * qty


def avg_price_e4(amount_e4: int, qty: int) -> int | None:
    """Integer half-up average price in _e4 for qty > 0 (matches Gateway including negative branch)."""
    if qty <= 0:
        return None
    if amount_e4 >= 0:
        return (2 * amount_e4 + qty) // (2 * qty)
    return -((2 * (-amount_e4) + qty) // (2 * qty))


def is_tick_aligned(price_e4: int, tick_e4: int) -> bool:
    """Exact integer tick alignment check."""
    return tick_e4 > 0 and (price_e4 % tick_e4) == 0


def apply_slippage_buy_e4(price_e4: int, slippage_bp: int) -> int:
    """ceil(price_e4 * (10000 + bp) / 10000)."""
    return (price_e4 * (10_000 + slippage_bp) + 9_999) // 10_000


def apply_slippage_sell_e4(price_e4: int, slippage_bp: int) -> int:
    """floor(price_e4 * (10000 - bp) / 10000)."""
    return (price_e4 * (10_000 - slippage_bp)) // 10_000


def ratio_bp(delta_e4: int, base_e4: int) -> int | None:
    """Round-half-away-from-zero basis points; returns None when base_e4 <= 0."""
    if base_e4 <= 0:
        return None
    numer = delta_e4 * 10_000
    q, r = divmod(abs(numer), base_e4)
    if 2 * r >= base_e4:
        q += 1
    return -q if numer < 0 else q


def ceil_to_cent_e4(numer: int, denom: int) -> int:
    """Compute ceil(numer / denom) rounded up to the nearest cent (multiple of 100 e4 units)."""
    if numer < 0 or denom <= 0:
        raise ValueError(f"require numer >= 0 and denom > 0, got numer={numer}, denom={denom}")
    unit = denom * CENT_E4
    return ((numer + unit - 1) // unit) * CENT_E4


def round_half_up_cent_e4(numer: int, denom: int) -> int:
    """Compute ROUND_HALF_UP(numer / denom) to the nearest cent (multiple of 100 e4 units)."""
    if numer < 0 or denom <= 0:
        raise ValueError(f"require numer >= 0 and denom > 0, got numer={numer}, denom={denom}")
    unit = denom * CENT_E4
    cents = (2 * numer + unit) // (2 * unit)
    return cents * CENT_E4


def trunc_div(n: int, d: int) -> int:
    """Integer division truncated toward zero."""
    if d == 0:
        raise ZeroDivisionError("trunc_div denominator must be non-zero")
    q = abs(n) // abs(d)
    return -q if (n < 0) ^ (d < 0) else q
