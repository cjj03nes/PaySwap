"""Settlement checker: marks paper positions won/lost from Kalshi's PUBLIC market result field."""
from __future__ import annotations

from decimal import Decimal

from .config import Config
from .executor import book_state
from .ledger import Ledger

FINAL = {"finalized", "settled"}


def settle_positions(cfg: Config, ledger: Ledger, get_market, checks=None) -> dict:
    """get_market(ticker) -> raw market dict. Returns summary; appends SETTLE records for resolved yes/no markets."""
    book = book_state(cfg, ledger)
    out = {"checked": 0, "won": 0, "lost": 0, "pending": 0, "needs_review": []}
    for p in book.open_positions:
        out["checked"] += 1
        m = get_market(p["ticker"])
        res = m.get("result", "")
        if m.get("status") in FINAL and res in ("yes", "no"):
            won = res == p["side"]
            payout = Decimal(p["contracts"]) if won else Decimal("0")
            pnl = payout - Decimal(p["cost"])
            extra = {}
            if checks is not None:      # zeropointLuck BEFORE the settlement is recorded (score-only)
                from .luck_exec import safe
                extra["zeropoint_luck_before"] = safe(lambda: checks.check(p["ticker"], p["side"], "before:settle", position=p, settlement=True),
                                                      "before:settle", "Kalshi live data")
            rec = ledger.append("SETTLE", position_id=p["position_id"], ticker=p["ticker"], side=p["side"], result=res,
                                outcome="WON" if won else "LOST", payout=str(payout), pnl=str(pnl), **extra)
            if checks is not None:      # zeropointLuck AFTER, on live data re-fetched after the SETTLE record
                from .luck_exec import record_after, safe
                record_after(ledger, rec, safe(lambda: checks.check(p["ticker"], p["side"], "after:settle", position=p, settlement=True),
                                               "after:settle", "Kalshi live data"))
            out["won" if won else "lost"] += 1
        elif m.get("status") in FINAL:
            out["needs_review"].append((p["ticker"], res or "no result"))   # scalar/void: not auto-settled
        else:
            out["pending"] += 1
    return out
