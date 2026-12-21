"""Tiny GET-only HTTP helper shared by the new PAPER venues (no auth headers, no POST/PUT/DELETE)."""
from __future__ import annotations

import threading
import time

import httpx


class PublicGet:
    """GET-only client with retry/backoff and an optional minimum spacing between calls (public rate limits)."""

    def __init__(self, base: str, min_interval: float = 0.0, timeout: float = 40.0, user_agent: str | None = "pbot-optimizer-paper/0.2 (read-only research)"):
        self.base = base.rstrip("/")
        self.min_interval = min_interval
        self._last = 0.0
        self._lock = threading.Lock()
        self._c = httpx.Client(timeout=timeout, headers={"User-Agent": user_agent} if user_agent else None)   # None = httpx default UA (ESPN 403s the custom one)
        self.calls = 0

    def get(self, path: str, params: dict | None = None, tries: int = 6):
        url = path if path.startswith("http") else self.base + path
        last = None
        for attempt in range(tries):
            if self.min_interval:
                with self._lock:
                    wait = self._last + self.min_interval - time.time()
                    if wait > 0:
                        time.sleep(wait)
                    self._last = time.time()
            self.calls += 1
            try:
                r = self._c.get(url, params=params)
            except httpx.HTTPError as e:
                last = repr(e)
                time.sleep(2 * (attempt + 1))
                continue
            if r.status_code == 429 or r.status_code >= 500:
                last = f"HTTP {r.status_code}"
                time.sleep(min(60, 4 * (attempt + 1) ** 2) if r.status_code == 429 else 2 * (attempt + 1))
                continue
            if r.status_code == 404:
                return None
            r.raise_for_status()
            return r.json()
        raise RuntimeError(f"GET {url} kept failing ({last})")
