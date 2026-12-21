"""USDDenomination.

The deck: "USD stands for Universal Standard of Denomination; meaning that the translation of
counting begins with one (1)".

Interpretation implemented here (flagged in the report as an interpretation of that sentence):
  * the denomination unit is 1 (one US dollar of value);
  * counting units starts at 1, never 0: the first unit is unit #1, and a zero balance holds zero
    units (so there is no "unit 0");
  * an amount is therefore expressed as (whole_units, remainder) with remainder < 1 unit.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_FLOOR
from typing import Optional

UNIT = Decimal(1)
FIRST_UNIT = 1


@dataclass(frozen=True)
class Denominated:
    amount: Decimal          # exact USD amount
    whole_units: int         # number of complete units; units are numbered 1..whole_units
    remainder: Decimal       # part of the next unit, 0 <= remainder < 1

    @property
    def first_unit(self) -> Optional[int]:
        return FIRST_UNIT if self.whole_units >= 1 else None

    @property
    def last_unit(self) -> Optional[int]:
        return self.whole_units if self.whole_units >= 1 else None

    @property
    def next_unit_number(self) -> int:
        """Number of the unit that the remainder is partway through (counting begins at one)."""
        return self.whole_units + 1

    def to_dict(self) -> dict:
        return {
            "usd_amount": format(self.amount, "f"),
            "denomination": "USDDenomination",
            "unit_size_usd": str(UNIT),
            "counting_starts_at": FIRST_UNIT,
            "whole_units": self.whole_units,
            "first_unit": self.first_unit,
            "last_unit": self.last_unit,
            "remainder_of_unit_%d" % self.next_unit_number: format(self.remainder, "f"),
        }


def denominate(usd_amount) -> Denominated:
    amt = Decimal(str(usd_amount))
    if not amt.is_finite():
        raise ValueError("amount must be finite")
    if amt < 0:
        raise ValueError("USDDenomination counts from one; a negative amount has no units")
    whole = int(amt.to_integral_value(rounding=ROUND_FLOOR))
    return Denominated(amount=amt, whole_units=whole, remainder=amt - whole)


def unit_value(unit_number: int) -> Decimal:
    """USD value of unit #n. Counting begins with one, so n < 1 is rejected."""
    if not isinstance(unit_number, int) or unit_number < FIRST_UNIT:
        raise ValueError("USDDenomination counting begins with one (1); unit %r does not exist" % (unit_number,))
    return UNIT
