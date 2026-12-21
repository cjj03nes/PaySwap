"""Kalshi taker/maker fee formulas (Kalshi fee schedule, July 2026):
   taker = round_up(M * 0.07   * C * P * (1-P))
   maker = round_up(M * 0.0175 * C * P * (1-P))
rounded up to a centicent ($0.0001); P in dollars, C contracts, M = series fee multiplier (1 for ~all series;
the public /series list shows 0 or 0.5 for a handful)."""
from __future__ import annotations

from decimal import ROUND_CEILING, Decimal

CENTICENT = Decimal("0.0001")
TAKER_RATE = Decimal("0.07")
MAKER_RATE = Decimal("0.0175")


def _fee(rate: Decimal, contracts, price, multiplier=1) -> Decimal:
    c, p, m = Decimal(str(contracts)), Decimal(str(price)), Decimal(str(multiplier))
    if c < 0 or not (Decimal("0") <= p <= Decimal("1")):
        raise ValueError("contracts must be >= 0 and price within [0, 1]")
    return (m * rate * c * p * (Decimal("1") - p)).quantize(CENTICENT, rounding=ROUND_CEILING)


def taker_fee(contracts, price, multiplier=1) -> Decimal:
    return _fee(TAKER_RATE, contracts, price, multiplier)


def maker_fee(contracts, price, multiplier=1) -> Decimal:
    return _fee(MAKER_RATE, contracts, price, multiplier)
