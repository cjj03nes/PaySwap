"""CLI commands for the extra PAPER venues. Imported by cli.main(); the Kalshi commands are untouched."""
from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from .config import Config
from .errors import CapExceeded
from .executor import book_state
from .ledger import Ledger
from .paperbook import open_generic, settle_generic

ROOT = Path(__file__).resolve().parents[2]
LEDGERS = {"kalshi": "ledger/paper-ledger.jsonl", "polymarket": "ledger/polymarket-paper.jsonl",
           "sportsbook": "ledger/sportsbook-paper.jsonl", "pumpfun": "ledger/pumpfun-paper.jsonl"}
_cfg = None


def _ledger(name: str) -> Ledger:
    return Ledger(ROOT / LEDGERS[name])


def _print_status(cfg: Config, name: str) -> None:
    ledger = _ledger(name)
    b = book_state(cfg, ledger)
    print(f"[{name}] MODE=PAPER  ledger chain ok: {ledger.verify_chain()}  records: {len(ledger.records())}  ({LEDGERS[name]})")
    print(f"  bankroll {b.bankroll} (start {cfg.paper_bankroll})  realized pnl {b.realized_pnl}  drawdown {b.drawdown:.2%} (stop {cfg.drawdown_stop:.0%})")
    print(f"  open positions {len(b.open_positions)}  open cost {b.open_cost} ({b.open_cost / b.bankroll:.1%} of bankroll, cap {cfg.max_open_exposure:.0%})")
    for cat, v in sorted(b.open_by_category.items()):
        print(f"    {cat:<24} {v}  ({v / b.bankroll:.1%}, category cap {cfg.max_category_exposure:.0%})")
    for p in b.open_positions[:30]:
        print(f"    {p['position_id']} {p['ticker'][:48]} {p['side'].upper()} x{p.get('contracts', '-')} @ {p['price']} p_model {p.get('p_model')} cost {p['cost']} closes {str(p.get('close_time', '-'))[:16]}")
    settled = [r for r in ledger.records() if r["event"] == "SETTLE"]
    if settled:
        w = sum(r["outcome"] == "WON" for r in settled)
        print(f"  settled {len(settled)}: won {w}, lost {len(settled) - w}, hit rate {w / len(settled):.2%} vs 98% target")


def _fmt_sel(name, s) -> str:
    if not s or not s.get("n"):
        return f"  {name}: selected 0"
    return f"  {name}: selected {s['n']}  hit {s['hit_rate']:.2%} [Wilson95 {s['wilson95'][0]:.1%}, {s['wilson95'][1]:.1%}]  EV per 1000 USD {s['ev_per_1000']:+.2f}"


def _open_all(cfg: Config, name: str, cands, gate=None) -> None:
    from .luck_exec import GenericChecks, after_for, fmt, record_after, safe
    ledger = _ledger(name)
    checks = GenericChecks(cfg, ledger, name)
    opened = skipped = 0
    for c in cands:
        lk = gate(c) if gate else None      # always scored + logged; blocks only if zeropoint_luck_mode == "gate"
        before = safe(lambda: checks.check(c.ticker, c.side, "before:open", close_time=c.close_time), "before:open", name + " live data")
        try:
            r = open_generic(cfg, ledger, c, luck=lk, extra={"zeropoint_luck_before": before})
            opened += 1
            record_after(ledger, r, safe(lambda: checks.check(c.ticker, c.side, "after:open", position=r), "after:open", name + " live data"))
            print(f"  PAPER OPEN {r['position_id']} {c.ticker[:50]} {c.side.upper()} x{r['contracts']} @ {c.ask} fee {r['fee']} cost {r['cost']} p_model {c.p_model} [{c.category}] {lk.short() if lk else ''} | {fmt(before, after_for(ledger, r['seq']))}")
        except CapExceeded as e:
            skipped += 1
            if skipped <= 5:
                print(f"  skip {c.ticker[:50]}: {e}")
    b = book_state(cfg, ledger)
    print(f"opened {opened} paper positions, skipped {skipped} (caps). open cost {b.open_cost} of bankroll {b.bankroll}")


def _cands_print(cfg, cands, stats, table_meta, top, gate=None):
    from .config import rule_text
    print(f"rule: {rule_text(cfg)}; min ask size {cfg.min_ask_size}")
    print(f"calibration: {table_meta}")
    print(f"scan stats: { {k: v for k, v in stats.items() if k != 'sources'} }")
    print(f"qualifying sides (old rules): {len(cands)}")
    full = 0
    fails: dict = {}
    scored = [(c, gate(c) if gate else None) for c in cands]
    for c, lk in scored:
        if lk is not None:
            full += lk.full
            for f in lk.failed:
                fails[f] = fails.get(f, 0) + 1
    for c, lk in scored[:top]:
        print(f"  {c.ticker[:52]:<52} {c.side.upper():<5} ask {c.ask} p_model {c.p_model} edge {c.edge:+.4f} [{c.category}, {c.model_level} n_eff {c.model_n_eff}] size {c.ask_size} closes {c.close_time:%Y-%m-%d %H:%MZ}"
              + (f" | {lk.short()}" if lk else ""))
        if lk is not None and not lk.full and top <= 5:
            print(lk.detail())
    if gate:
        from .config import luck_blocks
        print(f"zeropointLuck mode: {cfg.zeropoint_luck_mode.upper()} ({'blocks bets below 100%' if luck_blocks(cfg) else 'score only: never blocks; opening uses the pre-gate selection rule'}); "
              f"{full} of {len(cands)} qualifying sides score 100%; factors failing (count of sides): {fails or 'none'}")


def _settle_print(cfg: Config, name: str, resolve) -> None:
    from .luck_exec import GenericChecks, after_for, fmt
    ledger = _ledger(name)
    n0 = len(ledger.records())
    print(settle_generic(cfg, ledger, resolve, checks=GenericChecks(cfg, ledger, name)))
    for r in ledger.records()[n0:]:
        if r["event"] == "SETTLE":
            print(f"  SETTLE {r['position_id']} {r['ticker']} {r['outcome']} | {fmt(r.get('zeropoint_luck_before'), after_for(ledger, r['seq']))}")


# ------------------------------------------------------------------ Polymarket
def cmd_pm_collect(cfg, args) -> int:
    from . import polymarket
    print(json.dumps(polymarket.collect(args.days, args.min_volume, args.max_markets), indent=1))
    return 0


def cmd_pm_calibrate(cfg, args) -> int:
    from . import polymarket
    from .model import wilson_lower
    table, meta = polymarket.calibrate(cfg)
    print("calibration saved:", meta)
    rows = polymarket.load_rows()
    print("IN-SAMPLE selection (optimistic):", polymarket.summarize_sel(polymarket.selected(table, rows, cfg)))
    o = polymarket.oos_test(cfg)
    print(f"OUT-OF-SAMPLE (train earliest 70% of markets, test latest 30%): train rows {o['train_rows']}, test rows {o['test_rows']}")
    print(_fmt_sel("rule on test", o["selected"]))
    good = [(k, c) for lvl in ("L3", "L2") for k, c in table[lvl].items() if c["n_eff"] >= cfg.min_n_eff and wilson_lower(c["k_eff"], c["n_eff"], float(cfg.lb_z)) >= float(cfg.luck_ref_p_model)]
    print(f"calibration cells with n_eff >= {cfg.min_n_eff} and Wilson lower bound (z={cfg.lb_z}) >= {cfg.luck_ref_p_model} (0.98 reference, informational): {len(good)}")
    for k, c in sorted(good, key=lambda kc: -kc[1]["n_eff"])[:12]:
        print(f"   {k:<48} n_eff {c['n_eff']:>5} win {c['win_rate']:.4f} lb {wilson_lower(c['k_eff'], c['n_eff'], float(cfg.lb_z)):.4f} mean price {c['mean_price']:.4f}")
    return 0


def cmd_pm_scan(cfg, args) -> int:
    from . import polymarket
    table, meta = polymarket.load_table()
    cands, stats = polymarket.scan(cfg, table)
    from .luck_adapters import polymarket_gate
    gate = polymarket_gate(cfg, _ledger("polymarket"), stats)
    print("POLYMARKET (read-only research; not open to US traders; PAPER only)")
    _cands_print(cfg, cands, stats, meta, args.top, gate)
    if args.open:
        _open_all(cfg, "polymarket", cands, gate)
    return 0


def cmd_pm_settle(cfg, args) -> int:
    from . import polymarket
    _settle_print(cfg, "polymarket", polymarket.resolve_factory())
    return 0


# ------------------------------------------------------------------ sportsbook
def cmd_sb_collect(cfg, args) -> int:
    from . import sportsbook
    print(json.dumps(sportsbook.collect(args.days), indent=1))
    return 0


def cmd_sb_calibrate(cfg, args) -> int:
    from . import sportsbook
    from .model import wilson_lower
    table, meta = sportsbook.calibrate(cfg)
    print("calibration saved:", meta)
    rows = sportsbook.load_rows("close")
    print("Realised FAVOURITE win rate by closing no-vig probability bucket (all leagues pooled; EV = betting the favourite at the DraftKings price):")
    print(f"  {'bucket':<11}{'n':>6}{'wins':>6}{'hit':>9}{'lb z.67':>9}{'lb z1.96':>10}{'mean no-vig':>13}{'mean price':>12}{'EV/1000':>11}")
    for d in sportsbook.descriptive(rows):
        print(f"  {d['bucket']:<11}{d['n']:>6}{d['wins']:>6}{d['hit']:>9.2%}{d['lb067']:>9.2%}{d['lb196']:>10.2%}{d['mean_no_vig']:>13.4f}{d['mean_price']:>12.4f}{d['ev_per_1000']:>+11.2f}")
    print("IN-SAMPLE rule selection:", sportsbook.summarize_sel(sportsbook.selected(table, rows, cfg)))
    print("OUT-OF-SAMPLE:", sportsbook.oos_test(cfg))
    good = [(k, c) for lvl in ("L3", "L2") for k, c in table[lvl].items() if c["n_eff"] >= cfg.min_n_eff and wilson_lower(c["k_eff"], c["n_eff"], float(cfg.lb_z)) >= float(cfg.luck_ref_p_model)]
    print(f"cells with n_eff >= {cfg.min_n_eff} and p_model >= {cfg.luck_ref_p_model} (0.98 reference, informational): {len(good)}")
    return 0


def cmd_sb_scan(cfg, args) -> int:
    from . import sportsbook
    table, meta = sportsbook.load_table()
    cands, stats = sportsbook.scan(cfg, table)
    from .luck_adapters import sportsbook_gate
    gate = sportsbook_gate(cfg, _ledger("sportsbook"), stats)
    print("SPORTSBOOK ODDS (DraftKings lines via ESPN public API; PAPER only; nothing is bet)")
    _cands_print(cfg, cands, stats, meta, args.top, gate)
    if args.open:
        _open_all(cfg, "sportsbook", cands, gate)
    return 0


def cmd_sb_settle(cfg, args) -> int:
    from . import sportsbook
    _settle_print(cfg, "sportsbook", sportsbook.resolve_factory())
    return 0


# ------------------------------------------------------------------ gambling-site math (ClawdCasino / Agent Casino)
def cmd_casino_sim(cfg, args) -> int:
    from . import casino
    from .luck_adapters import casino_scores
    print(casino.report(args.spins))
    print("zeropointLuck for each game (computed from what is actually available; no live API is reachable, so most factors fail):")
    for name, lk in casino_scores(cfg):
        print(f"  {name:<46} {lk.short()}")
    return 0


# ------------------------------------------------------------------ pump.fun
def cmd_pf_collect(cfg, args) -> int:
    from . import pumpfun
    print(json.dumps(pumpfun.collect(args.max_pools), indent=1))
    return 0


def cmd_pf_backtest(cfg, args) -> int:
    from dataclasses import replace
    from . import pumpfun
    from .pumpfun import Strategy
    base = Strategy()
    res = pumpfun.backtest(base)
    print(f"strategy: {base}")
    print(f"pools loaded {res['pools_loaded']}, usable (full history from creation, >=40 candles) {res['pools_usable']}, skipped (history cut off before creation) {res['pools_skipped_history_truncated']}")
    for k in ("signal", "control_random_entry"):
        s = res[k]
        if not s["n"]:
            print(f"  {k}: no trades")
            continue
        print(f"  {k}: trades {s['n']}  hit {s['hit_rate']:.1%} ({s['wins']}/{s['n']})  Wilson lb z=0.67 {s['wilson_lb_z067']:.1%}  z=1.96 {s['wilson_lb_z196']:.1%}  "
              f"P&L {s['pnl_usd']:+.2f} USD  per 1k staked {s['pnl_per_1000_staked']:+.1f} USD  (tp {s['tp']}, stop {s['stop']}, time {s['time']})")
    print("EXPLORATORY in-sample variants (NOT selectable: tuned on the same data, shown only to test whether any setting gets near 98%):")
    best = (0.0, None)
    for mr in (0.1, 0.2, 0.4):
        for tp in (0.1, 0.25, 0.5):
            for sl in (0.1, 0.15, 0.3):
                v = pumpfun.backtest(replace(base, min_ret=mr, take_profit=tp, stop_loss=sl))["signal"]
                if v["n"] >= 20:
                    print(f"   min_ret {mr:.2f} tp {tp:.2f} sl {sl:.2f}: n {v['n']:>3} hit {v['hit_rate']:.1%} lb67 {v['wilson_lb_z067']:.1%} per 1k {v['pnl_per_1000_staked']:+.0f}")
                    if v["wilson_lb_z067"] > best[0]:
                        best = (v["wilson_lb_z067"], (mr, tp, sl))
    print(f"best Wilson lower bound over the variants: {best[0]:.1%} {best[1]}  (target 98%)")
    return 0


def cmd_pf_live(cfg, args) -> int:
    from . import pumpfun
    print(f"=== pump.fun LIVE PAPER session, {args.minutes:g} min, start {datetime.now().strftime('%H:%M:%S')} MST ===", flush=True)
    from .luck_adapters import pumpfun_gate
    errors: list = []
    gate = None if args.ungated_research else pumpfun_gate(cfg, _ledger("pumpfun"), errors)
    print("zeropointLuck gate: " + ("OFF (explicit --ungated-research flag: research-only paper trades, NOT gated)" if gate is None else "ON"), flush=True)
    s = pumpfun.live_session(args.minutes, log=lambda *a: print(*a, flush=True), gate=gate, errors=errors)
    print(f"session summary: {s}")
    _print_status(cfg, "pumpfun")
    return 0


def cmd_vstatus(cfg, args) -> int:
    for n in ((args.venue,) if args.venue != "all" else ("polymarket", "sportsbook", "pumpfun")):
        _print_status(cfg, n)
    return 0


def combined_realized(cfg: Config) -> dict:
    out = {}
    for n, rel in LEDGERS.items():
        p = ROOT / rel
        out[n] = book_state(cfg, Ledger(p)).realized_pnl if p.exists() else Decimal("0")
    return out


def add_commands(sub, common, cfg_from) -> None:
    global _cfg
    _cfg = cfg_from

    def mk(name, fn, help_, extra=None):
        sp = sub.add_parser(name, help=help_)
        common(sp)
        if extra:
            extra(sp)
        sp.set_defaults(fn=lambda args, fn=fn: fn(_cfg(args), args))

    def topopen(sp):
        sp.add_argument("--top", type=int, default=10)
        sp.add_argument("--open", action="store_true", help="open PAPER positions (separate ledger)")

    mk("pm-collect", cmd_pm_collect, "Polymarket: download settled-market price history", lambda sp: (
        sp.add_argument("--days", type=float, default=45), sp.add_argument("--min-volume", type=float, default=2000), sp.add_argument("--max-markets", type=int, default=15000)))
    mk("pm-calibrate", cmd_pm_calibrate, "Polymarket: build p_model table + out-of-sample test")
    mk("pm-scan", cmd_pm_scan, "Polymarket: scan open markets (read-only, PAPER)", topopen)
    mk("pm-settle", cmd_pm_settle, "Polymarket: settle paper positions")
    mk("sb-collect", cmd_sb_collect, "Sportsbook odds: download settled games + DraftKings lines (ESPN public API)", lambda sp: sp.add_argument("--days", type=int, default=75))
    mk("sb-calibrate", cmd_sb_calibrate, "Sportsbook odds: calibration table + out-of-sample test")
    mk("sb-scan", cmd_sb_scan, "Sportsbook odds: scan upcoming games (PAPER)", topopen)
    mk("sb-settle", cmd_sb_settle, "Sportsbook odds: settle paper positions")
    mk("casino-sim", cmd_casino_sim, "ClawdCasino roulette: exact math + labelled simulation", lambda sp: sp.add_argument("--spins", type=int, default=1_000_000))
    mk("pf-collect", cmd_pf_collect, "pump.fun: download pool OHLCV history (GeckoTerminal)", lambda sp: sp.add_argument("--max-pools", type=int, default=120))
    mk("pf-backtest", cmd_pf_backtest, "pump.fun: backtest the early-momentum scalp")
    mk("pf-live", cmd_pf_live, "pump.fun: live paper session (real-time polling)", lambda sp: (sp.add_argument("--minutes", type=float, default=25), sp.add_argument("--ungated-research", action="store_true", help="skip the zeropointLuck gate (research only; used for the pre-gate session)")))
    mk("vstatus", cmd_vstatus, "status of the extra paper ledgers", lambda sp: sp.add_argument("--venue", default="all", choices=["all", "polymarket", "sportsbook", "pumpfun"]))
