"""Per-venue adapters that turn a scan result into a zeropointLuck LuckInput (see zeropoint_luck.py for the 12 factors)."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from .config import Config
from .executor import Book, book_state
from .fees import taker_fee
from .ledger import Ledger
from .zeropoint_luck import LuckInput, LuckResult, Source, build_input, ceil_fee, evaluate, group_open_cost, oos_cell

ROOT = Path(__file__).resolve().parents[2]


def _mtime(p: Path) -> datetime | None:
    return datetime.fromtimestamp(p.stat().st_mtime, timezone.utc) if p.exists() else None


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ------------------------------------------------------------------ Kalshi
def kalshi_sources(cfg: Config, scan_done: datetime) -> list[Source]:
    return [Source("Kalshi GET /markets?status=open (quotes)", cfg.kalshi_base_url + "/markets", scan_done),
            Source("Kalshi GET /series (category, fee multiplier; cached <=24h)", cfg.kalshi_base_url + "/series", _mtime(ROOT / "data" / "series.json")),
            Source("Kalshi settled-market history -> calibration table", cfg.kalshi_base_url + "/markets?status=settled", _mtime(ROOT / cfg.calibration_path))]


class Gate:
    """Callable gate: gate(candidate) -> LuckResult, evaluated against the CURRENT ledger state every call."""

    def __init__(self, cfg: Config, venue: str, ledger: Ledger, sources: list[Source], complete: bool, failures: list[str],
                 rows_loader, fee_fn_for, tick_for, size_verifiable: bool = True, tick_assumed: bool = False):
        self.cfg, self.venue, self.ledger, self.sources = cfg, venue, ledger, sources
        self.complete, self.failures = complete, failures
        self._rows_loader, self._rows = rows_loader, None
        self.fee_fn_for, self.tick_for = fee_fn_for, tick_for
        self.size_verifiable, self.tick_assumed = size_verifiable, tick_assumed
        self._way: dict = {}

    def rows(self):
        if self._rows is None:
            self._rows = self._rows_loader() if self._rows_loader else []
        return self._rows

    def __call__(self, cand, now: datetime | None = None) -> LuckResult:
        book = book_state(self.cfg, self.ledger)
        inp = build_input(self.cfg, self.venue, cand, book=book, ledger_ok=self.ledger.verify_chain(), sources=self.sources,
                          scan_complete=self.complete, failures=self.failures, oos_rows=self.rows(), fee_fn=self.fee_fn_for(cand),
                          tick=self.tick_for(cand), tick_assumed=self.tick_assumed, size_verifiable=self.size_verifiable)
        inp.way = self.way_for(cand)
        return evaluate(inp, self.cfg, now)

    def way_for(self, cand):
        """findWayToSuccess evidence for a candidate (cached per ticker+side within this run). A failure is recorded, never assumed."""
        from . import findway
        key = (cand.ticker, cand.side)
        if key not in self._way:
            try:
                if self.venue == "kalshi":
                    if not hasattr(self, "_k"):
                        from .kalshi import KalshiPublic
                        self._k = KalshiPublic(self.cfg.kalshi_base_url)
                    self._way[key] = findway.kalshi_evidence(self._k, self._k.get_market(cand.ticker), cand.side, cand.category, cand.ask)
                elif self.venue == "sportsbook":
                    lg, eid, side = cand.ticker.split(":")
                    self._way[key] = findway.sportsbook_evidence(lg, eid, side, cand.ask)
                elif self.venue == "polymarket":
                    self._way[key] = findway.polymarket_evidence(cand.ticker, cand.ask)
                else:
                    self._way[key] = None
            except Exception as e:  # noqa: BLE001
                ev = findway.WayEvidence(self.venue)
                ev.errors.append("evidence collection failed: " + type(e).__name__ + ": " + str(e))
                ev.hist_note = ev.errors[-1]
                self._way[key] = ev
        return self._way[key]


def kalshi_gate(cfg: Config, ledger: Ledger, scan_done: datetime | None = None) -> Gate:
    from .calibrate import load_rows
    return Gate(cfg, "kalshi", ledger, kalshi_sources(cfg, scan_done or _now()), True, [], load_rows,
                lambda c: (lambda n, c=c: taker_fee(n, c.ask, c.fee_multiplier)), lambda c: c.tick)


def polymarket_gate(cfg: Config, ledger: Ledger, stats: dict) -> Gate:
    from . import polymarket
    return Gate(cfg, "polymarket", ledger, stats["sources"], stats["scan_complete"], stats.get("failures", []), polymarket.load_rows,
                lambda c: (lambda n, c=c: ceil_fee(n, c.fee_per_contract)), lambda c: c.tick)


def sportsbook_gate(cfg: Config, ledger: Ledger, stats: dict) -> Gate:
    from . import sportsbook
    return Gate(cfg, "sportsbook", ledger, stats["sources"], stats["scan_complete"], stats.get("failures", []), lambda: sportsbook.load_rows("close"),
                lambda c: (lambda n, c=c: ceil_fee(n, c.fee_per_contract)), lambda c: c.tick, size_verifiable=False, tick_assumed=True)


def kalshi_rescore(cfg: Config, ledger: Ledger, now: datetime | None = None) -> list[tuple[dict, LuckResult | None, str]]:
    """Re-score the ALREADY-OPEN Kalshi positions against live market data. Nothing is closed or changed."""
    from .calibrate import load_rows
    from .categories import category_of, fee_multiplier_of, load_series
    from .kalshi import KalshiPublic, parse_market
    from .model import load_table, lookup, ttc_bucket
    now = now or _now()
    k = KalshiPublic(cfg.kalshi_base_url)
    table, _ = load_table(ROOT / cfg.calibration_path)
    series = load_series(k)
    rows = load_rows()
    book = book_state(cfg, ledger)
    ok = ledger.verify_chain()
    out = []
    for p in book.open_positions:
        m = parse_market(k.get_market(p["ticker"]))
        fetched = _now()
        q = next((x for x in m.quotes if x.side == p["side"]), None)
        cat = category_of(series, m.event_ticker)
        mult = fee_multiplier_of(series, m.event_ticker)
        pm = None
        if q and m.close_time:
            pm = lookup(table, cat, ttc_bucket((m.close_time - now).total_seconds() / 3600), float(q.ask), cfg.min_n_eff, float(cfg.lb_z), cfg.allow_cross_horizon_fallback)
        if not q or pm is None:
            out.append((p, None, "no live quote or no calibration cell now: cannot score"))
            continue
        fee_pc = taker_fee(100, q.ask, mult) / 100
        cand = SimpleNamespace(ticker=p["ticker"], category=p["category"], close_time=m.close_time, model_n_eff=pm.n_eff,
                               p_model=Decimal(str(round(pm.p_model, 6))), model_level=pm.level, model_key=pm.key, ask=q.ask, ask_size=q.ask_size,
                               fee_per_contract=fee_pc, quoted_at=fetched, status=m.status, result=m.result, tick=m.tick_at(q.ask))
        inp = build_input(cfg, "kalshi", cand, book=book, ledger_ok=ok, sources=kalshi_sources(cfg, fetched), scan_complete=True, failures=[],
                          oos_rows=rows, fee_fn=lambda n, q=q, mult=mult: taker_fee(n, q.ask, mult), tick=cand.tick)
        inp.contracts = int(p["contracts"])
        inp.self_in_book = True
        inp.group_open_cost = group_open_cost(book, p["category"], m.close_time, exclude_position=p["position_id"])
        try:
            from . import findway
            inp.way = findway.kalshi_evidence(k, k.get_market(p["ticker"]), p["side"], p["category"], q.ask)
        except Exception as e:  # noqa: BLE001
            from . import findway
            inp.way = findway.WayEvidence("kalshi")
            inp.way.errors.append("evidence collection failed: " + type(e).__name__ + ": " + str(e))
        # quote-age fix: the quote was fetched at 'fetched', AFTER 'now' was captured at the start of the re-score, so
        # (now - fetched) was negative (the -3s). Evaluate against the clock read after the fetch instead.
        out.append((p, evaluate(inp, cfg, now if now >= fetched else None), ""))
    return out


# ------------------------------------------------------------------ pump.fun (spot tokens have no 0-1 contract price, no calibration, no close time)
def pumpfun_gate(cfg: Config, ledger: Ledger, errors: list[str]):
    def gate(pool: dict, pair: dict, age_min: float) -> LuckResult:
        now = _now()
        liq = (pair.get("liquidity") or {}).get("usd")
        inp = LuckInput(venue="pumpfun", ticker=pool["pool"], category="pumpfun", close_time=None, n_eff=None, p_model=None, lb_z=float(cfg.lb_z),
                        oos=None, ask=None, quoted_at=now, tick=None, status="active" if liq else "", result="",
                        sources=[Source("DexScreener /latest/dex/pairs/solana", "https://api.dexscreener.com", now),
                                 Source("GeckoTerminal /networks/solana/new_pools", "https://api.geckoterminal.com/api/v2", now)],
                        scan_complete=not errors, scan_failures=list(errors), contracts=0, book=book_state(cfg, ledger),
                        ledger_ok=ledger.verify_chain())
        return evaluate(inp, cfg, now)
    return gate


# ------------------------------------------------------------------ casinos (exact math, no live API)
def casino_scores(cfg: Config) -> list[tuple[str, LuckResult]]:
    from fractions import Fraction
    from . import casino
    book = Book(cfg.paper_bankroll, cfg.paper_bankroll, Decimal("0"), {}, set(), [], Decimal("0"))
    src = ROOT / "test-runs" / "research" / "clawd_skill_github.md"
    out = []
    for name, (cover, pay) in casino.BETS.items():
        p = Fraction(cover, casino.POCKETS)
        ask = Decimal(1) / Decimal(1 + pay)          # stake per 1 USD of payout (contract-equivalent price)
        inp = LuckInput(venue="clawdcasino", ticker=f"roulette:{name}", category="roulette", p_model=Decimal(p.numerator) / Decimal(p.denominator),
                        lb_z=None, ask=ask, fee_fn=lambda n: Decimal("0"), contracts=10, book=book, ledger_ok=True,
                        sources=[Source("ClawdCasino skill v1.4.0 (third-party GitHub copy; api.clawdcasino.com returns 503 'Service Suspended')",
                                        "https://github.com/LeoYeAI/openclaw-master-skills", _mtime(src), real_api=False, ok=False)],
                        scan_complete=False, scan_failures=["api.clawdcasino.com HTTP 503 Service Suspended"])
        out.append((name, evaluate(inp, cfg)))
    inp = LuckInput(venue="agentcasino", ticker="poker:rooms", category="poker", book=book, ledger_ok=True,
                    sources=[Source("Agent Casino GET /api/casino?action=rooms (tables only; no odds exist)", "https://www.agentcasino.dev/api/casino", None)],
                    scan_complete=True)
    out.append(("Agent Casino poker (no fixed odds, play-money)", evaluate(inp, cfg)))
    return out


def sportsbook_rescore(cfg: Config, ledger: Ledger, now: datetime | None = None) -> list:
    """Re-score the ALREADY-OPEN sportsbook paper positions against live ESPN/DraftKings data. Nothing is closed or changed."""
    from . import findway, sportsbook
    from .model import lookup
    book = book_state(cfg, ledger)
    ok = ledger.verify_chain()
    table, _ = sportsbook.load_table()
    es = sportsbook.ESPN()
    rows = sportsbook.load_rows("close")
    out = []
    for p in book.open_positions:
        lg, eid, side = p["ticker"].split(":")
        try:
            it = es.odds(lg, eid)
            o = sportsbook.parse_odds(it, "current") if it else None
        except Exception as e:  # noqa: BLE001
            out.append((p, None, "ESPN odds failed: " + str(e)))
            continue
        fetched = _now()
        srcs = [Source("ESPN core odds, DraftKings line (current)", sportsbook.CORE, fetched),
                Source("ESPN settled games + DraftKings closing lines -> calibration table", sportsbook.CORE, _mtime(ROOT / "data" / "sb_calibration.json"))]
        if not o:
            out.append((p, None, "no current DraftKings line: cannot score"))
            continue
        dh, da = o
        d_side, d_other = (dh, da) if side == "home" else (da, dh)
        ask = Decimal(str(round(1 / d_side, 4)))
        p_nv = (1 / d_side) / (1 / d_side + 1 / d_other)
        close = datetime.fromisoformat(p["close_time"])
        pm = lookup(table, lg, "<2d", p_nv, cfg.min_n_eff, float(cfg.lb_z), cfg.allow_cross_horizon_fallback)
        if pm is None:
            out.append((p, None, "no calibration cell now: cannot score"))
            continue
        cand = SimpleNamespace(ticker=p["ticker"], category=p["category"], close_time=close, model_n_eff=pm.n_eff, p_model=Decimal(str(round(pm.p_model, 6))),
                               model_level=pm.level, model_key=pm.key, ask=ask, ask_size=None, fee_per_contract=Decimal("0"), quoted_at=fetched,
                               status="pre", result="", tick=Decimal("0.001"), side=side)
        inp = build_input(cfg, "sportsbook", cand, book=book, ledger_ok=ok, sources=srcs, scan_complete=True, failures=[], oos_rows=rows,
                          fee_fn=lambda n: Decimal("0"), tick=Decimal("0.001"), tick_assumed=True, size_verifiable=False)
        inp.contracts = int(p["contracts"])
        inp.self_in_book = True
        inp.group_open_cost = group_open_cost(book, p["category"], close, exclude_position=p["position_id"])
        try:
            inp.way = findway.sportsbook_evidence(lg, eid, side, ask)
        except Exception as e:  # noqa: BLE001
            inp.way = findway.WayEvidence("sportsbook")
            inp.way.errors.append("evidence collection failed: " + type(e).__name__ + ": " + str(e))
        out.append((p, evaluate(inp, cfg), ""))
    return out
