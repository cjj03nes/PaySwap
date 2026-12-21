"""CLI. Every command is read-only against Kalshi's public API and paper-only locally."""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from . import backtest
from .config import Config, load_config, rule_text
from .errors import CapExceeded
from .executor import book_state, open_paper_position
from .config import luck_blocks
from .luck_adapters import kalshi_gate, kalshi_rescore
from .funding import creator_fee_funding
from .kalshi import KalshiPublic
from .ledger import Ledger
from .prices import PriceUnavailable, fetch_prices, pbot_market_cap
from .categories import load_series
from .model import load_table
from .report import calibration_report, format_report
from .scanner import scan
from .settle import settle_positions
from .split import compute_split, run_payouts

ROOT = Path(__file__).resolve().parents[2]
CATEGORY_CACHE = ROOT / "data" / "event_categories.json"


def cfg_from(args) -> Config:
    ov = {k: getattr(args, k, None) for k in ("min_p_model", "min_edge", "min_n_eff", "lb_z", "paper_bankroll", "bet_fraction",
                                              "max_days_to_resolution", "min_ask_size", "min_volume_24h", "min_open_interest")}
    if ov.get("min_n_eff") is not None:
        ov["min_n_eff"] = int(ov["min_n_eff"])
    return load_config(ROOT / "config.toml", **ov)


def cmd_scan(args) -> int:
    cfg = cfg_from(args)
    cal = ROOT / cfg.calibration_path
    if not cal.exists():
        print(f"NO CALIBRATION TABLE at {cal}: run 'backtest report' first. No bets without a model.")
        return 2
    table, meta = load_table(cal)
    k = KalshiPublic(cfg.kalshi_base_url)
    series_map = load_series(k)
    cands, n = scan(k.iter_open_markets(), cfg, table, series_map)
    print(f"rule: {rule_text(cfg)}; "
          f"min ask size {cfg.min_ask_size}, min 24h vol {cfg.min_volume_24h}, min OI {cfg.min_open_interest}")
    print(f"calibration: {meta.get('rows')} historical rows, settled {meta.get('first_settle')} .. {meta.get('last_settle')}")
    print(f"examined {n} open non-combo markets -> {len(cands)} qualifying sides")
    gate = kalshi_gate(cfg, Ledger(ROOT / cfg.ledger_path))
    for c in cands[: args.top]:
        print(f"  {c.ticker:<46} {c.side.upper():<3} ask {c.ask}  p_model {c.p_model:.4f} edge {c.edge:+.4f}  [{c.category}, {c.model_level} n_eff {c.model_n_eff}]"
              f"  size {c.ask_size:>7}  closes {c.close_time:%Y-%m-%d %H:%MZ} ({c.days_to_resolution:.1f}d)  vol {c.volume}  vol24h {c.volume_24h}"
              f"  | {gate(c).short()}")
    if args.open:
        from .luck_exec import KalshiChecks, after_for, fmt, record_after, safe
        ledger = Ledger(ROOT / cfg.ledger_path)
        checks = KalshiChecks(cfg, ledger, k)
        opened = skipped = 0
        for c in cands:
            lk = gate(c)      # always scored + logged; blocks only if zeropoint_luck_mode == "gate"
            before = safe(lambda: checks.check(c.ticker, c.side, "before:open"), "before:open", "Kalshi live data")
            try:
                rec = open_paper_position(cfg, ledger, c, luck=lk, extra={"zeropoint_luck_before": before})
                opened += 1
                record_after(ledger, rec, safe(lambda: checks.check(c.ticker, c.side, "after:open", position=rec), "after:open", "Kalshi live data"))
                print(f"  PAPER OPEN {rec['position_id']} {c.ticker} {c.side.upper()} x{rec['contracts']} @ {c.ask} fee {rec['fee']} cost {rec['cost']} p_model {c.p_model} [{c.category}] {lk.short() if lk else ''} | {fmt(before, after_for(ledger, rec['seq']))}")
            except CapExceeded as e:
                skipped += 1
                if skipped <= 5:
                    print(f"  skip {c.ticker}: {e}")
        b = book_state(cfg, ledger)
        print(f"opened {opened} paper positions, skipped {skipped} (caps). open cost {b.open_cost} of bankroll {b.bankroll}")
    return 0


def cmd_settle(args) -> int:
    cfg = cfg_from(args)
    k = KalshiPublic(cfg.kalshi_base_url)
    from .luck_exec import KalshiChecks, after_for, fmt
    ledger = Ledger(ROOT / cfg.ledger_path)
    n0 = len(ledger.records())
    out = settle_positions(cfg, ledger, k.get_market, checks=KalshiChecks(cfg, ledger, k))
    print(out)
    for r in ledger.records()[n0:]:
        if r["event"] == "SETTLE":
            print(f"  SETTLE {r['position_id']} {r['ticker']} {r['outcome']} | {fmt(r.get('zeropoint_luck_before'), after_for(ledger, r['seq']))}")
    return 0


def cmd_status(args) -> int:
    cfg = cfg_from(args)
    ledger = Ledger(ROOT / cfg.ledger_path)
    b = book_state(cfg, ledger)
    print(f"MODE=PAPER  ledger chain ok: {ledger.verify_chain()}  records: {len(ledger.records())}")
    print(f"bankroll {b.bankroll}  peak {b.peak}  drawdown {b.drawdown:.2%} (stop {cfg.drawdown_stop:.0%})  realized pnl {b.realized_pnl}")
    print(f"open positions {len(b.open_positions)}  open cost {b.open_cost} ({(b.open_cost / b.bankroll):.1%} of bankroll, cap {cfg.max_open_exposure:.0%})")
    for cat, v in sorted(b.open_by_category.items()):
        print(f"  {cat:<24} {v}  ({v / b.bankroll:.1%}, cap {cfg.max_category_exposure:.0%})")
    for p in b.open_positions:
        print(f"  {p['position_id']} {p['ticker']} {p['side'].upper()} x{p['contracts']} @ {p['price']} p_model {p.get('p_model')} cost {p['cost']} closes {p['close_time'][:16]}")
    print(format_report(calibration_report(ledger)))
    return 0



def _z(t):
    """UTC ISO -> Phoenix-local label."""
    from datetime import timedelta
    if not t:
        return "?"
    d = datetime.fromisoformat(str(t).replace("Z", "+00:00"))
    return (d - timedelta(hours=7)).strftime("%b %d %H:%M MST")


def cmd_cycle(args) -> int:
    """settle -> scan --open -> status, PAPER only. Exit 3 with a clear message if Kalshi's public API fails."""
    import httpx
    cfg = cfg_from(args)
    print(f"=== pbot cycle (PAPER) {datetime.now().strftime('%b %d %Y %H:%M')} MST ===")
    cal = ROOT / cfg.calibration_path
    if not cal.exists():
        print(f"ERROR: no calibration table at {cal}. Nothing was changed.")
        return 2
    if cfg.mode != "PAPER":
        print("ERROR: mode is not PAPER")
        return 2
    table, meta = load_table(cal)
    ledger = Ledger(ROOT / cfg.ledger_path)
    if not ledger.verify_chain():
        print("ERROR: ledger hash chain is broken - refusing to continue.")
        return 4
    k = KalshiPublic(cfg.kalshi_base_url)
    phase = "settle"
    try:
        # ---- 1. settle ----
        from .luck_exec import KalshiChecks, after_for, fmt, record_after, safe
        checks = KalshiChecks(cfg, ledger, k)
        before = len(ledger.records())
        s = settle_positions(cfg, ledger, k.get_market, checks=checks)
        settled = [r for r in ledger.records()[before:] if r["event"] == "SETTLE"]
        # ---- 2. scan + open ----
        phase = "scan"
        series_map = load_series(k)
        cands, examined = scan(k.iter_open_markets(), cfg, table, series_map)
        opened, skipped = [], {}
        gate = kalshi_gate(cfg, ledger)
        luck_seen = []
        for cd in cands:
            lk = gate(cd)     # always scored + logged; blocks only if zeropoint_luck_mode == "gate"
            if lk is not None:
                luck_seen.append((cd, lk))
            zb = safe(lambda: checks.check(cd.ticker, cd.side, "before:open"), "before:open", "Kalshi live data")
            try:
                rec_o = open_paper_position(cfg, ledger, cd, luck=lk, extra={"zeropoint_luck_before": zb})
                record_after(ledger, rec_o, safe(lambda: checks.check(cd.ticker, cd.side, "after:open", position=rec_o), "after:open", "Kalshi live data"))
                opened.append((rec_o, cd))
            except CapExceeded as e:
                key = str(e).split(":")[0]
                skipped[key] = skipped.get(key, 0) + 1
    except (httpx.HTTPError, RuntimeError, KeyError, ValueError) as e:
        print(f"KALSHI API FAILED during {phase}: {type(e).__name__}: {e}")
        print("No data was invented. Positions already settled in this run (if any) are recorded in the ledger; re-run later.")
        return 3

    # ---- 3. status summary ----
    b = book_state(cfg, ledger)
    print(f"rule: {rule_text(cfg)}")
    print(f"settled this run: {len(settled)} (won {s['won']}, lost {s['lost']}); still open/pending {s['pending']}"
          + (f"; needs review {s['needs_review']}" if s["needs_review"] else ""))
    for r in settled:
        print(f"  {r['outcome']:<4} {r['position_id']} {r['ticker']} {r['side'].upper()} result={r['result']} pnl {Decimal(r['pnl']):+.2f}"
              + (f"  SETTLE {fmt(r.get('zeropoint_luck_before'), after_for(ledger, r['seq']))}" if "zeropoint_luck_before" in r else ""))
    print(f"scan: examined {examined} open non-combo markets -> {len(cands)} qualifying sides; opened {len(opened)} paper positions"
          + (f"; skipped by caps: {skipped}" if skipped else ""))
    for rec, cd in opened:
        print(f"  OPEN {rec['position_id']} {cd.ticker} {cd.side.upper()} ask {cd.ask} p_model {cd.p_model} x{rec['contracts']} cost {rec['cost']} [{cd.category}] closes {_z(rec['close_time'])}  {rec.get('zeropointLuck', '?')}% zeropointLuck"
              + (f"  {fmt(rec.get('zeropoint_luck_before'), after_for(ledger, rec['seq']))}" if "zeropoint_luck_before" in rec else ""))
    if luck_seen:
        fails = {}
        for _cd, lk in luck_seen:
            for f in lk.failed:
                fails[f] = fails.get(f, 0) + 1
        full = sum(1 for _cd, lk in luck_seen if lk.full)
        print(f"zeropointLuck mode: {cfg.zeropoint_luck_mode.upper()} ({'blocks bets below 100%' if luck_blocks(cfg) else 'score only: never blocks; opening uses the pre-gate selection rule'}); "
              f"{full} of {len(luck_seen)} qualifying sides scored 100%; factors that failed (count of sides): {fails or 'none'}")
        for cd, lk in luck_seen[:5]:
            print(f"  {cd.ticker} p_model {cd.p_model}: {lk.short()}")
    rep = calibration_report(ledger)
    if rep["settled"]:
        o = rep["overall"]
        print(f"hit rate: {o['wins']}/{o['n']} = {o['hit_rate']:.2%} vs 98% target ({o['vs_target']:+.2%}); mean p_model {o['mean_p_model']:.2%}, calibration error {o['calibration_error']:+.2%}")
    else:
        print("hit rate: n/a (no settled paper positions yet) vs 98% target")
    print(f"paper P&L (realized): {b.realized_pnl:+}   bankroll: {b.bankroll}  (start {cfg.paper_bankroll}, peak {b.peak}, drawdown {b.drawdown:.2%}, stop {cfg.drawdown_stop:.0%})")
    print(f"open positions: {len(b.open_positions)}, open cost {b.open_cost} ({b.open_cost / b.bankroll:.1%} of bankroll)   ledger chain ok: {ledger.verify_chain()}")
    return 0


def cmd_split(args) -> int:
    cfg = cfg_from(args)
    ledger = Ledger(ROOT / cfg.ledger_path)
    profit = Decimal(str(args.profit)) if args.profit is not None else book_state(cfg, ledger).realized_pnl
    if getattr(args, "combined", False) and args.profit is None:
        from .venues_cli import combined_realized
        per = combined_realized(cfg)
        profit = sum(per.values(), Decimal("0"))
        print("combined realized paper P&L by venue (USD): " + ", ".join(f"{k} {v:+}" for k, v in per.items()) + f"  => total {profit}")
    try:
        px = fetch_prices()
    except PriceUnavailable as e:
        print(f"PRICE SOURCE FAILED (no fake values used): {e}")
        px = None
    sol, msol = (px["sol_usd"], px["msol_usd"]) if px else (None, None)
    print(f"net realized profit (after fees): {profit} USD" + (f"   [prices: {px['source']} @ {px['at']}; SOL ${sol:.2f}, mSOL ${msol:.2f}]" if px else ""))
    legs = compute_split(cfg, profit, sol, msol)
    for l in legs:
        extra = (f"  = {l.sol} SOL / {l.msol} mSOL" if l.sol is not None else "")
        print(f"  {l.name:<13} {l.pct:.0%}  {l.usd:>10} USD  {l.asset:<34} -> {l.destination or '-'}  [{l.status}]{extra}")
    print("payouts:", end=" ")
    try:
        run_payouts(cfg, legs)
    except Exception as e:  # noqa: BLE001
        print(f"{type(e).__name__}: {e}")
    print("funding:", creator_fee_funding(cfg, []))
    print("pBOT market cap:", pbot_market_cap(cfg, None, msol))
    return 0


def cmd_luck(args) -> int:
    """Re-score the already-open Kalshi positions with the zeropointLuck gate against LIVE data. Changes nothing."""
    cfg = cfg_from(args)
    ledger = Ledger(ROOT / cfg.ledger_path)
    print(f"zeropointLuck mode: {cfg.zeropoint_luck_mode.upper()} | re-score of open paper positions against LIVE data (nothing is closed or modified)")
    from .luck_adapters import sportsbook_rescore
    from .venues_cli import LEDGERS
    groups = [("kalshi", ledger, kalshi_rescore)]
    if args.venue in ("all", "sportsbook", "polymarket", "pumpfun"):
        groups = []
        if args.venue in ("all", "kalshi"):
            groups.append(("kalshi", ledger, kalshi_rescore))
        if args.venue in ("all", "sportsbook"):
            groups.append(("sportsbook", Ledger(ROOT / LEDGERS["sportsbook"]), sportsbook_rescore))
    for venue, led, fn in groups:
        ps = book_state(cfg, led).open_positions
        print(f"[{venue}] {len(ps)} open paper positions")
        for p, res, why in fn(cfg, led):
            if res is None:
                print(f"  {p['position_id']} {p['ticker']}: {why}")
                continue
            print(f"  {p['position_id']} {p['ticker']} {p['side'].upper()} p_model {p['p_model']}: {res.short()}")
            if args.detail:
                print(res.detail())
    for venue in ("polymarket", "pumpfun"):
        if args.venue in ("all", venue):
            n = len(book_state(cfg, Ledger(ROOT / LEDGERS[venue])).open_positions)
            print(f"[{venue}] {n} open paper positions" + ("" if n == 0 else " (no position re-score implemented for this venue; scores are printed at signal/scan time)"))
    return 0


def cmd_prices(args) -> int:
    print(fetch_prices())
    return 0


def cmd_backtest(args) -> int:
    backtest.main(args.rest)
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="pbot", description="pBOT optimizer - PAPER ONLY")
    sub = p.add_subparsers(dest="cmd", required=True)
    def common(sp):
        sp.add_argument("--min-p-model", dest="min_p_model"); sp.add_argument("--min-edge", dest="min_edge"); sp.add_argument("--min-n-eff", dest="min_n_eff"); sp.add_argument("--lb-z", dest="lb_z")
        sp.add_argument("--paper-bankroll", dest="paper_bankroll"); sp.add_argument("--bet-fraction", dest="bet_fraction")
        sp.add_argument("--max-days", dest="max_days_to_resolution"); sp.add_argument("--min-ask-size", dest="min_ask_size")
        sp.add_argument("--min-volume-24h", dest="min_volume_24h"); sp.add_argument("--min-open-interest", dest="min_open_interest")
    s = sub.add_parser("scan"); common(s); s.add_argument("--top", type=int, default=10)
    s.add_argument("--open", action="store_true", help="open PAPER positions for qualifying markets (ledger only)")
    s.set_defaults(fn=cmd_scan)
    for name, fn in (("settle", cmd_settle), ("status", cmd_status)):
        sp = sub.add_parser(name); common(sp); sp.set_defaults(fn=fn)
    sp = sub.add_parser("cycle", help="settle, then scan --open, then status (PAPER)"); common(sp); sp.set_defaults(fn=cmd_cycle)
    sp = sub.add_parser("split"); common(sp); sp.add_argument("--profit", help="override net profit USD (default: ledger realized pnl)")
    sp.add_argument("--combined", action="store_true", help="use the SUM of realized pnl over the Kalshi + Polymarket + sportsbook + pump.fun paper ledgers"); sp.set_defaults(fn=cmd_split)
    sub.add_parser("prices").set_defaults(fn=cmd_prices)
    sp = sub.add_parser("luck", help="zeropointLuck (17 factors incl. findWayToSuccess) re-score of open positions"); common(sp); sp.add_argument("--detail", action="store_true")
    sp.add_argument("--venue", default="all", choices=["all", "kalshi", "sportsbook", "polymarket", "pumpfun"]); sp.set_defaults(fn=cmd_luck)
    from .venues_cli import add_commands
    add_commands(sub, common, cfg_from)
    sp = sub.add_parser("backtest"); sp.add_argument("rest", nargs="+"); sp.set_defaults(fn=cmd_backtest)
    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
