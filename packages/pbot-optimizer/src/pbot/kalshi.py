"""Kalshi PUBLIC market-data client. GET only, no API keys, no auth headers, no order endpoints.

Real-API notes (verified Dec 14, 2026 against api.elections.kalshi.com):
  * prices/sizes are strings: *_dollars (e.g. "0.9800") and *_fp (fixed-point contracts, e.g. "25.00")
  * market "status" is "active" for open markets even though the list filter is status=open
  * there is no NO-side ask size field; the NO ask size equals yes_bid_size_fp (binary complement)
  * open-market listings cannot be filtered by close time (timestamp filters only apply to closed/settled),
    so we page all open markets with mve_filter=exclude (drops multivariate combos) and filter client-side
  * market objects carry no category: category comes from GET /events/{event_ticker}
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Iterator

import httpx

DEFAULT_BASE = "https://api.elections.kalshi.com/trade-api/v2"


def parse_ts(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)


def dec(v) -> Decimal | None:
    if v is None or v == "":
        return None
    return Decimal(str(v))


@dataclass(frozen=True)
class Quote:
    side: str          # "yes" | "no"
    ask: Decimal
    ask_size: Decimal  # contracts available at the ask


@dataclass(frozen=True)
class Market:
    ticker: str
    event_ticker: str
    title: str
    status: str
    result: str
    close_time: datetime | None
    resolve_time: datetime | None   # expected_expiration_time, else close_time
    volume: Decimal
    volume_24h: Decimal
    open_interest: Decimal
    yes_bid: Decimal | None
    yes_bid_size: Decimal
    yes_ask: Decimal | None
    yes_ask_size: Decimal
    no_ask: Decimal | None
    market_type: str
    price_ranges: tuple = ()        # ((start, end, step), ...) from the market's own price_ranges

    def tick_at(self, price: Decimal | None) -> Decimal | None:
        """Price tick (step) of the range containing price, from the exchange's own data. None if the market publishes no ranges."""
        if price is None:
            return None
        for lo, hi, step in self.price_ranges:
            if lo <= price <= hi:
                return step
        return None

    @property
    def quotes(self) -> list[Quote]:
        out = []
        if self.yes_ask is not None:
            out.append(Quote("yes", self.yes_ask, self.yes_ask_size))
        if self.no_ask is not None:
            out.append(Quote("no", self.no_ask, self.yes_bid_size))  # NO ask size == YES bid size
        return out


def parse_market(m: dict) -> Market:
    close = parse_ts(m.get("close_time"))
    res = parse_ts(m.get("expected_expiration_time")) or close
    z = Decimal("0")
    return Market(
        ticker=m["ticker"], event_ticker=m.get("event_ticker", ""), title=m.get("title", ""),
        status=m.get("status", ""), result=m.get("result", "") or "",
        close_time=close, resolve_time=res,
        volume=dec(m.get("volume_fp")) or z, volume_24h=dec(m.get("volume_24h_fp")) or z,
        open_interest=dec(m.get("open_interest_fp")) or z,
        yes_bid=dec(m.get("yes_bid_dollars")), yes_bid_size=dec(m.get("yes_bid_size_fp")) or z,
        yes_ask=dec(m.get("yes_ask_dollars")), yes_ask_size=dec(m.get("yes_ask_size_fp")) or z,
        no_ask=dec(m.get("no_ask_dollars")), market_type=m.get("market_type", ""),
        price_ranges=tuple((dec(r["start"]), dec(r["end"]), dec(r["step"])) for r in (m.get("price_ranges") or [])),
    )


class KalshiPublic:
    """Read-only. There is intentionally no method that sends anything but GET."""

    def __init__(self, base_url: str = DEFAULT_BASE, timeout: float = 60.0):
        self.base = base_url.rstrip("/")
        self._c = httpx.Client(timeout=timeout, headers={"User-Agent": "pbot-optimizer-paper/0.1"})

    def _get(self, path: str, params: dict | None = None) -> dict:
        for attempt in range(6):
            r = self._c.get(self.base + path, params=params)
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(1.5 * (attempt + 1))
                continue
            r.raise_for_status()
            return r.json()
        raise RuntimeError(f"Kalshi GET {path} kept failing (last status {r.status_code})")

    def iter_open_markets(self, page_limit: int = 1000, max_pages: int = 200) -> Iterator[dict]:
        cursor = ""
        for _ in range(max_pages):
            p = {"status": "open", "mve_filter": "exclude", "limit": page_limit}
            if cursor:
                p["cursor"] = cursor
            d = self._get("/markets", p)
            yield from d.get("markets", [])
            cursor = d.get("cursor") or ""
            if not cursor:
                return

    def get_market(self, ticker: str) -> dict:
        return self._get(f"/markets/{ticker}")["market"]

    def get_event(self, event_ticker: str) -> dict:
        return self._get(f"/events/{event_ticker}")["event"]

    def iter_settled_markets(self, min_settled_ts: int, max_settled_ts: int | None = None, page_limit: int = 1000) -> Iterator[dict]:
        cursor = ""
        while True:
            p = {"status": "settled", "mve_filter": "exclude", "limit": page_limit, "min_settled_ts": min_settled_ts}
            if max_settled_ts:
                p["max_settled_ts"] = max_settled_ts
            if cursor:
                p["cursor"] = cursor
            d = self._get("/markets", p)
            yield from d.get("markets", [])
            cursor = d.get("cursor") or ""
            if not cursor:
                return

    def batch_candlesticks(self, tickers: list[str], start_ts: int, end_ts: int, period_minutes: int = 60) -> list[dict]:
        assert len(tickers) <= 100
        d = self._get("/markets/candlesticks", {"market_tickers": ",".join(tickers), "start_ts": start_ts,
                                                  "end_ts": end_ts, "period_interval": period_minutes})
        return d.get("markets", [])
