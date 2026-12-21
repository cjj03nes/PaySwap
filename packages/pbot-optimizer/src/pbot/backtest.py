"""Calibration backtest on Kalshi's PUBLIC settled-market history (no auth).

Method (all from public endpoints):
  1. list settled markets (GET /markets?status=settled&mve_filter=exclude, settled after the live/historical cutoff),
     keep binary markets with result yes/no that were open >= horizon + 6h and traded >= MIN_VOLUME contracts
  2. for each horizon H (hours before close_time) fetch hourly candlesticks (GET /markets/candlesticks, batch of 100)
     and take the LAST candle ending at or before close_time - H (look back at most 12h)
  3. entry price = ask of the favourite side at that time: YES ask = yes_ask.close, NO ask = 1 - yes_bid.close.
     Require a sane book: yes_bid > 0 and (yes_ask - yes_bid) <= MAX_SPREAD.
  4. bucket by entry price; compare realised win rate with the mean price (implied probability) and compute net EV per
     $1,000 after Kalshi's taker fee.
Known limits are written to the report (clustered outcomes, price taken from candle close, final-volume filter).
"""
from __future__ import annotations

import json
import math
import random
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from .kalshi import KalshiPublic, parse_ts

DATA = Path(__file__).resolve().parents[2] / "data"
BUCKETS = [(0.50, 0.60), (0.60, 0.70), (0.70, 0.80), (0.80, 0.90), (0.90, 0.95), (0.95, 0.98), (0.98, 0.995)]
MIN_VOLUME = 100       # contracts traded over the market's life (sanity filter; uses final volume)
MAX_SPREAD = 0.10      # reject junk books
LOOKBACK_H = 12
GROUP_H = 6


def fee_float(p: float) -> float:
    """taker fee per contract, continuous (no rounding) = 0.07 * p * (1-p)."""
    return 0.07 * p * (1 - p)


def pnl_per_1000(p: float, win: bool) -> float:
    c = 1000.0 / p
    return c * (1.0 if win else 0.0) - 1000.0 - c * fee_float(p)


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    ph = k / n
    d = 1 + z * z / n
    c = ph + z * z / (2 * n)
    a = z * math.sqrt(ph * (1 - ph) / n + z * z / (4 * n * n))
    return ((c - a) / d, (c + a) / d)


def bucket_of(p: float):
    for lo, hi in BUCKETS:
        last = hi == 0.995
        if lo <= p < hi or (last and p == hi):
            return (lo, hi)
    return None


def summarize(rows: list[dict]) -> list[dict]:
    """rows: {p, win, event}. Returns per-bucket stats."""
    by = defaultdict(list)
    for r in rows:
        b = bucket_of(r["p"])
        if b:
            by[b].append(r)
    out = []
    for b in BUCKETS:
        rs = by.get(b, [])
        n = len(rs)
        if n == 0:
            out.append({"bucket": b, "n": 0})
            continue
        k = sum(1 for r in rs if r["win"])
        mean_p = sum(r["p"] for r in rs) / n
        pnls = [pnl_per_1000(r["p"], r["win"]) for r in rs]
        ev = sum(pnls) / n
        var = sum((x - ev) ** 2 for x in pnls) / max(n - 1, 1)
        se = math.sqrt(var / n)
        lo, hi = wilson(k, n)
        be = mean_p + fee_float(mean_p)  # break-even win rate (approx at mean price)
        out.append({"bucket": b, "n": n, "events": len({r["event"] for r in rs}), "wins": k, "win_rate": k / n,
                    "wilson95": (lo, hi), "mean_price": mean_p, "edge_vs_price": k / n - mean_p,
                    "breakeven_win_rate": be, "ev_per_1000": ev, "ev_ci95": (ev - 1.96 * se, ev + 1.96 * se),
                    "ev_pct": ev / 10.0})
    return out


def fetch_universe(min_settled: datetime, max_settled: datetime, out: Path, log=print) -> int:
    k = KalshiPublic()
    n = kept = 0
    t0 = time.time()
    with out.open("w") as f:
        for m in k.iter_settled_markets(int(min_settled.timestamp()), int(max_settled.timestamp())):
            n += 1
            if m.get("result") not in ("yes", "no") or m.get("market_type") != "binary":
                continue
            o, c = parse_ts(m.get("open_time")), parse_ts(m.get("close_time"))
            if not o or not c or (c - o).total_seconds() < (24 + 6) * 3600:
                continue
            vol = float(m.get("volume_fp") or 0)
            if vol < MIN_VOLUME:
                continue
            f.write(json.dumps({"t": m["ticker"], "e": m["event_ticker"], "o": int(o.timestamp()), "c": int(c.timestamp()),
                                "r": m["result"], "v": vol}) + "\n")
            kept += 1
            if n % 20000 == 0:
                log(f"listed {n} kept {kept} ({round(time.time()-t0)}s)")
    log(f"listed {n} settled markets, kept {kept} (binary yes/no, lifespan>=30h, volume>={MIN_VOLUME})")
    return kept


def pick_price(cs: list[dict], target_ts: int):
    """last candle ending at or before target (within LOOKBACK_H) with a sane two-sided book -> (yes_ask, yes_bid)."""
    best = None
    for c in cs:
        e = c.get("end_period_ts", 0)
        if e > target_ts or e < target_ts - LOOKBACK_H * 3600:
            continue
        try:
            ya = float(c["yes_ask"]["close_dollars"]); yb = float(c["yes_bid"]["close_dollars"])
        except (KeyError, TypeError, ValueError):
            continue
        if best is None or e > best[0]:
            best = (e, ya, yb)
    if not best:
        return None
    _, ya, yb = best
    if yb <= 0 or ya >= 1.0 or ya - yb > MAX_SPREAD or ya < yb:
        return ("bad", ya, yb)
    return ("ok", ya, yb)


def fetch_prices(universe: Path, horizon_h: int, out: Path, sample: int | None, seed: int = 7, log=print) -> dict:
    mk = [json.loads(l) for l in universe.read_text().splitlines()]
    mk = [m for m in mk if m["c"] - m["o"] >= (horizon_h + GROUP_H) * 3600]
    if sample and len(mk) > sample:
        random.Random(seed).shuffle(mk)
        mk = mk[:sample]
    groups = defaultdict(list)
    for m in mk:
        groups[m["c"] // (GROUP_H * 3600)].append(m)
    k = KalshiPublic()
    stats = {"universe": len(mk), "no_candle": 0, "bad_book": 0, "ok": 0}
    t0 = time.time()
    with out.open("w") as f:
        done = 0
        for g, ms in sorted(groups.items()):
            for i in range(0, len(ms), 100):
                chunk = ms[i:i + 100]
                lo = min(m["c"] for m in chunk) - horizon_h * 3600 - LOOKBACK_H * 3600
                hi = max(m["c"] for m in chunk) - horizon_h * 3600
                res = {r["market_ticker"]: r.get("candlesticks", []) for r in k.batch_candlesticks([m["t"] for m in chunk], lo, hi, 60)}
                for m in chunk:
                    pp = pick_price(res.get(m["t"], []), m["c"] - horizon_h * 3600)
                    if pp is None:
                        stats["no_candle"] += 1; continue
                    if pp[0] == "bad":
                        stats["bad_book"] += 1; continue
                    stats["ok"] += 1
                    f.write(json.dumps({"t": m["t"], "e": m["e"], "ya": pp[1], "yb": pp[2], "r": m["r"]}) + "\n")
                done += len(chunk)
            if done and done % 2000 < 100:
                log(f"H={horizon_h}h {done}/{len(mk)} ({round(time.time()-t0)}s) {stats}")
    log(f"H={horizon_h}h done {stats}")
    return stats


def rows_from(prices: Path) -> list[dict]:
    rows = []
    for l in prices.read_text().splitlines():
        d = json.loads(l)
        ask_yes, ask_no = d["ya"], 1.0 - d["yb"]
        if ask_yes >= ask_no:
            p, win = ask_yes, d["r"] == "yes"
        else:
            p, win = ask_no, d["r"] == "no"
        rows.append({"p": p, "win": win, "event": d["e"]})
    return rows


def pick_default_band(stats: list[dict], min_n: int = 300):
    """Best positive net-EV bucket with adequate sample; 'significant' means EV CI lower bound > 0."""
    ok = [s for s in stats if s.get("n", 0) >= min_n]
    pos = [s for s in ok if s["ev_per_1000"] > 0]
    sig = [s for s in pos if s["ev_ci95"][0] > 0]
    return {"best_positive_significant": max(sig, key=lambda s: s["ev_per_1000"]) if sig else None,
            "best_positive": max(pos, key=lambda s: s["ev_per_1000"]) if pos else None,
            "best_any": max(ok, key=lambda s: s["ev_per_1000"]) if ok else None}


def fmt_table(stats: list[dict]) -> str:
    h = f"{'bucket':>11} {'n':>6} {'events':>6} {'win%':>7} {'wilson95':>15} {'mean px':>8} {'edge':>7} {'BE win%':>8} {'EV/$1000':>10} {'EV 95% CI':>20}"
    lines = [h]
    for s in stats:
        b = f"{s['bucket'][0]:.2f}-{s['bucket'][1]:.3f}".rstrip("0")
        if s["n"] == 0:
            lines.append(f"{b:>11} {0:>6}"); continue
        lines.append(f"{b:>11} {s['n']:>6} {s['events']:>6} {s['win_rate']*100:>6.2f}% [{s['wilson95'][0]*100:5.1f},{s['wilson95'][1]*100:5.1f}]"
                     f" {s['mean_price']:>8.4f} {s['edge_vs_price']*100:>+6.2f}% {s['breakeven_win_rate']*100:>7.2f}% {s['ev_per_1000']:>+10.2f} [{s['ev_ci95'][0]:+8.2f},{s['ev_ci95'][1]:+8.2f}]")
    return "\n".join(lines)


def main(argv: list[str]) -> None:
    cmd = argv[0]
    DATA.mkdir(exist_ok=True)
    if cmd == "universe":
        days = int(argv[1]) if len(argv) > 1 else 60
        now = datetime.now(timezone.utc)
        cutoff = datetime(2026, 10, 15, tzinfo=timezone.utc)  # /historical/cutoff market_settled_ts (Dec 14, 2026 check)
        lo = max(cutoff, now.replace(microsecond=0) - __import__("datetime").timedelta(days=days))
        fetch_universe(lo, now, DATA / "universe.jsonl", log=lambda s: print(s, flush=True))
    elif cmd == "prices":
        h = int(argv[1]); sample = int(argv[2]) if len(argv) > 2 else None
        fetch_prices(DATA / "universe.jsonl", h, DATA / f"prices_{h}h.jsonl", sample, log=lambda s: print(s, flush=True))
    elif cmd == "report":
        rep = {}
        for h in (24, 72, 168):
            p = DATA / f"prices_{h}h.jsonl"
            if not p.exists():
                continue
            st = summarize(rows_from(p))
            print(f"\n=== price {h}h before close ===")
            print(fmt_table(st))
            rep[h] = {"stats": st, "pick": pick_default_band(st)}
            pk = rep[h]["pick"]
            for key in ("best_positive_significant", "best_positive", "best_any"):
                s = pk[key]
                print(f"  {key}: " + (f"{s['bucket']} n={s['n']} EV/$1000={s['ev_per_1000']:+.2f}" if s else "none"))
        (DATA / "report.json").write_text(json.dumps(rep, indent=1, default=str))
    else:
        raise SystemExit("usage: backtest universe [days] | prices H [sample] | report")


if __name__ == "__main__":
    main(sys.argv[1:])
