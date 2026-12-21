"""Generic PAPER book for the extra venues (Polymarket, sportsbook odds). Separate ledgers; nothing is ever sent anywhere.

A 'contract' pays $1 if its side wins. Cost per contract = ask + fee_per_contract. For a sportsbook, ask = 1 / decimal_odds (the vig is
already in the price) and the fee is 0, so a $1 stake at decimal odds D buys D contracts at 1/D each: payout D on a win.
Reuses executor.book_state (bankroll, 10% category cap, 25% total cap, drawdown stop) so the risk rules are identical to Kalshi.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from .config import MODE, Config, luck_blocks, p_floor_ok
from .errors import CapExceeded
from .executor import book_state, go_live
from .ledger import Ledger
from .model import lookup

CENTICENT = Decimal("0.0001")


@dataclass(frozen=True)
class GCand:
    venue: str
    ticker: str
    event_ticker: str
    title: str
    side: str
    ask: Decimal
    ask_size: Decimal
    close_time: datetime
    category: str
    p_model: Decimal
    model_level: str
    model_key: str
    model_n_eff: int
    fee_per_contract: Decimal
    edge: Decimal
    note: str = ""
    status: str = ""
    result: str = ""
    quoted_at: datetime | None = None
    tick: Decimal | None = None


def qualify(cfg: Config, table: dict, cat: str, ttc: str | None, bucket_price: float, ask: Decimal, fee_pc: Decimal):
    """The user's rule: p_model (Wilson lower bound at cfg.lb_z) >= cfg.min_p_model AND p_model - ask - fee > cfg.min_edge.
    bucket_price is the price the calibration table is keyed by (ask for Polymarket, no-vig probability for the sportsbook)."""
    pm = lookup(table, cat, ttc, bucket_price, cfg.min_n_eff, float(cfg.lb_z), cfg.allow_cross_horizon_fallback)
    if pm is None:
        return None
    p_model = Decimal(str(round(pm.p_model, 6)))
    edge = p_model - ask - fee_pc
    if p_floor_ok(cfg, p_model) and edge > cfg.min_edge:
        return p_model, pm, edge
    return None


def open_generic(cfg: Config, ledger: Ledger, c: GCand, luck=None, extra: dict | None = None) -> dict:
    if cfg.mode != MODE:
        go_live()
    if not p_floor_ok(cfg, c.p_model) or c.edge <= cfg.min_edge:
        raise CapExceeded(f"selection rule fails: p_model {c.p_model} / edge {c.edge}")
    if luck is not None and luck_blocks(cfg) and not luck.full:   # only in zeropoint_luck_mode == "gate": exactly 17/17 or no bet
        raise CapExceeded(f"zeropointLuck gate: {luck.short()}")
    book = book_state(cfg, ledger)
    if book.drawdown >= cfg.drawdown_stop:
        raise CapExceeded(f"drawdown stop: {book.drawdown:.2%}")
    if cfg.one_position_per_event and c.event_ticker in book.open_events:
        raise CapExceeded("already hold a position in this event")
    per_bet = book.bankroll * cfg.bet_fraction
    room_total = book.bankroll * cfg.max_open_exposure - book.open_cost
    room_cat = book.bankroll * cfg.max_category_exposure - book.open_by_category.get(c.category, Decimal("0"))
    budget = min(per_bet, room_total, room_cat)
    if budget <= 0:
        raise CapExceeded("no room under exposure caps")
    unit = c.ask + c.fee_per_contract
    n = int((budget / unit).to_integral_value(rounding=ROUND_FLOOR))
    n = min(n, int(c.ask_size.to_integral_value(rounding=ROUND_FLOOR)))
    while n > 0 and n * c.ask + (n * c.fee_per_contract).quantize(CENTICENT, rounding=ROUND_CEILING) > budget:
        n -= 1
    if n < 1:
        raise CapExceeded("budget below one contract")
    fee = (n * c.fee_per_contract).quantize(CENTICENT, rounding=ROUND_CEILING)
    cost = n * c.ask + fee
    pid = f"P{len(ledger.records()) + 1:05d}"
    return ledger.append("OPEN", position_id=pid, venue=c.venue, ticker=c.ticker, event_ticker=c.event_ticker, title=c.title, side=c.side,
                         price=str(c.ask), contracts=n, fee=str(fee), cost=str(cost), category=c.category, p_model=str(c.p_model),
                         model_level=c.model_level, model_key=c.model_key, model_n_eff=c.model_n_eff, edge=str(c.edge),
                         target_win_prob=str(cfg.min_p_model), close_time=c.close_time.isoformat(), note=c.note,
                         bankroll_at_open=str(book.bankroll), fill="simulated at current ask (no order was sent)",
                         **(luck.as_record() if luck is not None else {}), **(extra or {}))


def settle_generic(cfg: Config, ledger: Ledger, resolve, checks=None) -> dict:
    """resolve(position_record) -> 'won' | 'lost' | None (not final yet) | 'void:<why>' (not auto-settled; reported for review)."""
    out = {"checked": 0, "won": 0, "lost": 0, "pending": 0, "needs_review": []}
    for p in book_state(cfg, ledger).open_positions:
        out["checked"] += 1
        r = resolve(p)
        if r in ("won", "lost"):
            payout = Decimal(p["contracts"]) if r == "won" else Decimal("0")
            extra = {}
            if checks is not None:      # zeropointLuck BEFORE the settlement is recorded (score-only)
                from .luck_exec import safe
                extra["zeropoint_luck_before"] = safe(lambda: checks.check(p["ticker"], p["side"], "before:settle", position=p, settlement=True),
                                                      "before:settle", checks.venue + " live data")
            rec = ledger.append("SETTLE", position_id=p["position_id"], ticker=p["ticker"], side=p["side"], result=r,
                                outcome=r.upper(), payout=str(payout), pnl=str(payout - Decimal(p["cost"])), **extra)
            if checks is not None:      # zeropointLuck AFTER, on live data re-fetched after the SETTLE record
                from .luck_exec import record_after, safe
                record_after(ledger, rec, safe(lambda: checks.check(p["ticker"], p["side"], "after:settle", position=p, settlement=True),
                                               "after:settle", checks.venue + " live data"))
            out[r] += 1
        elif r is None:
            out["pending"] += 1
        else:
            out["needs_review"].append((p["ticker"], r))
    return out
