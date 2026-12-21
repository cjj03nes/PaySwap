"""Paper-ledger calibration: realised hit rate vs the 98% target, and calibration error per bucket."""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal

from .ledger import Ledger
from .model import price_bucket, wilson_lower, wilson_upper

TARGET = 0.98


def settled_rows(ledger: Ledger) -> list[dict]:
    opens = {r["position_id"]: r for r in ledger.records() if r["event"] == "OPEN"}
    rows = []
    for r in ledger.records():
        if r["event"] == "SETTLE" and r["position_id"] in opens:
            o = opens[r["position_id"]]
            rows.append({"win": r["outcome"] == "WON", "p_model": float(o.get("p_model", "nan")), "price": float(o["price"]),
                         "pnl": float(r["pnl"]), "category": o.get("category", "?"), "level": o.get("model_level", "?")})
    return rows


def _agg(rows: list[dict]) -> dict:
    n = len(rows)
    k = sum(r["win"] for r in rows)
    mp = sum(r["p_model"] for r in rows) / n
    hr = k / n
    return {"n": n, "wins": k, "hit_rate": hr, "wilson95": (wilson_lower(k, n), wilson_upper(k, n)), "mean_p_model": mp,
            "calibration_error": hr - mp, "vs_target": hr - TARGET, "pnl": sum(r["pnl"] for r in rows)}


def calibration_report(ledger: Ledger, target: float = TARGET) -> dict:
    rows = settled_rows(ledger)
    out = {"target": target, "settled": len(rows), "overall": None, "by_price_bucket": {}, "by_category": {}}
    if not rows:
        return out
    out["overall"] = _agg(rows)
    by_pb, by_cat = defaultdict(list), defaultdict(list)
    for r in rows:
        by_pb[price_bucket(r["price"]) or "?"].append(r)
        by_cat[r["category"]].append(r)
    out["by_price_bucket"] = {k: _agg(v) for k, v in sorted(by_pb.items())}
    out["by_category"] = {k: _agg(v) for k, v in sorted(by_cat.items())}
    return out


def format_report(rep: dict) -> str:
    if not rep["settled"]:
        return f"calibration: no settled paper positions yet (target hit rate {rep['target']:.0%})"
    def line(name, a):
        return (f"  {name:<14} n={a['n']:<4} wins={a['wins']:<4} hit {a['hit_rate']:.2%} [{a['wilson95'][0]:.1%},{a['wilson95'][1]:.1%}] "
                f"mean p_model {a['mean_p_model']:.2%}  calib err {a['calibration_error']:+.2%}  vs {rep['target']:.0%} target {a['vs_target']:+.2%}  pnl {a['pnl']:+.2f}")
    s = [f"calibration (target hit rate {rep['target']:.0%}):", line("overall", rep["overall"])]
    s += [line("px " + k, v) for k, v in rep["by_price_bucket"].items()]
    s += [line(k[:14], v) for k, v in rep["by_category"].items()]
    return "\n".join(s)
