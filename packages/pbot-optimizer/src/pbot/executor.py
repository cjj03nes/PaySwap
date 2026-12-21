"""Paper executor: simulated fills at the current ask + Kalshi taker fee, with risk caps. Never sends anything."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal

from .config import MODE, Config, luck_blocks, p_floor_ok
from .errors import CapExceeded, PaperOnlyError
from .fees import taker_fee
from .ledger import Ledger
from .scanner import Candidate

Z = Decimal("0")


def go_live(*_a, **_k):
    """There is no LIVE path. Always raises."""
    raise PaperOnlyError("LIVE trading is not implemented and is locked out. Paper only.")


@dataclass
class Book:
    bankroll: Decimal          # start + realized pnl (open positions held at cost)
    peak: Decimal
    open_cost: Decimal
    open_by_category: dict
    open_events: set
    open_positions: list
    realized_pnl: Decimal

    @property
    def drawdown(self) -> Decimal:
        return (self.peak - self.bankroll) / self.peak if self.peak > 0 else Z


def book_state(cfg: Config, ledger: Ledger) -> Book:
    bank = peak = cfg.paper_bankroll
    realized = Z
    opens: dict[str, dict] = {}
    for r in ledger.records():
        if r["event"] == "OPEN":
            opens[r["position_id"]] = r
        elif r["event"] == "SETTLE" and r["position_id"] in opens:
            realized += Decimal(r["pnl"])
            bank = cfg.paper_bankroll + realized
            peak = max(peak, bank)
            del opens[r["position_id"]]
    cat: dict[str, Decimal] = {}
    for p in opens.values():
        cat[p["category"]] = cat.get(p["category"], Z) + Decimal(p["cost"])
    return Book(bank, peak, sum((Decimal(p["cost"]) for p in opens.values()), Z), cat,
                {p["event_ticker"] for p in opens.values()}, list(opens.values()), realized)


def size_position(cfg: Config, book: Book, cand: Candidate, category: str) -> tuple[int, Decimal, Decimal]:
    """Return (contracts, fee, cost) or raise CapExceeded. All caps are against current paper bankroll."""
    if book.drawdown >= cfg.drawdown_stop:
        raise CapExceeded(f"drawdown stop: {book.drawdown:.2%} >= {cfg.drawdown_stop:.2%}")
    if cfg.one_position_per_event and cand.event_ticker in book.open_events:
        raise CapExceeded("already hold a position in this event")
    per_bet = book.bankroll * cfg.bet_fraction
    room_total = book.bankroll * cfg.max_open_exposure - book.open_cost
    room_cat = book.bankroll * cfg.max_category_exposure - book.open_by_category.get(category, Z)
    budget = min(per_bet, room_total, room_cat)
    if budget <= 0:
        raise CapExceeded("no room under exposure caps")
    c = int((budget / cand.ask).to_integral_value(rounding=ROUND_FLOOR))
    c = min(c, int(cand.ask_size.to_integral_value(rounding=ROUND_FLOOR)))   # cannot fill more than the displayed ask size
    while c > 0 and c * cand.ask + taker_fee(c, cand.ask, cand.fee_multiplier) > budget:
        c -= 1
    if c < 1:
        raise CapExceeded("budget below one contract")
    fee = taker_fee(c, cand.ask, cand.fee_multiplier)
    return c, fee, c * cand.ask + fee


def open_paper_position(cfg: Config, ledger: Ledger, cand: Candidate, category: str | None = None, luck=None, extra: dict | None = None) -> dict:
    """Simulated fill at the current ask. Re-checks the selection rule at fill time (defence in depth)."""
    if cfg.mode != MODE:
        go_live()
    category = category or cand.category
    if not p_floor_ok(cfg, cand.p_model) or cand.edge <= cfg.min_edge:
        raise CapExceeded(f"selection rule fails: p_model {cand.p_model} / edge {cand.edge}")
    if luck is not None and luck_blocks(cfg) and not luck.full:   # only in zeropoint_luck_mode == "gate": exactly 17/17 or no bet
        raise CapExceeded(f"zeropointLuck gate: {luck.short()}")
    book = book_state(cfg, ledger)
    c, fee, cost = size_position(cfg, book, cand, category)
    fee = taker_fee(c, cand.ask, cand.fee_multiplier)
    cost = c * cand.ask + fee
    pid = f"P{len(ledger.records()) + 1:05d}"
    return ledger.append("OPEN", position_id=pid, ticker=cand.ticker, event_ticker=cand.event_ticker, title=cand.title,
                         side=cand.side, price=str(cand.ask), contracts=c, fee=str(fee), cost=str(cost), category=category,
                         p_model=str(cand.p_model), model_level=cand.model_level, model_key=cand.model_key,
                         model_n_eff=cand.model_n_eff, edge=str(cand.edge), target_win_prob=str(cfg.min_p_model),
                         close_time=cand.close_time.isoformat(), resolve_time=cand.resolve_time.isoformat(),
                         bankroll_at_open=str(book.bankroll), fill="simulated at current ask (no order was sent)",
                         **(luck.as_record() if luck is not None else {}), **(extra or {}))
