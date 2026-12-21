"""Event category + fee multiplier from Kalshi's PUBLIC series list (one call: GET /series).
Real API: markets carry no category; series objects do ('category', 'fee_multiplier'). series ticker = event_ticker prefix before '-'."""
from __future__ import annotations

import json
import time
from decimal import Decimal
from pathlib import Path

from .kalshi import KalshiPublic

DATA = Path(__file__).resolve().parents[2] / "data"
CACHE = DATA / "series.json"
MAX_AGE_S = 24 * 3600


def series_of(event_ticker: str) -> str:
    return event_ticker.split("-")[0]


def load_series(k: KalshiPublic | None = None, refresh: bool = False) -> dict:
    """Return {series_ticker: {'category': str, 'fee_multiplier': str}}."""
    if CACHE.exists() and not refresh and time.time() - CACHE.stat().st_mtime < MAX_AGE_S:
        return json.loads(CACHE.read_text())
    k = k or KalshiPublic()
    raw = k._get("/series")["series"]
    out = {s["ticker"]: {"category": s.get("category") or "Unknown", "fee_multiplier": str(s.get("fee_multiplier", 1))} for s in raw}
    DATA.mkdir(exist_ok=True)
    CACHE.write_text(json.dumps(out))
    return out


def category_of(series_map: dict, event_ticker: str) -> str:
    return series_map.get(series_of(event_ticker), {}).get("category", "Unknown")


def fee_multiplier_of(series_map: dict, event_ticker: str) -> Decimal:
    return Decimal(series_map.get(series_of(event_ticker), {}).get("fee_multiplier", "1"))
