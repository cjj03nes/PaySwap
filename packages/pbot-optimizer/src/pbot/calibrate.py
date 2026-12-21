"""Calibration analysis: which conditions give >= 98% REALISED win rate with positive net EV after Kalshi taker fees?

Reads data/universe.jsonl + data/prices_{24,72,168}h.jsonl (built by pbot.backtest), joins the public series list
for category, then:
  A. price-bucket calibration (favourite side's ask at H hours before close vs realised win rate)
  B. conditions (category x time-to-close x price bucket) with realised win rate >= 98% and EV > 0, with sample sizes
  C. OUT-OF-SAMPLE test of the live rule: train the p_model table on the earlier 70% of markets (by close time), apply
     'p_model >= min_p_model AND p_model - ask - fee > min_edge' to the later 30%
  D. write data/calibration.json (table trained on ALL rows) for the scanner
"""
from __future__ import annotations

import json
import math
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from .backtest import DATA, fee_float, fmt_table, pnl_per_1000, summarize
from .categories import category_of, load_series
from .model import (build_table, lookup, passes_rule, price_bucket, save_table, ttc_bucket, wilson_lower, wilson_upper)

HORIZON_TTC = {24: "<2d", 72: "2-5d", 168: "5-30d"}
MIN_P_MODEL, MIN_EDGE, MIN_N_EFF = 0.98, 0.005, 100


def load_rows(horizons=(24, 72, 168)) -> list[dict]:
    uni = {}
    for l in (DATA / "universe.jsonl").read_text().splitlines():
        d = json.loads(l)
        uni[d["t"]] = d
    series = load_series()
    rows = []
    for h in horizons:
        p = DATA / f"prices_{h}h.jsonl"
        if not p.exists():
            continue
        for l in p.read_text().splitlines():
            d = json.loads(l)
            ya, na = d["ya"], 1.0 - d["yb"]
            if ya >= na:
                price, win = ya, d["r"] == "yes"
            else:
                price, win = na, d["r"] == "no"
            u = uni[d["t"]]
            rows.append({"t": d["t"], "event": d["e"], "p": price, "win": win, "h": h, "ttc": HORIZON_TTC[h],
                         "cat": category_of(series, d["e"]), "c": u["c"]})
    return rows


def ev_stats(rows: list[dict]) -> dict:
    """Net EV per $1,000 after taker fee, with event-clustered 95% CI."""
    n = len(rows)
    if n == 0:
        return {"n": 0}
    x = [pnl_per_1000(r["p"], r["win"]) for r in rows]
    ev = sum(x) / n
    by = defaultdict(float)
    for r, xi in zip(rows, x):
        by[r["event"]] += xi - ev
    g = len(by)
    var = sum(s * s for s in by.values()) / (n * n) * (g / (g - 1) if g > 1 else 1)
    se = math.sqrt(var)
    k = sum(r["win"] for r in rows)
    return {"n": n, "events": g, "wins": k, "win_rate": k / n, "wilson95": (wilson_lower(k, n), wilson_upper(k, n)),
            "mean_price": sum(r["p"] for r in rows) / n, "ev": ev, "ev_ci": (ev - 1.96 * se, ev + 1.96 * se)}


def section_B(rows, min_n_eff=MIN_N_EFF, target=0.98) -> list[str]:
    cells = defaultdict(list)
    for r in rows:
        pb = price_bucket(r["p"])
        if pb:
            cells[(r["cat"], r["ttc"], pb)].append(r)
    out = []
    for key, rs in cells.items():
        s = ev_stats(rs)
        if s["events"] < min_n_eff or s["win_rate"] < target or s["ev"] <= 0:
            continue
        lb_cluster = wilson_lower(sum(sum(v) / len(v) for v in _by_event(rs).values()), s["events"])
        out.append((s["ev"], key, s, lb_cluster))
    out.sort(reverse=True, key=lambda t: t[0])
    lines = [f"{'category':<24}{'ttc':<7}{'price':<10}{'n':>6}{'events':>7}{'win%':>8}{'lb(cl.)':>8}{'mean px':>8}{'EV/$1000':>10}{'EV 95% CI (event-clustered)':>30}"]
    for ev, (cat, ttc, pb), s, lb in out:
        lines.append(f"{cat[:23]:<24}{ttc:<7}{pb:<10}{s['n']:>6}{s['events']:>7}{s['win_rate']*100:>7.2f}%{lb*100:>7.2f}%{s['mean_price']:>8.4f}{ev:>+10.2f}   [{s['ev_ci'][0]:+8.2f},{s['ev_ci'][1]:+8.2f}]")
    if len(lines) == 1:
        lines.append("  (none: no cell with >= %d events, realised win rate >= %.0f%% and positive net EV)" % (min_n_eff, target * 100))
    return lines


def _by_event(rs):
    d = defaultdict(list)
    for r in rs:
        d[r["event"]].append(r["win"])
    return d


def apply_rule(table, rows, min_p, min_edge, min_n_eff, z=1.96):
    sel = []
    for r in rows:
        pm = lookup(table, r["cat"], r["ttc"], r["p"], min_n_eff, z)
        if pm and passes_rule(pm.p_model, r["p"], min_p, min_edge):
            sel.append({**r, "p_model": pm.p_model})
    return sel


def fmt_sel(name, sel, n_universe) -> str:
    if not sel:
        return f"  {name:<34} selected 0 of {n_universe}"
    s = ev_stats(sel)
    mpm = sum(r.get("p_model", r["p"]) for r in sel) / len(sel)
    return (f"  {name:<34} selected {s['n']:>5} of {n_universe} ({s['events']} events)  hit {s['win_rate']*100:6.2f}% [{s['wilson95'][0]*100:5.1f},{s['wilson95'][1]*100:5.1f}]"
            f"  mean p_model {mpm*100:6.2f}%  calib err {100*(s['win_rate']-mpm):+5.2f}pt  mean ask {s['mean_price']:.4f}"
            f"  EV/$1000 {s['ev']:+7.2f} [{s['ev_ci'][0]:+7.2f},{s['ev_ci'][1]:+7.2f}]")


def main(argv):
    rows = load_rows()
    L = []
    P = L.append
    P(f"rows (market x horizon observations): {len(rows)}; distinct markets {len({r['t'] for r in rows})}; distinct events {len({r['event'] for r in rows})}")
    c0, c1 = min(r["c"] for r in rows), max(r["c"] for r in rows)
    fmt = lambda t: datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d")
    P(f"close dates {fmt(c0)} .. {fmt(c1)}")
    for h in (24, 72, 168):
        rs = [r for r in rows if r["h"] == h]
        if rs:
            P(f"\n=== A. price-bucket calibration, price taken {h}h before close (n={len(rs)}) ===")
            P(fmt_table(summarize(rs)))
    P("\n=== B. conditions with realised win rate >= 98% AND positive net EV after taker fee (all data, in-sample) ===")
    L.extend(section_B(rows))
    cut = sorted(r["c"] for r in rows)[int(len(rows) * 0.7)]
    train = [r for r in rows if r["c"] < cut]
    test = [r for r in rows if r["c"] >= cut]
    P(f"\n=== C. OUT-OF-SAMPLE: train on closes before {fmt(cut)} (n={len(train)}), test on {fmt(cut)}..{fmt(c1)} (n={len(test)}) ===")
    tr_table = build_table(train)
    for mp, me in ((0.98, MIN_EDGE), (0.98, 0.0), (0.97, 0.0), (0.95, 0.0), (0.90, 0.0)):
        P(fmt_sel(f"OOS rule p_model>={mp}, edge>{me}", apply_rule(tr_table, test, mp, me, MIN_EDGE and MIN_N_EFF), len(test)))
    P("  sensitivity to the confidence level of the lower bound (p_model>=0.98, edge>0.005):")
    for z in (1.96, 1.28, 1.0, 0.67, 0.0):
        P(fmt_sel(f"    z={z} (OOS)", apply_rule(tr_table, test, 0.98, MIN_EDGE, MIN_N_EFF, z), len(test)))
    P(fmt_sel("in-sample p_model>=0.98, edge>0 (train)", apply_rule(tr_table, train, 0.98, 0.0, MIN_N_EFF), len(train)))
    # C2: pick conditions on TRAIN (win rate >= 98%, EV > 0, >= 100 events), then check them on the later TEST window
    tcells = defaultdict(list)
    for r in train:
        pb = price_bucket(r["p"])
        if pb:
            tcells[(r["cat"], r["ttc"], pb)].append(r)
    picked = [k for k, rs in tcells.items() if (lambda s_: s_["events"] >= MIN_N_EFF and s_["win_rate"] >= 0.98 and s_["ev"] > 0)(ev_stats(rs))]
    held = [r for r in test if (r["cat"], r["ttc"], price_bucket(r["p"])) in set(picked)]
    P(f"  C2: {len(picked)} conditions passed (win>=98%, EV>0, >=100 events) on TRAIN; on the TEST window they cover {len(held)} markets:")
    P(fmt_sel("  C2 held-out result (all picked)", held, len(test)))
    for k in picked:
        sub = [r for r in held if (r["cat"], r["ttc"], price_bucket(r["p"])) == k]
        if sub:
            P(fmt_sel("    " + "/".join(k), sub, len(sub)).replace(" of %d" % len(sub), ""))
    sel = apply_rule(tr_table, test, 0.98, MIN_EDGE, MIN_N_EFF)
    byb = defaultdict(list)
    for r in sel:
        byb[price_bucket(r["p"])].append(r)
    P("  OOS selected by price bucket (p_model>=0.98):")
    for k in sorted(byb):
        P(fmt_sel("    px " + k, byb[k], len(byb[k])).replace(" of %d" % len(byb[k]), ""))
    bycat = defaultdict(list)
    for r in sel:
        bycat[r["cat"]].append(r)
    P("  OOS selected by category (p_model>=0.98):")
    for k in sorted(bycat, key=lambda k: -len(bycat[k])):
        P(fmt_sel("    " + k[:28], bycat[k], len(bycat[k])).replace(" of %d" % len(bycat[k]), ""))
    table = build_table(rows)
    save_table(table, DATA / "calibration.json", {"rows": len(rows), "first_settle": fmt(c0), "last_settle": fmt(c1),
                                                   "built": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                                   "levels": {k: len(v) for k, v in table.items()}})
    P(f"\ncalibration table saved: data/calibration.json {({k: len(v) for k, v in table.items()})}")
    txt = "\n".join(L)
    (DATA / "calibration_report.txt").write_text(txt)
    print(txt)


if __name__ == "__main__":
    main(sys.argv[1:])
