"""Polymarket PAPER / RESEARCH adapter. READ ONLY, KEYLESS, GET ONLY. Polymarket is not open to US traders: this is research, not a venue Christian can use.

Real-API notes (verified Dec 14, 2026):
  * gamma-api.polymarket.com/markets: limit is capped at 100 and offset >= ~3000 is refused ("use /markets/keyset"); deep paging uses
    GET /markets/keyset with next_cursor.
  * CLOB price history (clob.polymarket.com/prices-history) is RETIRED (HTTP 410). The replacement is
    GET data-api.polymarket.com/v2/prices-history?token_id=...&start=&end=&bucketSeconds=  (public, no key).
  * CLOB GET /book?token_id=... is public; asks are listed worst-first, so the best ask is the MINIMUM ask price.
  * fees: per-market feesEnabled + feeSchedule {rate, exponent}; fee per contract = rate * (p*(1-p))**exponent (takers).
  * history 'price' is the API's bucket price (not a quoted ask). The live scan uses the real CLOB ask, which is >= that price, so the
    live rule is slightly stricter than the calibration it relies on.
"""
from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from .config import Config
from .httpx_util import PublicGet
from .model import PRICE_EDGES, build_table, price_bucket, ttc_bucket, wilson_lower, wilson_upper
from .paperbook import GCand, qualify

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data"
HORIZONS = {24: "<2d", 72: "2-5d"}


def parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    s = s.replace(" ", "T")
    if s.endswith("+00"):
        s += ":00"
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)


def category_of(m: dict) -> str:
    ev = (m.get("events") or [{}])[0]
    c = ev.get("seriesSlug") or (ev.get("slug") or m.get("slug") or "other").split("-")[0]
    return str(c)[:40]


def event_id(m: dict) -> str:
    return str((m.get("events") or [{}])[0].get("id") or m.get("conditionId"))


def fee_params(m: dict) -> tuple[float, float]:
    fs = m.get("feeSchedule") or {}
    if m.get("feesEnabled") and fs.get("rate") is not None:
        return float(fs["rate"]), float(fs.get("exponent", 1))
    return 0.0, 1.0


def fee_per_contract(p: float, rate: float, exp: float) -> float:
    return rate * (p * (1 - p)) ** exp


def pnl_per_1000(p: float, win: bool, rate: float, exp: float) -> float:
    c = 1000.0 / p
    return c * (1.0 if win else 0.0) - 1000.0 - c * fee_per_contract(p, rate, exp)


class Polymarket:
    def __init__(self):
        self.gamma = PublicGet("https://gamma-api.polymarket.com", min_interval=0.05)
        self.clob = PublicGet("https://clob.polymarket.com", min_interval=0.05)
        self.data = PublicGet("https://data-api.polymarket.com", min_interval=0.03)

    def iter_closed(self, days: float, min_volume: float):
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        cursor, seen = "", set()
        while True:
            p = {"closed": "true", "limit": 100, "order": "closedTime", "ascending": "false", "volume_num_min": min_volume}
            if cursor:
                p["after_cursor"] = cursor          # real API: the page-token parameter is 'after_cursor' ('cursor' is silently ignored and repeats page 1)
            d = self.gamma.get("/markets/keyset", p)
            fresh = 0
            for m in d["markets"]:
                if m["conditionId"] in seen:
                    continue
                seen.add(m["conditionId"])
                fresh += 1
                ct = parse_dt(m.get("closedTime"))
                if ct and ct < cutoff:
                    return
                yield m
            if d["markets"] and not fresh:
                raise RuntimeError("Polymarket keyset pagination returned no new markets (cursor not advancing) - stopping")
            cursor = d.get("next_cursor") or ""
            if not cursor:
                return

    def history(self, token_id: str, start: int, end: int, bucket: int = 3600) -> list:
        d = self.data.get("/v2/prices-history", {"token_id": token_id, "start": start, "end": end, "bucketSeconds": bucket})
        return (d or {}).get("data", [])

    def best_ask(self, token_id: str):
        """(best ask, size at that price, tick size) from the public CLOB book. Asks are listed worst-first, so min() is the best ask."""
        b = self.clob.get("/book", {"token_id": token_id})
        if not b or not b.get("asks"):
            return None, Decimal("0"), None
        asks = [(Decimal(a["price"]), Decimal(a["size"])) for a in b["asks"]]
        px = min(a[0] for a in asks)
        tick = Decimal(str(b["tick_size"])) if b.get("tick_size") else None
        return px, sum(s for p, s in asks if p == px), tick


def usable_closed(m: dict) -> dict | None:
    """Return normalised info for a resolved, 2-outcome market that resolved at/just after its endDate; else None."""
    try:
        outs = json.loads(m["outcomes"])
        prices = [float(x) for x in json.loads(m["outcomePrices"])]
        toks = json.loads(m["clobTokenIds"])
    except (KeyError, ValueError, TypeError):
        return None
    if len(outs) != 2 or len(toks) != 2 or sorted(prices) != [0.0, 1.0]:
        return None
    end, closed = parse_dt(m.get("endDate")), parse_dt(m.get("closedTime"))
    if not end or not closed or m.get("umaResolutionStatus") not in (None, "resolved"):
        return None
    if not (-3600 <= (closed - end).total_seconds() <= 2 * 86400):      # resolved at/after the end date, within 2 days
        return None
    created = parse_dt(m.get("createdAt") or m.get("startDate"))
    if not created:
        return None
    return {"created": int(created.timestamp()), "cid": m["conditionId"], "event": event_id(m), "cat": category_of(m), "end": int(end.timestamp()),
            "win_idx": prices.index(1.0), "tokens": toks, "fee": fee_params(m), "title": m.get("question", "")}


def row_from_history(info: dict, hist: list) -> list[dict]:
    rows = []
    pts = sorted((h["timestamp"], h["price"]) for h in hist)
    for H, ttc in HORIZONS.items():
        target = info["end"] - H * 3600
        cand = [(t, p) for t, p in pts if t + 3600 <= target and t >= target - 12 * 3600]
        if not cand:
            continue
        p0 = cand[-1][1]
        fav = 0 if p0 >= 0.5 else 1
        p = p0 if fav == 0 else 1 - p0
        rows.append({"t": info["cid"], "event": info["event"], "p": round(p, 4), "win": info["win_idx"] == fav, "h": H, "ttc": ttc,
                     "cat": info["cat"], "c": info["end"], "rate": info["fee"][0], "exp": info["fee"][1]})
    return rows


def collect(days: float = 45, min_volume: float = 2000, max_markets: int = 25000, workers: int = 8, log=print) -> dict:
    DATA.mkdir(exist_ok=True)
    pm = Polymarket()
    infos, seen = [], 0
    for m in pm.iter_closed(days, min_volume):
        seen += 1
        u = usable_closed(m)
        if u and u["end"] - u["created"] >= 25 * 3600:       # must have existed >= 25h before its end date, else no t-24h price can exist
            infos.append(u)
        if len(infos) >= max_markets:
            break
        if seen % 1000 == 0:
            log(f"  listed {seen} closed markets, {len(infos)} usable")
    log(f"listed {seen} closed markets (closed in last {days:g}d, volume >= {min_volume:g}); usable binary/resolved-at-end: {len(infos)}")

    def work(u):
        try:
            return u, pm.history(u["tokens"][0], u["end"] - 80 * 3600, u["end"])
        except RuntimeError as e:
            return u, e

    rows, failed = [], 0
    with ThreadPoolExecutor(workers) as ex:
        for k, (u, h) in enumerate(ex.map(work, infos), 1):
            if isinstance(h, Exception):
                failed += 1
                continue
            rows += row_from_history(u, h)
            if k % 500 == 0:
                log(f"  histories {k}/{len(infos)}  rows {len(rows)}  failed {failed}")
    if infos and failed > 0.2 * len(infos):
        raise RuntimeError(f"Polymarket price-history API failed for {failed}/{len(infos)} markets - stopping, not using partial data")
    (DATA / "pm_rows.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
    return {"closed_listed": seen, "usable_markets": len(infos), "history_failed": failed, "rows": len(rows),
            "events": len({r["event"] for r in rows}), "api_calls": pm.gamma.calls + pm.data.calls}


def load_rows() -> list[dict]:
    return [json.loads(l) for l in (DATA / "pm_rows.jsonl").read_text().splitlines() if l.strip()]


def calibrate(cfg: Config, log=print) -> tuple[dict, dict]:
    rows = load_rows()
    z = float(cfg.lb_z)
    table = build_table(rows, z)
    meta = {"rows": len(rows), "markets": len({r["t"] for r in rows}), "events": len({r["event"] for r in rows}),
            "first_close": datetime.fromtimestamp(min(r["c"] for r in rows), timezone.utc).isoformat(),
            "last_close": datetime.fromtimestamp(max(r["c"] for r in rows), timezone.utc).isoformat(), "lb_z": z,
            "built": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    (DATA / "pm_calibration.json").write_text(json.dumps({"meta": meta, "table": table}))
    return table, meta


def load_table() -> tuple[dict, dict]:
    d = json.loads((DATA / "pm_calibration.json").read_text())
    return d["table"], d["meta"]


def _by_event_stats(rows):
    from collections import defaultdict
    by = defaultdict(list)
    for r in rows:
        by[r["event"]].append(r["win"])
    return len(by), sum(sum(v) / len(v) for v in by.values())


def selected(table, rows, cfg: Config, price_key="p"):
    from .model import lookup
    sel = []
    for r in rows:
        pm = lookup(table, r["cat"], r["ttc"], r[price_key], cfg.min_n_eff, float(cfg.lb_z))
        if not pm:
            continue
        fee = fee_per_contract(r["p"], r.get("rate", 0.0), r.get("exp", 1.0))
        if (cfg.min_p_model is None or pm.p_model >= float(cfg.min_p_model)) and pm.p_model - r["p"] - fee > float(cfg.min_edge):
            sel.append({**r, "p_model": pm.p_model})
    return sel


def summarize_sel(sel: list[dict]) -> dict:
    if not sel:
        return {"n": 0}
    n = len(sel)
    k = sum(r["win"] for r in sel)
    ev = sum(pnl_per_1000(r["p"], r["win"], r.get("rate", 0.0), r.get("exp", 1.0)) for r in sel) / n
    ne, ke = _by_event_stats(sel)
    return {"n": n, "events": ne, "wins": k, "hit_rate": k / n, "wilson95": (wilson_lower(k, n), wilson_upper(k, n)),
            "mean_p_model": sum(r["p_model"] for r in sel) / n, "mean_ask": sum(r["p"] for r in sel) / n, "ev_per_1000": ev}


def oos_test(cfg: Config) -> dict:
    """Train the table on the earliest 70% of markets (by close time), apply the live rule to the latest 30%."""
    rows = sorted(load_rows(), key=lambda r: r["c"])
    mk = sorted({r["t"]: r["c"] for r in rows}.items(), key=lambda kv: kv[1])
    cut = mk[int(len(mk) * 0.7)][1]
    train = [r for r in rows if r["c"] < cut]
    test = [r for r in rows if r["c"] >= cut]
    table = build_table(train, float(cfg.lb_z))
    sel = selected(table, test, cfg)
    return {"train_rows": len(train), "test_rows": len(test), "selected": summarize_sel(sel)}


def scan(cfg: Config, table: dict, now: datetime | None = None, log=print) -> tuple[list[GCand], dict]:
    """Open, order-book-enabled markets closing within cfg.max_days_to_resolution days; real CLOB asks."""
    now = now or datetime.now(timezone.utc)
    pm = Polymarket()
    lo = now + timedelta(hours=cfg.min_hours_to_resolution)
    hi = now + timedelta(days=cfg.max_days_to_resolution)
    # lowest price bucket in which ANY calibrated cell could reach p_model >= min_p_model (principled pre-filter, not a guess)
    qual_buckets = set()
    for lvl in ("L3", "L2"):
        for key, c in table.get(lvl, {}).items():
            if c["n_eff"] >= cfg.min_n_eff and (cfg.min_p_model is None or wilson_lower(c["k_eff"], c["n_eff"], float(cfg.lb_z)) >= float(cfg.min_p_model)):
                qual_buckets.add(key.split("|")[-1])
    floor = min((float(b.split("-")[0]) for b in qual_buckets), default=1.0)
    stats = {"markets_listed": 0, "in_window": 0, "prefilter_pass": 0, "books_fetched": 0, "calibrated_buckets": sorted(qual_buckets)}
    cands: list[GCand] = []
    cursor, seen_ids = "", set()
    while True:
        p = {"closed": "false", "active": "true", "limit": 100, "end_date_min": lo.strftime("%Y-%m-%dT%H:%M:%SZ"),
             "end_date_max": hi.strftime("%Y-%m-%dT%H:%M:%SZ"), "order": "volume24hr", "ascending": "false"}
        if cursor:
            p["after_cursor"] = cursor
        d = pm.gamma.get("/markets/keyset", p)
        before = len(seen_ids)
        for m in d["markets"]:
            if m["conditionId"] in seen_ids:
                continue
            seen_ids.add(m["conditionId"])
            stats["markets_listed"] += 1
            try:
                outs, prices, toks = json.loads(m["outcomes"]), [float(x) for x in json.loads(m["outcomePrices"])], json.loads(m["clobTokenIds"])
            except (KeyError, ValueError, TypeError):
                continue
            end = parse_dt(m.get("endDate"))
            if len(outs) != 2 or len(toks) != 2 or not end or not m.get("enableOrderBook") or not m.get("acceptingOrders"):
                continue
            if not (lo <= end <= hi):
                continue
            stats["in_window"] += 1
            ttc = ttc_bucket((end - now).total_seconds() / 3600)
            cat, (rate, ex) = category_of(m), fee_params(m)
            for i in (0, 1):
                if prices[i] < max(floor - 0.03, 0.5):
                    continue
                stats["prefilter_pass"] += 1
                ask, size, tick = pm.best_ask(toks[i])
                quoted = datetime.now(timezone.utc)
                stats["books_fetched"] += 1
                if ask is None or not (Decimal("0") < ask < Decimal("1")) or size < cfg.min_ask_size:
                    continue
                if Decimal(str(m.get("volume24hr") or 0)) < cfg.min_volume_24h:
                    continue
                fee_pc = Decimal(str(round(fee_per_contract(float(ask), rate, ex), 6)))
                q = qualify(cfg, table, cat, ttc, float(ask), ask, fee_pc)
                if q:
                    p_model, pmod, edge = q
                    cands.append(GCand("polymarket", m["conditionId"] + f":{i}", event_id(m), m.get("question", ""), outs[i].lower(), ask, size,
                                       end, cat, p_model, pmod.level, pmod.key, pmod.n_eff, fee_pc, edge, note=f"token {toks[i][:12]}...",
                                       status="active", result="", quoted_at=quoted, tick=tick))
        cursor = d.get("next_cursor") or ""
        if not cursor or not d["markets"]:
            break
        if len(seen_ids) == before:
            raise RuntimeError("Polymarket keyset pagination returned no new markets (cursor not advancing) - stopping")
    cands.sort(key=lambda c: float(c.edge / c.ask), reverse=True)
    done = datetime.now(timezone.utc)
    from .zeropoint_luck import Source
    stats["scan_complete"] = True
    stats["sources"] = [Source("Polymarket gamma GET /markets/keyset (open markets)", "https://gamma-api.polymarket.com/markets/keyset", done),
                        Source("Polymarket CLOB GET /book (asks, tick size)", "https://clob.polymarket.com/book", done),
                        Source("Polymarket settled-market history (gamma + data-api v2 prices-history) -> calibration table", "https://data-api.polymarket.com/v2/prices-history",
                               datetime.fromtimestamp((DATA / "pm_calibration.json").stat().st_mtime, timezone.utc))]
    return cands, stats


def resolve_factory():
    pm = Polymarket()

    def resolve(p: dict):
        cid = p["ticker"].split(":")[0]
        side_idx = int(p["ticker"].split(":")[1])
        d = pm.gamma.get("/markets", {"condition_ids": cid})
        if not d:
            return None
        m = d[0]
        if not m.get("closed") or m.get("umaResolutionStatus") != "resolved":
            return None
        prices = [float(x) for x in json.loads(m["outcomePrices"])]
        if sorted(prices) != [0.0, 1.0]:
            return f"void/non-binary result {prices}"
        return "won" if prices[side_idx] == 1.0 else "lost"
    return resolve
