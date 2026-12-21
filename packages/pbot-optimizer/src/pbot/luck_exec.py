"""zeropointLuck BEFORE / AFTER every paper execution (Christian t179u, Dec 14 2026).

SCORE-ONLY: these checks never block and never change an opening rule (zeropoint_luck_mode stays "score").
  before : the full 17-factor check on live data fetched immediately BEFORE the paper fill.
  after  : the full 17-factor check on live data RE-FETCHED immediately AFTER the fill is recorded in the ledger, so it sees the post-fill
           quote, price impact, and the book that now contains (open) or no longer contains (settle/exit) the position.
The ledger is append-only, so the execution record (OPEN / SETTLE) carries "zeropoint_luck_before", and the matching "zeropoint_luck_after"
is written in a LUCK_AFTER record appended right after it (same position_id; for_seq = the execution record's seq). Old records are never
rewritten, so the hash chain of old records is unchanged. book_state / reports only read OPEN and SETTLE, so LUCK_AFTER changes no balance.
If a live source fails, the check is {"status": "unavailable: <source>"}: nothing is estimated.
At settlement the market is no longer open: the after check is still computed on the live data and carries a "note" saying so (factors such
as 'possibility' then fail honestly), or is "unavailable" when no live quote exists any more.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(t: datetime) -> str:
    return t.isoformat(timespec="seconds")


def snap(res, phase: str, note: str = "", data_at: datetime | None = None) -> dict:
    d = {"status": "ok", "phase": phase, "at": _iso(_now()), "score_only": True}
    if data_at:
        d["data_fetched_at"] = _iso(data_at)
    d.update(res.as_record())
    d["score_pct"] = str(res.pct)
    d["findway"] = f"{res.way_passed}/5"
    d["factors"] = {k: bool(ok) for k, (ok, _) in res.factors.items()}
    if note:
        d["note"] = note
    return d


def unavailable(phase: str, source: str, why: str = "") -> dict:
    return {"status": f"unavailable: {source}", "phase": phase, "at": _iso(_now()), "why": str(why)[:300], "score_only": True}


def safe(fn, phase: str, source: str) -> dict:
    """Run a check; any unexpected exception becomes 'unavailable', never an estimate, and never stops the paper execution."""
    try:
        return fn()
    except Exception as e:                                                   # noqa: BLE001
        return unavailable(phase, source, repr(e))


def _pct(d: dict | None) -> str:
    if not d:
        return "n/a"
    if d.get("status") != "ok":
        return str(d.get("status", "n/a"))
    return f"{d['score_pct']}% (findWay {d['findway']})"


def fmt(before: dict | None, after: dict | None) -> str:
    s = f"zpl before {_pct(before)} -> after {_pct(after)}"
    if after and after.get("status") == "ok" and after.get("note"):
        s += f" [{after['note']}]"
    return s


def record_after(ledger, rec: dict, after: dict) -> dict:
    """Append the LUCK_AFTER record belonging to execution record rec (append-only; the chain stays valid)."""
    return ledger.append("LUCK_AFTER", position_id=rec.get("position_id"), for_seq=rec.get("seq"), for_event=rec.get("event"),
                         venue=rec.get("venue", "kalshi"), ticker=rec.get("ticker"), zeropoint_luck_after=after)


def after_for(ledger, seq: int) -> dict | None:
    for r in ledger.records():
        if r.get("event") == "LUCK_AFTER" and r.get("for_seq") == seq:
            return r.get("zeropoint_luck_after")
    return None


def _apply_position(inp, book, cand_category, close_time, position, group_open_cost):
    if position is None:
        return
    inp.contracts = int(position["contracts"])
    still_open = any(p["position_id"] == position["position_id"] for p in book.open_positions)
    inp.self_in_book = still_open          # after an open the position is in the book; after a settlement/exit it is not
    inp.group_open_cost = group_open_cost(book, cand_category, close_time, exclude_position=position["position_id"])


# ---------------------------------------------------------------------------------------------- Kalshi
class KalshiChecks:
    def __init__(self, cfg, ledger, client=None):
        from .kalshi import KalshiPublic
        self.cfg, self.ledger = cfg, ledger
        self.k = client or KalshiPublic(cfg.kalshi_base_url)
        self._loaded = False

    def _load(self):
        from .calibrate import load_rows
        from .categories import load_series
        from .model import load_table
        if not self._loaded:
            self._series = load_series(self.k)
            self._table, _ = load_table(ROOT / self.cfg.calibration_path)
            self._rows = load_rows()
            self._loaded = True

    def check(self, ticker: str, side: str, phase: str, position: dict | None = None, settlement: bool = False) -> dict:
        from . import findway
        from .categories import category_of, fee_multiplier_of
        from .executor import book_state
        from .fees import taker_fee
        from .kalshi import parse_market
        from .luck_adapters import kalshi_sources
        from .model import lookup, ttc_bucket
        from .zeropoint_luck import build_input, evaluate, group_open_cost
        try:
            self._load()
        except Exception as e:                                                   # noqa: BLE001
            return unavailable(phase, "Kalshi series / calibration data", repr(e))
        try:
            raw = self.k.get_market(ticker)
            fetched = _now()
            m = parse_market(raw)
        except Exception as e:                                                   # noqa: BLE001
            return unavailable(phase, f"Kalshi GET /markets/{ticker}", repr(e))
        note = ""
        if settlement or m.status not in ("active", "open") or m.result:
            note = (f"market no longer open at settlement (status '{m.status}', result '{m.result or '-'}'); "
                    f"scored on the live data at settlement time, not a pass")
        q = next((x for x in m.quotes if x.side == side), None)
        if q is None or not (Decimal("0") < q.ask < Decimal("1")):
            if note or settlement:
                return unavailable(phase, f"Kalshi live quote for {ticker} {side}",
                                   "no usable ask remains; " + (note or "market no longer open at settlement"))
            q_missing = True
        else:
            q_missing = False
        cat = category_of(self._series, m.event_ticker)
        mult = fee_multiplier_of(self._series, m.event_ticker)
        now = _now()
        ask = None if q_missing else q.ask
        pm = None
        if m.close_time and ask is not None:
            pm = lookup(self._table, cat, ttc_bucket((m.close_time - now).total_seconds() / 3600), float(ask),
                        self.cfg.min_n_eff, float(self.cfg.lb_z), self.cfg.allow_cross_horizon_fallback)
        fee_pc = taker_fee(100, ask, mult) / 100 if ask is not None else Decimal("0")
        cand = SimpleNamespace(ticker=ticker, category=cat, close_time=m.close_time, model_n_eff=pm.n_eff if pm else None,
                               p_model=Decimal(str(round(pm.p_model, 6))) if pm else None, model_level=pm.level if pm else None,
                               model_key=pm.key if pm else None, ask=ask if ask is not None else Decimal("0"),
                               ask_size=q.ask_size if q is not None else None, fee_per_contract=fee_pc, quoted_at=fetched,
                               status=m.status, result=m.result, tick=m.tick_at(ask) if ask is not None else None, side=side)
        if q_missing:
            cand.ask = Decimal("0")            # unusable quote: plan_contracts plans 0; odds/math then fail on the missing price (ask recorded below)
        book = book_state(self.cfg, self.ledger)
        inp = build_input(self.cfg, "kalshi", cand, book=book, ledger_ok=self.ledger.verify_chain(), sources=kalshi_sources(self.cfg, fetched),
                          scan_complete=True, failures=[], oos_rows=self._rows,
                          fee_fn=(lambda n: taker_fee(n, ask, mult)) if ask is not None else (lambda n: Decimal("0")), tick=cand.tick)
        if q_missing:
            inp.ask = None
        _apply_position(inp, book, cat, m.close_time, position, group_open_cost)
        try:
            inp.way = findway.kalshi_evidence(self.k, raw, side, cat, ask)
        except Exception as e:                                                   # noqa: BLE001
            inp.way = findway.WayEvidence("kalshi")
            inp.way.errors.append("evidence collection failed: " + type(e).__name__ + ": " + str(e))
        if q_missing:
            note = (note + "; " if note else "") + "no usable live ask at check time (scored as missing quote, not estimated)"
        return snap(evaluate(inp, self.cfg, _now()), phase, note=note, data_at=fetched)


# ---------------------------------------------------------------------------------------------- Polymarket / sportsbook
class GenericChecks:
    def __init__(self, cfg, ledger, venue: str):
        self.cfg, self.ledger, self.venue = cfg, ledger, venue
        self._table = self._rows = None

    def check(self, ticker: str, side: str, phase: str, position: dict | None = None, settlement: bool = False, close_time=None) -> dict:
        try:
            if self.venue == "polymarket":
                return self._pm(ticker, phase, position, settlement)
            return self._sb(ticker, side, phase, position, settlement, close_time)
        except Exception as e:                                                   # noqa: BLE001
            return unavailable(phase, f"{self.venue} live data", repr(e))

    def _finish(self, cand, phase, position, fee_fn, tick, sources, rows, note, way, fetched, size_verifiable=True, tick_assumed=False):
        from .executor import book_state
        from .zeropoint_luck import build_input, evaluate, group_open_cost
        book = book_state(self.cfg, self.ledger)
        inp = build_input(self.cfg, self.venue, cand, book=book, ledger_ok=self.ledger.verify_chain(), sources=sources, scan_complete=True,
                          failures=[], oos_rows=rows, fee_fn=fee_fn, tick=tick, tick_assumed=tick_assumed, size_verifiable=size_verifiable)
        _apply_position(inp, book, cand.category, cand.close_time, position, group_open_cost)
        inp.way = way
        return snap(evaluate(inp, self.cfg, _now()), phase, note=note, data_at=fetched)

    def _pm(self, ticker, phase, position, settlement):
        import json
        from . import findway, polymarket
        from .model import lookup, ttc_bucket
        from .zeropoint_luck import Source, ceil_fee
        if self._table is None:
            try:
                self._table, _ = polymarket.load_table()
                self._rows = polymarket.load_rows()
            except Exception as e:                                               # noqa: BLE001
                return unavailable(phase, "Polymarket calibration table", repr(e))
        cid, idx = ticker.split(":")
        idx = int(idx)
        pm = polymarket.Polymarket()
        try:
            d = pm.gamma.get("/markets", {"condition_ids": cid})
            if not d:     # real API: gamma /markets?condition_ids omits CLOSED markets unless closed=true is passed
                d = pm.gamma.get("/markets", {"condition_ids": cid, "closed": "true"})
        except Exception as e:                                                   # noqa: BLE001
            return unavailable(phase, "Polymarket gamma GET /markets?condition_ids", repr(e))
        if not d:
            return unavailable(phase, "Polymarket gamma GET /markets?condition_ids", "market not found")
        m = d[0]
        toks = json.loads(m["clobTokenIds"])
        end = polymarket.parse_dt(m.get("endDate"))
        note = ""
        if settlement or m.get("closed") or not m.get("acceptingOrders", True):
            note = (f"market no longer open at settlement (closed={m.get('closed')}, acceptingOrders={m.get('acceptingOrders')}); "
                    f"scored on the live data at settlement time, not a pass")
        try:
            ask, size, tick = pm.best_ask(toks[idx])
        except Exception as e:                                                   # noqa: BLE001
            return unavailable(phase, "Polymarket CLOB GET /book", repr(e))
        fetched = _now()
        missing = ask is None or not (Decimal("0") < ask < Decimal("1"))
        if missing and (note or settlement):
            return unavailable(phase, "Polymarket CLOB GET /book", "no usable ask remains; " + (note or "market no longer open at settlement"))
        if missing:
            ask = None
            note = "no usable live ask at check time (scored as missing quote, not estimated)"
        cat, (rate, ex) = polymarket.category_of(m), polymarket.fee_params(m)
        now = _now()
        pmod = None
        if end and ask is not None:
            pmod = lookup(self._table, cat, ttc_bucket((end - now).total_seconds() / 3600), float(ask), self.cfg.min_n_eff, float(self.cfg.lb_z),
                          self.cfg.allow_cross_horizon_fallback)
        fee_pc = Decimal(str(round(polymarket.fee_per_contract(float(ask), rate, ex), 6))) if ask is not None else Decimal("0")
        cand = SimpleNamespace(ticker=ticker, category=cat, close_time=end, model_n_eff=pmod.n_eff if pmod else None,
                               p_model=Decimal(str(round(pmod.p_model, 6))) if pmod else None, model_level=pmod.level if pmod else None,
                               model_key=pmod.key if pmod else None, ask=ask, ask_size=size, fee_per_contract=fee_pc, quoted_at=fetched,
                               status="active" if (not m.get("closed") and m.get("acceptingOrders", True)) else "closed", result="", tick=tick, side="")
        try:
            way = findway.polymarket_evidence(ticker, ask)
        except Exception as e:                                                   # noqa: BLE001
            way = findway.WayEvidence("polymarket")
            way.errors.append("evidence collection failed: " + type(e).__name__ + ": " + str(e))
        srcs = [Source("Polymarket gamma GET /markets?condition_ids (fresh)", "https://gamma-api.polymarket.com/markets", fetched),
                Source("Polymarket CLOB GET /book (asks, tick size; fresh)", "https://clob.polymarket.com/book", fetched)]
        return self._finish(cand, phase, position, lambda n: ceil_fee(n, fee_pc), tick, srcs, self._rows, note, way, fetched)

    def _sb(self, ticker, side, phase, position, settlement, close_time=None):
        from . import findway, sportsbook
        from .model import lookup
        from .zeropoint_luck import Source
        if self._table is None:
            try:
                self._table, _ = sportsbook.load_table()
                self._rows = sportsbook.load_rows("close")
            except Exception as e:                                               # noqa: BLE001
                return unavailable(phase, "sportsbook calibration table", repr(e))
        lg, eid, sd = ticker.split(":")
        es = sportsbook.ESPN()
        state = None
        try:
            s = es.site.get(f"/{sportsbook.LEAGUES[lg]}/summary", {"event": eid})
            state = s["header"]["competitions"][0]["status"]["type"]["state"] if s else None
        except Exception:                                                        # noqa: BLE001
            state = None
        try:
            it = es.odds(lg, eid)
            o = sportsbook.parse_odds(it, "current") if it else None
        except Exception as e:                                                   # noqa: BLE001
            return unavailable(phase, "ESPN core odds (DraftKings current line)", repr(e))
        fetched = _now()
        note = ""
        if state is not None and state != "pre":
            note = f"game no longer open for betting at settlement (ESPN state '{state}'); scored on the live data at settlement time, not a pass"
        elif settlement:
            note = f"settlement-time check, but ESPN still reports state '{state}'; scored on the live data as it is"
        if not o:
            return unavailable(phase, "ESPN core odds (DraftKings current line)", "no current line" + ("; " + note if note else ""))
        dh, da = o
        d_side, d_other = (dh, da) if sd == "home" else (da, dh)
        ask = Decimal(str(round(1 / d_side, 4)))
        p_nv = (1 / d_side) / (1 / d_side + 1 / d_other)
        close = datetime.fromisoformat(position["close_time"]) if position is not None and position.get("close_time") else close_time
        pm = lookup(self._table, lg, "<2d", p_nv, self.cfg.min_n_eff, float(self.cfg.lb_z), self.cfg.allow_cross_horizon_fallback)
        cand = SimpleNamespace(ticker=ticker, category=lg, close_time=close, model_n_eff=pm.n_eff if pm else None,
                               p_model=Decimal(str(round(pm.p_model, 6))) if pm else None, model_level=pm.level if pm else None,
                               model_key=pm.key if pm else None, ask=ask, ask_size=None, fee_per_contract=Decimal("0"), quoted_at=fetched,
                               status="pre" if state in (None, "pre") else state, result="", tick=Decimal("0.001"), side=sd)
        try:
            way = findway.sportsbook_evidence(lg, eid, sd, ask)
        except Exception as e:                                                   # noqa: BLE001
            way = findway.WayEvidence("sportsbook")
            way.errors.append("evidence collection failed: " + type(e).__name__ + ": " + str(e))
        srcs = [Source("ESPN core odds, DraftKings line (current; fresh)", sportsbook.CORE, fetched)]
        return self._finish(cand, phase, position, lambda n: Decimal("0"), Decimal("0.001"), srcs, self._rows, note, way, fetched,
                            size_verifiable=False, tick_assumed=True)


# ---------------------------------------------------------------------------------------------- pump.fun
def pumpfun_check(cfg, ledger, pool: dict, phase: str, errors: list | None = None, ds_get=None, held: bool = False) -> dict:
    """Fresh DexScreener pair data for this pool + the same 17-factor input the pump.fun gate builds (spot tokens: no 0-1 price, no
    calibration, no close time; findWay evidence is not collected for pump.fun, exactly as in the gate)."""
    from .executor import book_state
    from .zeropoint_luck import LuckInput, Source, evaluate
    if ds_get is None:
        from .httpx_util import PublicGet
        from .pumpfun import DS
        ds_get = PublicGet(DS, min_interval=0.25).get
    try:
        d = ds_get("/latest/dex/pairs/solana/" + pool["pool"])
        pair = ((d or {}).get("pairs") or [None])[0]
    except Exception as e:                                                       # noqa: BLE001
        return unavailable(phase, "DexScreener /latest/dex/pairs/solana", repr(e))
    if not pair:
        return unavailable(phase, "DexScreener /latest/dex/pairs/solana", "pool not returned")
    fetched = _now()
    liq = (pair.get("liquidity") or {}).get("usd")
    inp = LuckInput(venue="pumpfun", ticker=pool["pool"], category="pumpfun", close_time=None, n_eff=None, p_model=None, lb_z=float(cfg.lb_z),
                    oos=None, ask=None, quoted_at=fetched, tick=None, status="active" if liq else "", result="",
                    sources=[Source("DexScreener /latest/dex/pairs/solana (fresh fetch)", "https://api.dexscreener.com", fetched),
                             Source("GeckoTerminal /networks/solana/new_pools", "https://api.geckoterminal.com/api/v2", fetched)],
                    scan_complete=not errors, scan_failures=list(errors or []), contracts=0, book=book_state(cfg, ledger),
                    ledger_ok=ledger.verify_chain())
    note = "paper position held at check time" if held else ""
    return snap(evaluate(inp, cfg, _now()), phase, note=note, data_at=fetched)

