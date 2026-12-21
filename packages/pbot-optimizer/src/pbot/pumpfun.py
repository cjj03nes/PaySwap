"""pump.fun PAPER trader on PUBLIC Solana market data. No wallet, no keys, no orders: simulated fills only.

Data sources (all keyless, GET only):
  * GeckoTerminal public API (api.geckoterminal.com, ~30 calls/min): pool discovery (new_pools, dex pools) and 1-minute OHLCV history
  * DexScreener public API (api.dexscreener.com, ~300 calls/min): live price polling for the live-paper session
  (pump.fun's own frontend API is mostly 404/403/Cloudflare-blocked from this box: see test-runs/pumpfun-sources.txt)

STRATEGY "early-momentum scalp" (explicit, pre-registered before looking at results):
  entry : pool age >= 5 min, price up >= +20% over the last 5 min, USD volume over the last 5 min >= $1,000
  fill  : next candle open + slippage (backtest) / the next polled price + slippage (live)
  exits : take-profit +25%, stop-loss -15% (stop wins ties inside one candle), time stop 15 min (exit at close)
  size  : 1% of the $1,000 paper bankroll = $10 per trade, one trade per token, max 25% of bankroll open
COSTS (assumptions, each stated):
  * pump.fun / PumpSwap trading fee: 1.25% each side (pump.fun/docs/fees, updated 7 Dec 2026: bonding curve 1.25% total; PumpSwap 1.25% to 0.30%
    depending on market cap; using the max for every trade is conservative). Block0 fee not modelled (only applies to same-block buys).
  * slippage: 1.0% adverse per side on top of fee. ASSUMPTION (not measured): real price impact scales with trade size / pool reserves.
  * priority fee + Solana network fee: $0.03 per side. ASSUMPTION (about 0.0005 SOL).
KNOWN BIASES (all flatter the strategy): survivorship (backtest pools are picked by 24h activity, which is only known after the fact),
  no rug / honeypot / failed-sell modelling, candle-based fills ignore intra-candle order, exits assume liquidity exists at the stop.
"""
from __future__ import annotations

import json
import math
import random
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from .model import Z95
from .httpx_util import PublicGet
from .model import wilson_lower

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data"

GT = "https://api.geckoterminal.com/api/v2"
DS = "https://api.dexscreener.com"
PUMP_DEXES = ("pump-fun", "pumpswap")


@dataclass(frozen=True)
class Strategy:
    name: str = "early-momentum-scalp"
    min_age_min: int = 5
    lookback_min: int = 5
    min_ret: float = 0.20
    min_vol_usd: float = 1000.0
    take_profit: float = 0.25
    stop_loss: float = 0.15
    time_stop_min: int = 15
    fee_rate: float = 0.0125          # per side
    slippage: float = 0.01            # per side
    fixed_fee_usd: float = 0.03       # per side
    size_usd: float = 10.0            # 1% of $1,000


# ------------------------------------------------------------------ simulation (pure, tested)
def round_trip(entry_px: float, exit_px: float, st: Strategy) -> float:
    """Net P&L in USD of a $size round trip. entry_px / exit_px are the raw quoted prices (before slippage/fees)."""
    buy_px = entry_px * (1 + st.slippage)
    sell_px = exit_px * (1 - st.slippage)
    tokens = (st.size_usd * (1 - st.fee_rate) - st.fixed_fee_usd) / buy_px
    proceeds = tokens * sell_px * (1 - st.fee_rate) - st.fixed_fee_usd
    return proceeds - st.size_usd


def fill_gaps(candles: list) -> list:
    """GeckoTerminal only returns minutes that had trades. Insert flat zero-volume candles at the previous close so index == minute."""
    out = []
    for c in sorted(candles, key=lambda r: r[0]):
        if out:
            prev = out[-1]
            t = prev[0] + 60
            while t < c[0]:
                out.append([t, prev[4], prev[4], prev[4], prev[4], 0.0])
                t += 60
        out.append(list(c))
    return out


def simulate_token(candles: list, st: Strategy, entry_index: int | None = None) -> dict | None:
    """candles: ascending [ts, o, h, l, c, v_usd] 1-minute. Returns a trade dict or None. One trade per token.
    entry_index overrides the signal (used by the random-entry control)."""
    n = len(candles)
    t0 = candles[0][0]
    i = st.lookback_min
    sig = None
    if entry_index is not None:
        sig = entry_index
    else:
        while i < n - 2:
            if (candles[i][0] - t0) / 60 >= st.min_age_min:
                base = candles[i - st.lookback_min][4]
                ret = candles[i][4] / base - 1 if base > 0 else 0
                vol = sum(c[5] for c in candles[i - st.lookback_min + 1: i + 1])
                if ret >= st.min_ret and vol >= st.min_vol_usd:
                    sig = i
                    break
            i += 1
    if sig is None or sig + 2 >= n:
        return None
    entry = candles[sig + 1][1]                       # next candle open
    if entry <= 0:
        return None
    tp, sl = entry * (1 + st.take_profit), entry * (1 - st.stop_loss)
    exit_px, why, j_exit = None, "time", None
    last = min(n - 1, sig + 1 + st.time_stop_min)
    for j in range(sig + 1, last + 1):
        o, h, l, c = candles[j][1:5]
        if j > sig + 1 and o <= sl:
            exit_px, why, j_exit = o, "stop(gap)", j
        elif l <= sl:
            exit_px, why, j_exit = sl, "stop", j
        elif j > sig + 1 and o >= tp:
            exit_px, why, j_exit = o, "tp(gap)", j
        elif h >= tp:
            exit_px, why, j_exit = tp, "tp", j
        if exit_px is not None:
            break
    if exit_px is None:
        if last < sig + 1 + st.time_stop_min:   # data ended before the time stop: cannot know the exit
            return None
        exit_px, j_exit = candles[last][4], last
    pnl = round_trip(entry, exit_px, st)
    return {"entry_ts": candles[sig + 1][0], "entry_px": entry, "exit_px": exit_px, "why": why, "mins": j_exit - sig - 1,
            "pnl_usd": pnl, "ret": pnl / st.size_usd}


def summarize_trades(trades: list[dict], size_usd: float, z: float = 0.67) -> dict:
    n = len(trades)
    if n == 0:
        return {"n": 0}
    wins = sum(1 for t in trades if t["pnl_usd"] > 0)
    total = sum(t["pnl_usd"] for t in trades)
    return {"n": n, "wins": wins, "hit_rate": wins / n, "wilson_lb_z067": wilson_lower(wins, n, z), "wilson_lb_z196": wilson_lower(wins, n, Z95),
            "pnl_usd": total, "pnl_per_1000_staked": total / (n * size_usd) * 1000,
            "mean_ret": total / (n * size_usd), "tp": sum(t["why"].startswith("tp") for t in trades),
            "stop": sum(t["why"].startswith("stop") for t in trades), "time": sum(t["why"] == "time" for t in trades)}


# ------------------------------------------------------------------ data collection
def gt_client() -> PublicGet:
    return PublicGet(GT, min_interval=2.3)


def discover_pools(g: PublicGet, max_age_h: float = 24.0, pages: int = 5, log=print) -> dict:
    """Return {pool_address: meta} for pump.fun / PumpSwap pools created in the last max_age_h hours."""
    now = datetime.now(timezone.utc)
    out: dict = {}

    def add(pools, source):
        for p in pools:
            a = p["attributes"]
            dex = p["relationships"]["dex"]["data"]["id"]
            if dex not in PUMP_DEXES or not a.get("pool_created_at"):
                continue
            created = datetime.fromisoformat(a["pool_created_at"].replace("Z", "+00:00"))
            age_h = (now - created).total_seconds() / 3600
            if age_h > max_age_h or age_h < 1.5:      # need >=90 min of history after creation
                continue
            out.setdefault(a["address"], {"pool": a["address"], "name": a["name"], "dex": dex, "created": a["pool_created_at"],
                                          "source": source, "reserve_usd": a.get("reserve_in_usd"),
                                          "h24_vol": (a.get("volume_usd") or {}).get("h24")})

    for dex in PUMP_DEXES:
        for sort in ("h24_tx_count_desc", "h24_volume_usd_desc"):
            for pg in range(1, pages + 1):
                d = g.get(f"/networks/solana/dexes/{dex}/pools", {"page": pg, "sort": sort})
                if not d or not d.get("data"):
                    break
                add(d["data"], f"{dex}/{sort}")
        log(f"  discovered so far: {len(out)} pools (after {dex})")
    return out


def fetch_ohlcv(g: PublicGet, pool: str, hours: float = 16.0) -> list:
    d = g.get(f"/networks/solana/pools/{pool}/ohlcv/minute", {"aggregate": 1, "limit": 1000, "currency": "usd"})
    if not d:
        return []
    rows = d["data"]["attributes"]["ohlcv_list"]
    rows.sort(key=lambda r: r[0])
    return rows


def collect(max_pools: int = 120, log=print) -> dict:
    DATA.mkdir(exist_ok=True)
    g = gt_client()
    pools = discover_pools(g, log=log)
    log(f"discovered {len(pools)} candidate pools; fetching 1-minute OHLCV for up to {max_pools}")
    items = list(pools.values())
    random.Random(7).shuffle(items)          # unbiased pick among the discovered pools
    out = DATA / "pf_ohlcv.jsonl"
    done = 0
    with out.open("w") as f:
        for m in items[:max_pools]:
            try:
                rows = fetch_ohlcv(g, m["pool"])
            except RuntimeError as e:
                log(f"  OHLCV failed for {m['pool']}: {e}")
                continue
            f.write(json.dumps({**m, "candles": rows}) + "\n")
            done += 1
            if done % 20 == 0:
                log(f"  fetched {done} pools")
    return {"pools_discovered": len(pools), "pools_fetched": done, "api_calls": g.calls}


def load_pools() -> list[dict]:
    p = DATA / "pf_ohlcv.jsonl"
    return [json.loads(l) for l in p.read_text().splitlines() if l.strip()]


def backtest(st: Strategy | None = None, seed: int = 11) -> dict:
    """HISTORICAL BACKTEST on GeckoTerminal 1-minute OHLCV. Its costs are the ASSUMPTIONS in Strategy (fee_rate, slippage, fixed_fee_usd),
    not live router quotes; the live paper session (live_session) uses real curve quotes and real fees instead."""
    st = st or Strategy()
    pools = load_pools()
    trades, ctrl = [], []
    rng = random.Random(seed)
    usable = 0
    truncated = 0
    for m in pools:
        c = m["candles"]
        if len(c) < 40:
            continue
        created = datetime.fromisoformat(m["created"].replace("Z", "+00:00")).timestamp()
        if c[0][0] - created > 600:       # history must start within 10 min of pool creation (else age is unknown): skip, count it
            truncated += 1
            continue
        c = fill_gaps(c)
        usable += 1
        t = simulate_token(c, st)
        if t:
            trades.append({**t, "pool": m["pool"], "name": m["name"]})
        # control: same exits, enter at a random minute (>=5 min of age) instead of on a signal
        k = rng.randint(max(st.lookback_min, st.min_age_min) + 1, max(st.lookback_min + 2, len(c) - st.time_stop_min - 3))
        if k < len(c) - 3:
            tc = simulate_token(c, st, entry_index=k)
            if tc:
                ctrl.append({**tc, "pool": m["pool"], "name": m["name"]})
    return {"strategy": st, "pools_loaded": len(pools), "pools_usable": usable, "pools_skipped_history_truncated": truncated, "signal": summarize_trades(trades, st.size_usd),
            "control_random_entry": summarize_trades(ctrl, st.size_usd), "trades": trades}


# ------------------------------------------------------------------ live paper session (real-time polling)
def live_session(minutes: float = 25.0, st: Strategy | None = None, ledger_path: Path | None = None, poll_s: float = 15.0,
                 discover_s: float = 60.0, log=print, clock=time.time, sleep=time.sleep, gate=None, errors: list | None = None,
                 luck_checks: bool = True, ds_check_get=None, cfg=None) -> dict:
    """Poll for NEW pump.fun / PumpSwap pools in real time and paper-trade the early-momentum scalp. Unbiased (no hindsight in the
    universe: every newly created pool we can see is watched). Signals use DexScreener's own 5-minute change/volume fields; the fill is
    the NEXT poll's price (one-poll latency) plus slippage and fees. Exits are checked on each poll and filled at that polled price
    (which can be worse than the TP/SL level: no assumption of perfect fills). Open positions at the end are marked at the last price."""
    from .ledger import Ledger
    st = st or Strategy()
    ledger = Ledger(ledger_path or (ROOT / "ledger" / "pumpfun-paper.jsonl"))
    g, ds = gt_client(), PublicGet(DS, min_interval=0.25)
    t_end = clock() + minutes * 60
    watch: dict[str, dict] = {}
    seen_new = signals = 0
    last_disc = 0.0
    errors = errors if errors is not None else []
    sess = {"signals": 0, "opened": 0, "closed": 0, "pools_seen": 0, "polls": 0, "gated_out": 0, "errors": errors}
    # REAL FILLS (Christian: "Include real fees and real data"): router quotes from the live on-chain bonding curve + real fees. No fallback estimates:
    # if any real source fails, that trade is skipped and the failing source is logged.
    from .pumptx.paperfill import FillUnavailable, RealFillEngine
    from .prices import fetch_prices
    engine = RealFillEngine()
    sess.update({"fill_provider": engine.provider_name, "skipped_no_real_quote": 0, "skipped_reasons": {}, "closed_trades": []})
    log(f"  fills: REAL curve quotes via pumptx router, provider={engine.provider_name}; fees = on-chain pump FeeConfig + provider fee + base fee + priority fee "
        f"(getRecentPrioritizationFees median x simulated CU) + ATA/volume-account rent on first buy")

    # zeropointLuck BEFORE/AFTER every paper buy and every paper sell/exit (t179u). SCORE-ONLY: never blocks, never changes a decision.
    from .luck_exec import fmt, pumpfun_check, record_after, safe
    if cfg is None:
        from .config import load_config
        cfg = load_config(ROOT / "config.toml")

    def zcheck(w, phase, held):
        if not luck_checks:
            return None
        return safe(lambda: pumpfun_check(cfg, ledger, w, phase, errors, ds_get=ds_check_get, held=held), phase, "DexScreener /latest/dex/pairs/solana")

    def skip(w, why_src, why):
        sess["skipped_no_real_quote"] += 1
        sess["skipped_reasons"][why_src] = sess["skipped_reasons"].get(why_src, 0) + 1
        log(f"  SKIP {w['name']} ({w['pool']}): {why_src}: {why}")

    def eligible(w) -> bool:
        if w["dex"] != "pump-fun":
            skip(w, "graduated/PumpSwap pool", "not a bonding-curve pool"); w["done"] = True; return False
        if w.get("quote") not in (None, "So11111111111111111111111111111111111111112"):
            skip(w, "non-SOL pair", f"quote token {w.get('quote')}"); return False
        if not w.get("mint"):
            skip(w, "mint unknown", "GeckoTerminal pool has no base token id"); return False
        return True

    def close(pos, px, why, ts, w=None):
        try:
            fs = engine.sell(pos["mint"], pos["buy"]["tokens"])
        except FillUnavailable as e:
            errors.append(f"exit quote failed for {pos['pid']} {pos['mint']}: {e}")
            log(f"  EXIT DEFERRED {pos['pid']} {pos['name']} ({why}): {e} -- no estimated exit is used")
            pos["exit_pending"] = why
            return False
        zb = zcheck({"pool": pos["pool"]}, "before:exit", True)
        b = pos["buy"]
        pnl_sol = fs["net_proceeds_sol"] - b["total_cost_sol"]
        pnl = pnl_sol * pos["sol_usd"]
        rec_x = ledger.append("SETTLE", position_id=pos["pid"], ticker=pos["pool"], side="long", result=why, outcome="WON" if pnl_sol > 0 else "LOST",
                      **({"zeropoint_luck_before": zb} if zb is not None else {}),
                      payout=str(round(fs["net_proceeds_sol"] * pos["sol_usd"], 4)), pnl=str(round(pnl, 4)), exit_px=px, mins_held=round((ts - pos["t_open"]) / 60, 1),
                      sell_gross_sol=fs["gross_sol"], sell_pump_fee_sol=fs["pump_fee_sol"], sell_provider_fee_sol=fs["provider_fee_sol"],
                      sell_price_impact_pct=fs["price_impact_pct"], sell_base_fee_sol=fs["base_fee_sol"], sell_priority_fee_sol=fs["priority_fee_sol"],
                      sell_net_proceeds_sol=fs["net_proceeds_sol"], buy_total_cost_sol=b["total_cost_sol"], pnl_sol=pnl_sol,
                      sell_effective_price_sol=fs["effective_price_sol"])
        za = None
        if zb is not None:
            za = zcheck({"pool": pos["pool"]}, "after:exit", False)
            record_after(ledger, {**rec_x, "venue": "pumpfun"}, za)
        pos["closed"] = True
        sess["closed"] += 1
        sess["closed_trades"].append({"pid": pos["pid"], "name": pos["name"], "why": why, "pnl_sol": pnl_sol, "pnl_usd": pnl,
                                      "cost_sol": b["total_cost_sol"], "proceeds_sol": fs["net_proceeds_sol"]})
        log(f"  CLOSE {pos['pid']} {pos['name']} {why} | sell gross {fs['gross_sol']:.6f} SOL | pump fee {fs['pump_fee_sol']:.6f} | provider fee {fs['provider_fee_sol']:.6f} "
            f"| impact {fs['price_impact_pct']:.3f}% | base {fs['base_fee_sol']:.6f} | priority {fs['priority_fee_sol']:.6f} | net proceeds {fs['net_proceeds_sol']:.6f} "
            f"| cost {b['total_cost_sol']:.6f} | pnl {pnl_sol:+.6f} SOL" + (f" | EXIT {fmt(zb, za)}" if zb is not None else ""))
        return True

    while clock() < t_end:
        now = clock()
        if now - last_disc >= discover_s:
            last_disc = now
            try:
                d = g.get("/networks/solana/new_pools", {"page": 1})
                for p in (d or {}).get("data", []):
                    a, dex = p["attributes"], p["relationships"]["dex"]["data"]["id"]
                    if dex in PUMP_DEXES and a["address"] not in watch:
                        watch[a["address"]] = {"pool": a["address"], "name": a["name"], "dex": dex, "created": a["pool_created_at"], "pos": None,
                                               "mint": ((p.get("relationships") or {}).get("base_token", {}).get("data", {}).get("id") or "").replace("solana_", "") or None,
                                               "quote": ((p.get("relationships") or {}).get("quote_token", {}).get("data", {}).get("id") or "").replace("solana_", "") or None,
                                               "pending": False, "done": False, "first_seen": now}
                        sess["pools_seen"] += 1
            except RuntimeError as e:
                errors.append(f"GeckoTerminal new_pools: {e}")
                log(f"  SOURCE FAILED: GeckoTerminal new_pools: {e}")
        active = [w for w in watch.values() if not w["done"]]
        for i in range(0, len(active), 30):
            chunk = active[i:i + 30]
            try:
                d = ds.get("/latest/dex/pairs/solana/" + ",".join(w["pool"] for w in chunk))
            except RuntimeError as e:
                errors.append(f"DexScreener pairs: {e}")
                log(f"  SOURCE FAILED: DexScreener pairs: {e}")
                continue
            sess["polls"] += 1
            by = {p["pairAddress"]: p for p in (d or {}).get("pairs") or []}
            ts = clock()
            for w in chunk:
                p = by.get(w["pool"])
                if not p or not p.get("priceUsd"):
                    continue
                px = float(p["priceUsd"])
                age_min = (ts - datetime.fromisoformat(w["created"].replace("Z", "+00:00")).timestamp()) / 60
                pos = w["pos"]
                if pos is None and w["pending"]:                      # signal on the previous poll: fill now, from the live curve
                    w["pending"] = False
                    if sum(1 for x in watch.values() if x["pos"] and not x["pos"].get("closed")) < 25 and eligible(w):
                        try:
                            sol_usd = float(fetch_prices()["sol_usd"])
                            fb = engine.buy(w["mint"], st.size_usd / sol_usd)
                        except FillUnavailable as e:
                            skip(w, e.source, e.why); w["done"] = True; continue
                        except Exception as e:                       # noqa: BLE001  (SOL price source failed)
                            skip(w, "SOL/USD price", repr(e)); w["done"] = True; continue
                        zb = zcheck(w, "before:buy", False)
                        pid = f"P{len(ledger.records()) + 1:05d}"
                        pos = w["pos"] = {"pid": pid, "pool": w["pool"], "name": w["name"], "entry_px": px, "entry_spot_sol": fb["spot_price_sol"], "t_open": ts,
                                          "mint": w["mint"], "buy": fb,
                                          "sol_usd": sol_usd}
                        rec_o = ledger.append("OPEN", position_id=pid, venue="pumpfun", ticker=w["pool"], event_ticker=w["pool"], title=w["name"], side="long",
                                      price=str(px), cost=str(st.size_usd), category="pumpfun", strategy=st.name, age_min=round(age_min, 1),
                                      dex=w["dex"], liq_usd=(p.get("liquidity") or {}).get("usd"), mint=w["mint"], sol_usd=sol_usd,
                                      fill="PAPER fill from live on-chain bonding-curve quote (pumptx router); no order sent",
                                      fill_provider=fb["provider"], gross_sol=fb["gross_sol"], tokens=fb["tokens"], pump_fee_sol=fb["pump_fee_sol"],
                                      provider_fee_sol=fb["provider_fee_sol"], price_impact_pct=fb["price_impact_pct"], base_fee_sol=fb["base_fee_sol"],
                                      priority_fee_sol=fb["priority_fee_sol"], ata_rent_sol=fb["ata_rent_sol"], uva_rent_sol=fb["uva_rent_sol"],
                                      total_cost_sol=fb["total_cost_sol"], effective_price_sol=fb["effective_price_sol"], spot_price_sol=fb["spot_price_sol"],
                                      **({"zeropoint_luck_before": zb} if zb is not None else {}))
                        za = None
                        if zb is not None:
                            za = zcheck(w, "after:buy", True)
                            record_after(ledger, rec_o, za)
                        sess["opened"] += 1
                        log(f"  OPEN {pid} {w['name']} [{w['mint']}] gross {fb['gross_sol']:.6f} SOL -> {fb['tokens']:,.2f} tokens | pump fee {fb['pump_fee_sol']:.6f} "
                            f"| provider fee {fb['provider_fee_sol']:.6f} | impact {fb['price_impact_pct']:.3f}% | base {fb['base_fee_sol']:.6f} | priority {fb['priority_fee_sol']:.6f} "
                            f"| ATA rent {fb['ata_rent_sol']:.6f} | vol-acct rent {fb['uva_rent_sol']:.6f} | total cost {fb['total_cost_sol']:.6f} SOL | age {age_min:.1f}m" + (f" | {fmt(zb, za)}" if zb is not None else ""))
                elif pos is None and not w["done"]:
                    ch5 = (p.get("priceChange") or {}).get("m5")
                    v5 = (p.get("volume") or {}).get("m5") or 0
                    if age_min >= st.min_age_min and ch5 is not None and ch5 / 100 >= st.min_ret and v5 >= st.min_vol_usd and age_min < 60:
                        sess["signals"] += 1
                        if gate is not None:                       # zeropointLuck gate: exactly 12/12 or no trade
                            lk = gate(w, p, age_min)
                            log(f"  SIGNAL {w['name']} age {age_min:.1f}m 5m change {ch5:+.0f}% 5m vol ${v5:.0f} p_model none | {lk.short()}")
                            from .config import Config as _C, luck_blocks
                            if luck_blocks(_C()) and not lk.full:
                                sess["gated_out"] += 1
                                w["done"] = True
                                continue
                        else:
                            log(f"  SIGNAL {w['name']} age {age_min:.1f}m 5m change {ch5:+.0f}% 5m vol ${v5:.0f}")
                        w["pending"] = True
                    elif age_min > 60:
                        w["done"] = True
                elif pos is not None and not pos.get("closed"):
                    # exit trigger from the LIVE curve spot price (real on-chain state), exits filled by a real sell quote at exit time
                    held = (ts - pos["t_open"]) / 60
                    try:
                        spot = engine.curve_state(pos["mint"])["spot_price_sol"]
                    except FillUnavailable as e:
                        errors.append(f"curve read failed for open {pos['pid']} {pos['mint']}: {e}")
                        log(f"  CURVE READ FAILED {pos['pid']} {pos['name']}: {e} -- exit check skipped this poll")
                        continue
                    if spot >= pos["entry_spot_sol"] * (1 + st.take_profit):
                        w["done"] = close(pos, spot, "tp", ts)
                    elif spot <= pos["entry_spot_sol"] * (1 - st.stop_loss):
                        w["done"] = close(pos, spot, "stop", ts)
                    elif held >= st.time_stop_min:
                        w["done"] = close(pos, spot, "time", ts)
        sleep(poll_s)
    for w in watch.values():                                            # session end: exit open positions with a real sell quote from the live curve
        pos = w["pos"]
        if pos and not pos.get("closed"):
            try:
                spot = engine.curve_state(pos["mint"])["spot_price_sol"]
            except FillUnavailable as e:
                spot = None
                errors.append(f"final curve read failed for {pos['mint']}: {e}")
            close(pos, spot, "session-end(MTM)", clock())
    sess["still_open_unpriced"] = [w["pos"]["pid"] for w in watch.values() if w["pos"] and not w["pos"].get("closed")]
    sess["watched_total"] = len(watch)
    return sess

