"""zeropointLuck: 12 factors + the 5-factor findWayToSuccess sub-group = 17 factors, applied to every venue as a SCORE (or a gate if cfg.zeropoint_luck_mode == "gate"). COMPUTED from real data, never hard-coded, never a promise of a win.

    zeropointLuck = (factors passed / 12) * 100 %      A bet may open only when it is exactly 100% AND all the older rules hold.

Each factor is a boolean backed by a number or timestamp that is printed next to it. Missing data FAILS a factor (it is never assumed).
Mapping (as requested by Christian, Dec 14 2026) and the places where the data forced a documented adjustment:

  statistics   calibration cell has n_eff (distinct settled events) >= cfg.min_n_eff
  truth        every input has a real-API source with a fetch timestamp and used no fallback / default value
  math         EV after fees > 0:  p_model - ask - fee_per_contract > 0   (fee rounded up as the venue rounds it)
  odds         quoted price present, tick <= ask <= 1 - tick, and the quote is fresh (age <= cfg.luck_max_quote_age_s)
  probability  p_model (Wilson lower bound at cfg.lb_z) >= cfg.min_p_model (0.98)
  possibility  market open, result still undecided, close time in the future, and ask size >= max(cfg.min_ask_size, planned contracts)
               ADJUSTMENT (sportsbook only): ESPN publishes no book depth / bet limits, so the size test is reported as 'not verifiable'
               and skipped; the open/undecided/future-start tests still run. Flagged in the factor detail.
  hardwork     the full scan finished and no source failed (a failing source raises and stops the venue; nothing is partially used)
  consistency  hit rate of the SAME calibration cell on the most recent 30% of history (hold-out) >= cfg.min_p_model, with at least
               cfg.luck_min_oos_n hold-out observations. NOTE: the live table is trained on all history, so this hold-out slice is
               out-of-sample for the hit-rate check only, not for the p_model itself (the separate oos tests in the venue calibrate commands do that).
  time         closes within cfg.max_days_to_resolution days (and not sooner than cfg.min_hours_to_resolution)
  rituals      fixed checklist, in this order, stopping at the first failure: (1) category cap, (2) bankroll limit
               (drawdown stop, total open exposure, per-bet cap), (3) ledger hash chain verified
  precision    edge after round-up fees >= 1 price tick:  p_model - ask - fee_total_rounded/n >= tick  (tick from the venue's own data;
               sportsbook has no tick: 0.001 is ASSUMED and flagged)
  luck         variance budget: worst-case loss of this position (its full cost) + open positions in the same correlation group
               (same category and same close day) <= cfg.luck_budget * bankroll   (luck_budget=5% is a STARTING VALUE chosen by me)
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Callable

from .model import price_bucket

BASE_FACTORS = ("statistics", "truth", "math", "odds", "probability", "possibility", "hardwork", "consistency", "time", "rituals", "precision", "luck")
from .findway import WAY_FACTORS, evaluate_way, quote_age  # noqa: E402  (findWayToSuccess sub-group)
FACTORS = BASE_FACTORS + WAY_FACTORS          # 17 factors: zeropointLuck = passed / 17
D0 = Decimal("0")
CENTICENT = Decimal("0.0001")


@dataclass(frozen=True)
class Source:
    name: str
    url: str
    fetched_at: datetime | None
    real_api: bool = True          # False for any default / fallback / hand-typed value
    ok: bool = True


@dataclass
class LuckInput:
    venue: str
    ticker: str
    category: str = ""
    close_time: datetime | None = None
    # calibration
    n_eff: int | None = None
    p_model: Decimal | None = None
    lb_z: float | None = None
    oos: tuple[int, int] | None = None          # (hold-out observations in the cell, hold-out wins)
    # quote
    ask: Decimal | None = None
    ask_size: Decimal | None = None
    size_verifiable: bool = True
    quoted_at: datetime | None = None
    tick: Decimal | None = None
    tick_assumed: bool = False
    fee_fn: Callable[[int], Decimal] | None = None   # total fee (rounded up) for n contracts
    status: str = ""
    result: str = ""
    # scan / process
    sources: list[Source] = field(default_factory=list)
    scan_complete: bool = False
    scan_failures: list[str] = field(default_factory=list)
    # position / book
    contracts: int = 0                      # planned (or actual) contracts
    book: object | None = None              # executor.Book
    ledger_ok: bool | None = None
    group_open_cost: Decimal = D0           # open cost of OTHER positions in the same correlation group
    self_in_book: bool = False              # True when re-scoring an already-open position (its cost is already in the book)
    way: object | None = None               # findway.WayEvidence (None = not collected -> the 5 sub-factors fail)


@dataclass
class LuckResult:
    factors: dict[str, tuple[bool, str]]

    @property
    def passed(self) -> int:
        return sum(1 for ok, _ in self.factors.values() if ok)

    @property
    def total(self) -> int:
        return len(FACTORS)

    @property
    def way_passed(self) -> int:
        return sum(1 for k in WAY_FACTORS if self.factors.get(k, (False, ""))[0])

    @property
    def way_pct(self) -> Decimal:
        return (Decimal(self.way_passed) * 100 / Decimal(len(WAY_FACTORS))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    @property
    def pct(self) -> Decimal:
        return (Decimal(self.passed) * 100 / Decimal(self.total)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    @property
    def full(self) -> bool:
        return self.passed == self.total          # exactly 12/12 (computed, not assumed)

    @property
    def failed(self) -> list[str]:
        return [k for k, (ok, _) in self.factors.items() if not ok]

    def short(self) -> str:
        return (f"zeropointLuck {self.pct}% ({self.passed}/{self.total}) findWayToSuccess {self.way_passed}/{len(WAY_FACTORS)}"
                + ("" if self.full else " fail[" + ",".join(self.failed) + "]"))

    def detail(self) -> str:
        out = []
        for k, (ok, d) in self.factors.items():
            if k == WAY_FACTORS[0]:
                out.append(f"      -- findWayToSuccess sub-group: {self.way_passed}/{len(WAY_FACTORS)} --")
            out.append(f"      {'PASS' if ok else 'FAIL'} {k:<26} {d}")
        return "\n".join(out)

    def as_record(self) -> dict:
        return {"zeropointLuck": str(self.pct), "zp_passed": self.passed, "zp_total": self.total,
                "findWayToSuccess": f"{self.way_passed}/{len(WAY_FACTORS)}", "zp_factors": {k: [ok, d] for k, (ok, d) in self.factors.items()}}


def _age(now: datetime, t: datetime | None) -> float | None:
    return None if t is None else (now - t).total_seconds()


def evaluate(inp: LuckInput, cfg, now: datetime | None = None) -> LuckResult:
    now = now or datetime.now(timezone.utc)
    F: dict[str, tuple[bool, str]] = {}
    ask, pm = inp.ask, inp.p_model
    n = inp.contracts
    fee_total = inp.fee_fn(n) if (inp.fee_fn and n > 0) else None
    fee_pc = (fee_total / n) if (fee_total is not None and n > 0) else None

    F["statistics"] = (inp.n_eff is not None and inp.n_eff >= cfg.min_n_eff,
                       f"n_eff {inp.n_eff} vs min {cfg.min_n_eff}" if inp.n_eff is not None else "no calibration cell for this market")
    bad = [s.name for s in inp.sources if (not s.real_api) or (not s.ok) or s.fetched_at is None]
    F["truth"] = (bool(inp.sources) and not bad,
                  (f"{len(inp.sources)} sources, all real-API with timestamps: " + "; ".join(f"{s.name}@{s.fetched_at:%H:%M:%SZ}" for s in inp.sources))
                  if inp.sources and not bad else (f"bad/missing sources: {bad}" if bad else "no sourced inputs recorded"))
    if pm is not None and ask is not None and fee_pc is not None:
        ev = pm - ask - fee_pc
        F["math"] = (ev > 0, f"EV/contract {ev:+.4f} (p_model {pm} - ask {ask} - fee {fee_pc:.4f})")
    else:
        F["math"] = (False, "EV not computable (missing p_model, ask or fee)")
    fresh, age, atxt = quote_age(now, inp.quoted_at, cfg.luck_max_quote_age_s)
    if ask is None or inp.tick is None or inp.quoted_at is None:
        F["odds"] = (False, f"missing price/tick/quote time (ask {ask}, tick {inp.tick}, quoted_at {inp.quoted_at})")
    else:
        in_range = inp.tick <= ask <= 1 - inp.tick
        F["odds"] = (in_range and fresh, f"ask {ask} in [{inp.tick}, {1 - inp.tick}]: {in_range}; {atxt}"
                     + (" [tick ASSUMED]" if inp.tick_assumed else ""))
    ref = cfg.luck_ref_p_model
    F["probability"] = (pm is not None and pm >= ref and inp.lb_z is not None and abs(inp.lb_z - float(cfg.lb_z)) < 1e-9,
                        f"p_model {pm} (Wilson LB z={inp.lb_z}) vs reference {ref} (informational; the opening floor is {'disabled' if cfg.min_p_model is None else cfg.min_p_model})")
    open_ok = inp.status in ("active", "open", "pre", "initialized") and inp.result in ("",)
    future = inp.close_time is not None and inp.close_time > now
    if inp.size_verifiable:
        need = max(cfg.min_ask_size, Decimal(n))
        size_ok = inp.ask_size is not None and inp.ask_size >= need
        size_txt = f"ask size {inp.ask_size} vs need {need}"
    else:
        size_ok, size_txt = True, "size NOT VERIFIABLE (no depth data published) - skipped [adjustment]"
    F["possibility"] = (open_ok and future and size_ok, f"status '{inp.status}' result '{inp.result}' undecided {open_ok}; closes in future {future}; {size_txt}")
    F["hardwork"] = (inp.scan_complete and not inp.scan_failures,
                     "full scan completed, no source failure" if inp.scan_complete and not inp.scan_failures else f"scan complete {inp.scan_complete}, failures {inp.scan_failures}")
    if inp.oos is None or inp.oos[0] < cfg.luck_min_oos_n:
        F["consistency"] = (False, f"hold-out observations {None if inp.oos is None else inp.oos[0]} < required {cfg.luck_min_oos_n}")
    else:
        nn, kk = inp.oos
        F["consistency"] = (Decimal(kk) / Decimal(nn) >= cfg.luck_ref_p_model, f"hold-out hit rate {kk}/{nn} = {kk / nn:.4f} vs reference {cfg.luck_ref_p_model} (informational)")
    if inp.close_time is None:
        F["time"] = (False, "no close time")
    else:
        days = (inp.close_time - now).total_seconds() / 86400
        F["time"] = (cfg.min_hours_to_resolution / 24 <= days <= cfg.max_days_to_resolution, f"closes in {days:.2f}d (window {cfg.min_hours_to_resolution / 24:.2f}..{cfg.max_days_to_resolution:g}d)")
    F["rituals"] = _rituals(inp, cfg, n, ask, fee_total)
    if pm is not None and ask is not None and fee_total is not None and inp.tick is not None and n > 0:
        gap = pm - ask - fee_total / n
        F["precision"] = (gap >= inp.tick, f"edge after round-up fees {gap:.4f} vs 1 tick {inp.tick}" + (" [tick ASSUMED]" if inp.tick_assumed else ""))
    else:
        F["precision"] = (False, "edge/tick/fee not computable")
    if inp.book is not None and ask is not None and n > 0:
        cost = n * ask + (fee_total or D0)
        total = inp.group_open_cost + cost
        budget = inp.book.bankroll * cfg.luck_budget
        F["luck"] = (total <= budget, f"worst-case loss {total:.2f} (this {cost:.2f} + correlated open {inp.group_open_cost:.2f}) vs budget {budget:.2f} ({cfg.luck_budget:.0%} of bankroll)")
    else:
        F["luck"] = (False, "no book / no planned size")
    F.update(evaluate_way(inp.way, inp, cfg, now))
    return LuckResult({k: F[k] for k in FACTORS})


def _rituals(inp: LuckInput, cfg, n: int, ask, fee_total) -> tuple[bool, str]:
    b = inp.book
    if b is None or ask is None or n <= 0:
        return False, "no book / no planned size"
    cost = n * ask + (fee_total or D0)
    sub = cost if inp.self_in_book else D0
    steps = []
    cat_used = b.open_by_category.get(inp.category, D0) - sub
    ok1 = cat_used + cost <= b.bankroll * cfg.max_category_exposure
    steps.append(f"1 category_cap {'ok' if ok1 else 'FAIL'} ({cat_used + cost:.2f} <= {b.bankroll * cfg.max_category_exposure:.2f})")
    if not ok1:
        return False, " -> ".join(steps)
    ok2 = (b.drawdown < cfg.drawdown_stop and (b.open_cost - sub) + cost <= b.bankroll * cfg.max_open_exposure
           and cost <= b.bankroll * cfg.bet_fraction + Decimal("0.0001"))
    steps.append(f"2 bankroll_limit {'ok' if ok2 else 'FAIL'} (drawdown {b.drawdown:.2%}, open {(b.open_cost - sub) + cost:.2f} <= {b.bankroll * cfg.max_open_exposure:.2f}, bet {cost:.2f} <= {b.bankroll * cfg.bet_fraction:.2f})")
    if not ok2:
        return False, " -> ".join(steps)
    ok3 = inp.ledger_ok is True
    steps.append(f"3 ledger_chain {'ok' if ok3 else 'FAIL/unverified'}")
    return ok3, " -> ".join(steps)


# ------------------------------------------------------------------ helpers shared by the adapters
def oos_cell(rows: list[dict], level: str | None, key: str | None, frac: float = 0.3) -> tuple[int, int] | None:
    """Hit rate of the same calibration cell on the most recent fraction of history (by close time). rows need cat, ttc, p, win, c."""
    if not rows or not level or not key:
        return None
    rows = sorted(rows, key=lambda r: r["c"])
    hold = rows[int(len(rows) * (1 - frac)):]
    n = k = 0
    for r in hold:
        pb = price_bucket(r["p"])
        if pb is None:
            continue
        kk = {"L3": f"{r['cat']}|{r['ttc']}|{pb}", "L2": f"{r['ttc']}|{pb}", "L1": pb}[level]
        if kk == key:
            n += 1
            k += bool(r["win"])
    return n, k


def ceil_fee(n: int, fee_pc: Decimal) -> Decimal:
    return (Decimal(n) * fee_pc).quantize(CENTICENT, rounding=ROUND_CEILING)


def plan_contracts(cfg, book, ask: Decimal, fee_pc: Decimal, ask_size: Decimal | None, category: str) -> int:
    """Same sizing rule as the executors (1% per bet, caps), WITHOUT raising: returns 0 if nothing fits."""
    per_bet = book.bankroll * cfg.bet_fraction
    room_total = book.bankroll * cfg.max_open_exposure - book.open_cost
    room_cat = book.bankroll * cfg.max_category_exposure - book.open_by_category.get(category, D0)
    budget = min(per_bet, room_total, room_cat)
    if budget <= 0 or ask <= 0:
        return 0
    n = int((budget / (ask + fee_pc)).to_integral_value(rounding=ROUND_FLOOR))
    if ask_size is not None:
        n = min(n, int(ask_size.to_integral_value(rounding=ROUND_FLOOR)))
    return max(n, 0)


def group_open_cost(book, category: str, close_time: datetime | None, exclude_position: str | None = None) -> Decimal:
    """Open cost of positions in the same correlation group = same category AND same close day (UTC)."""
    day = close_time.date().isoformat() if close_time else None
    tot = D0
    for p in book.open_positions:
        if exclude_position and p["position_id"] == exclude_position:
            continue
        if p["category"] == category and str(p.get("close_time", ""))[:10] == day:
            tot += Decimal(p["cost"])
    return tot


def build_input(cfg, venue: str, cand, *, book, ledger_ok: bool, sources: list[Source], scan_complete: bool, failures: list[str],
                oos_rows: list[dict] | None, fee_fn: Callable[[int], Decimal], tick: Decimal | None, tick_assumed: bool = False,
                size_verifiable: bool = True) -> LuckInput:
    """Generic adapter for Kalshi Candidate and paperbook.GCand (both expose the same attribute names)."""
    n = plan_contracts(cfg, book, cand.ask, cand.fee_per_contract, cand.ask_size if size_verifiable else None, cand.category)
    return LuckInput(
        venue=venue, ticker=cand.ticker, category=cand.category, close_time=cand.close_time, n_eff=cand.model_n_eff, p_model=cand.p_model,
        lb_z=float(cfg.lb_z), oos=oos_cell(oos_rows or [], cand.model_level, cand.model_key), ask=cand.ask, ask_size=cand.ask_size,
        size_verifiable=size_verifiable, quoted_at=getattr(cand, "quoted_at", None), tick=tick, tick_assumed=tick_assumed, fee_fn=fee_fn,
        status=getattr(cand, "status", ""), result=getattr(cand, "result", ""), sources=sources, scan_complete=scan_complete,
        scan_failures=failures, contracts=n, book=book, ledger_ok=ledger_ok,
        group_open_cost=group_open_cost(book, cand.category, cand.close_time))
