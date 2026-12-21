"""Historical NAV/price observations used to measure interest earned while stored (read-only public data).

USYC: Circle/Hashnote public price-report history (https://usyc.hashnote.com/api/price-reports), one report per business day.
USDY, OUSG, USTRY: no public historical series was wired in this build, so their growth cannot be measured from history;
the caller must supply an explicit interest amount (labelled as explicit input).
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Optional

from .prices import http_json

USYC_REPORTS = "https://usyc.hashnote.com/api/price-reports"


def usyc_price_at(when: datetime, reports: Optional[list] = None) -> Optional[dict]:
    """Latest USYC price report at or before `when`. None if history does not reach back that far."""
    if reports is None:
        reports = http_json(USYC_REPORTS)["data"]
    ts = when.timestamp()
    best = None
    for r in reports:
        t = int(r["timestamp"])
        if t <= ts and (best is None or t > int(best["timestamp"])):
            best = r
    if best is None:
        return None
    return {"price": Decimal(best["price"]), "round": best["roundId"], "timestamp": int(best["timestamp"]),
            "source": "usyc.hashnote.com/api/price-reports round %s" % best["roundId"]}
