"""Market scanner. A side qualifies when the bot's model says it wins >= min_p_model AND the bet has positive EV
after Kalshi's taker fee (p_model - ask - fee_per_contract > min_edge). ANY ask price is allowed when those hold."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Iterable

from .categories import category_of, fee_multiplier_of
from .config import Config, p_floor_ok
from .fees import taker_fee
from .kalshi import Market, parse_market
from .model import lookup, ttc_bucket


@dataclass(frozen=True)
class Candidate:
    ticker: str
    event_ticker: str
    title: str
    side: str
    ask: Decimal
    ask_size: Decimal
    close_time: datetime
    resolve_time: datetime
    days_to_resolution: float
    volume: Decimal
    volume_24h: Decimal
    open_interest: Decimal
    category: str
    p_model: Decimal
    model_level: str
    model_key: str
    model_n_eff: int
    fee_per_contract: Decimal
    edge: Decimal                 # p_model - ask - fee_per_contract
    fee_multiplier: Decimal = Decimal("1")
    status: str = ""
    result: str = ""
    quoted_at: datetime | None = None
    tick: Decimal | None = None


def evaluate_market(m: Market, cfg: Config, table: dict, series_map: dict, now: datetime | None = None) -> list[Candidate]:
    now = now or datetime.now(timezone.utc)
    if m.market_type != "binary" or m.status != "active" or m.close_time is None or m.resolve_time is None:
        return []
    secs = (m.resolve_time - now).total_seconds()
    if secs < cfg.min_hours_to_resolution * 3600 or m.close_time <= now:
        return []
    # max time to CLOSE (not expected expiration): skip anything closing more than max_days_to_resolution days out
    if (m.close_time - now).total_seconds() > cfg.max_days_to_resolution * 86400:
        return []
    if secs > cfg.max_days_to_resolution * 86400:
        return []
    if m.volume_24h < cfg.min_volume_24h or m.open_interest < cfg.min_open_interest:
        return []
    cat = category_of(series_map, m.event_ticker)
    mult = fee_multiplier_of(series_map, m.event_ticker)
    ttc = ttc_bucket((m.close_time - now).total_seconds() / 3600)
    out = []
    for q in m.quotes:
        if not (Decimal("0") < q.ask < Decimal("1")) or q.ask_size < cfg.min_ask_size:
            continue
        pm = lookup(table, cat, ttc, float(q.ask), cfg.min_n_eff, float(cfg.lb_z), cfg.allow_cross_horizon_fallback)
        if pm is None:
            continue
        p_model = Decimal(str(round(pm.p_model, 6)))
        fee_pc = taker_fee(100, q.ask, mult) / 100
        edge = p_model - q.ask - fee_pc
        if p_floor_ok(cfg, p_model) and edge > cfg.min_edge:
            out.append(Candidate(m.ticker, m.event_ticker, m.title, q.side, q.ask, q.ask_size, m.close_time, m.resolve_time,
                                 secs / 86400, m.volume, m.volume_24h, m.open_interest, cat, p_model, pm.level, pm.key,
                                 pm.n_eff, fee_pc, edge, mult, m.status, m.result, datetime.now(timezone.utc), m.tick_at(q.ask)))
    return out


def scan(raw_markets: Iterable[dict], cfg: Config, table: dict, series_map: dict, now: datetime | None = None) -> tuple[list[Candidate], int]:
    """Returns (candidates sorted by edge per day held, number of markets examined)."""
    now = now or datetime.now(timezone.utc)
    cands, n = [], 0
    for raw in raw_markets:
        n += 1
        try:
            m = parse_market(raw)
        except (KeyError, ArithmeticError, ValueError):
            continue
        cands += evaluate_market(m, cfg, table, series_map, now)
    cands.sort(key=lambda c: float(c.edge / c.ask) / max(c.days_to_resolution, 1 / 24), reverse=True)
    return cands, n
