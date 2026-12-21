"""p_model: calibrated win probability from Kalshi's PUBLIC settled-market history.

For a candidate side with ask price p, category c and time-to-close t we look up the empirical win rate of
history cells conditioned on (category, time-to-close bucket, price bucket) and use the WILSON LOWER BOUND as p_model.
Conservatism built in:
  * markets of the same event are correlated, so each EVENT counts once in a cell (n_eff = events, k_eff = sum of
    per-event win fractions); the Wilson bound is computed on (k_eff, n_eff)
  * finest level with n_eff >= min_n_eff wins (category+ttc+price -> ttc+price -> price); no max-over-levels cherry-picking
  * no cell with enough data -> p_model is None -> no bet
"""
from __future__ import annotations

import json
import math
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

PRICE_EDGES = [0.50, 0.60, 0.70, 0.80, 0.90, 0.95, 0.97, 0.98, 0.99, 1.0001]
TTC_BUCKETS = [("<2d", 0, 48), ("2-5d", 48, 120), ("5-30d", 120, 24 * 31)]   # hours to close
Z95 = 1.96


def price_bucket(p: float) -> str | None:
    for lo, hi in zip(PRICE_EDGES, PRICE_EDGES[1:]):
        if lo <= p < hi:
            return f"{lo:.2f}-{min(hi, 1.0):.2f}"
    return None


def ttc_bucket(hours_to_close: float) -> str | None:
    for name, lo, hi in TTC_BUCKETS:
        if lo <= hours_to_close < hi:
            return name
    return None


def wilson_lower(k: float, n: float, z: float = Z95) -> float:
    if n <= 0:
        return 0.0
    ph = k / n
    d = 1 + z * z / n
    c = ph + z * z / (2 * n)
    a = z * math.sqrt(max(ph * (1 - ph) / n + z * z / (4 * n * n), 0.0))
    return (c - a) / d


def wilson_upper(k: float, n: float, z: float = Z95) -> float:
    if n <= 0:
        return 0.0
    ph = k / n
    d = 1 + z * z / n
    c = ph + z * z / (2 * n)
    a = z * math.sqrt(max(ph * (1 - ph) / n + z * z / (4 * n * n), 0.0))
    return (c + a) / d


def cell_stats(rows: list[dict], z: float = Z95) -> dict:
    """rows: {event, win(bool), p(float)}. Cluster-adjusted: one unit per event."""
    by_event = defaultdict(list)
    for r in rows:
        by_event[r["event"]].append(r["win"])
    n_eff = len(by_event)
    k_eff = sum(sum(v) / len(v) for v in by_event.values())
    n = len(rows)
    k = sum(1 for r in rows if r["win"])
    return {"n": n, "wins": k, "win_rate": k / n if n else 0.0, "n_eff": n_eff, "k_eff": k_eff,
            "mean_price": sum(r["p"] for r in rows) / n if n else 0.0, "lb": wilson_lower(k_eff, n_eff, z)}


def build_table(rows: list[dict], z: float = Z95) -> dict:
    """rows: {p, win, event, cat, ttc}. Returns {'L3': {...}, 'L2': {...}, 'L1': {...}} keyed by strings."""
    groups = {"L3": defaultdict(list), "L2": defaultdict(list), "L1": defaultdict(list)}
    for r in rows:
        pb = price_bucket(r["p"])
        if pb is None or r.get("ttc") is None:
            continue
        groups["L3"][f"{r['cat']}|{r['ttc']}|{pb}"].append(r)
        groups["L2"][f"{r['ttc']}|{pb}"].append(r)
        groups["L1"][pb].append(r)
    return {lvl: {k: cell_stats(v, z) for k, v in g.items()} for lvl, g in groups.items()}


@dataclass(frozen=True)
class PModel:
    p_model: float
    level: str
    key: str
    n: int
    n_eff: int
    win_rate: float


def lookup(table: dict, cat: str, ttc: str | None, price: float, min_n_eff: int = 100, z: float = Z95,
           allow_cross_horizon: bool = False) -> PModel | None:
    pb = price_bucket(price)
    if pb is None or ttc is None:
        return None
    levels = [("L3", f"{cat}|{ttc}|{pb}"), ("L2", f"{ttc}|{pb}")]
    if allow_cross_horizon:      # L1 pools every time-to-close bucket; off by default so short-horizon cells stand on their own history
        levels.append(("L1", pb))
    for lvl, key in levels:
        c = table.get(lvl, {}).get(key)
        if c and c["n_eff"] >= min_n_eff:
            return PModel(wilson_lower(c["k_eff"], c["n_eff"], z), lvl, key, c["n"], c["n_eff"], c["win_rate"])
    return None


def save_table(table: dict, path: Path, meta: dict) -> None:
    path.write_text(json.dumps({"meta": meta, "table": table}, indent=0))


def load_table(path: Path) -> tuple[dict, dict]:
    d = json.loads(path.read_text())
    return d["table"], d["meta"]


def fee_per_contract(p: float, multiplier: float = 1.0) -> float:
    return multiplier * 0.07 * p * (1 - p)


def passes_rule(p_model: float, ask: float, min_p_model: float, min_edge: float, fee_mult: float = 1.0) -> bool:
    """Bet only when p_model >= min_p_model AND p_model - ask - fee_per_contract > min_edge."""
    return p_model >= min_p_model and (p_model - ask - fee_per_contract(ask, fee_mult)) > min_edge
