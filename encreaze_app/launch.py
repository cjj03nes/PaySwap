"""t227u launch-candidate guards for ENCREAZE (PAPER, 127.0.0.1 only). Nothing here signs, sends, deploys or moves money.

- RateLimiter: per-visitor token bucket. A visitor is the logged-in account id, else the client address. Behind a reverse proxy the client address is the
  right-most X-Forwarded-For entry, read ONLY when ENCREAZE_TRUST_PROXY=1 (otherwise the header is ignored, so it cannot be spoofed). On this computer every
  browser is 127.0.0.1, so all anonymous local visitors share one bucket until a proxy is in front.
- Breaker: a pause switch (circuit breaker) that halts paper actions. The operator at this computer sets it with ./encreaze pause / resume (a file in ops/);
  it also trips by itself when paper actions across all accounts exceed a per-minute ceiling. Reads (prices, balances, pages) keep working while paused.
- Monitor: local append-only ops/monitor.jsonl (0600) of unusual paper activity and privilege changes. It records account ids, event kinds, routes and
  counts only: never an email, password, cookie, request body, address, key, token or URL.
- PLAIN: plain-language messages that replace upstream / exception text in user-facing errors."""
from __future__ import annotations

import json
import os
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from . import config as C

OPS_DIR = C.ROOT / "ops"
MONITOR_MAX_BYTES = 5 * 1024 * 1024
# per-visitor limits (requests per minute, burst)
ACCOUNT_LIVE_LIMIT = (120, 40)      # logged-in accounts: routes that trigger live price / quote lookups
ANON_API_LIMIT = (240, 60)          # anonymous visitors: every other /api request (401s, docs, health)
AUTH_LIMIT = (20, 10)               # t230u: login and password-change attempts per visitor (client address), any email: credential stuffing / CPU
ACCOUNT_WRITE_LIMIT = (120, 60)     # t230u: paper POST actions per logged-in account (non-live routes): one account stays far below the site-wide breaker (600/min)
LIVE_PREFIXES = ("/api/asset/", "/api/interop/aggregate/", "/api/overview", "/api/farm", "/api/reserves", "/api/token", "/api/contracts/preview",
                 "/api/swap", "/api/interop/protection-quote", "/api/xchain/", "/api/contracts/deposit", "/api/deploy/")
MAX_CONNECTIONS = 64                # concurrent connections the server works on; more get an immediate 503
LISTEN_BACKLOG = 64
BREAKER_ACTIONS_PER_MIN = int(os.environ.get("ENCREAZE_BREAKER_ACTIONS_PER_MIN") or 600)   # all accounts together
UNUSUAL_ACTIONS_PER_MIN = 60        # one account
UNUSUAL_REFUSALS_PER_MIN = 20       # one account or visitor
HSTS = "max-age=31536000"           # sent ONLY when the server runs with --secure-cookies (served over HTTPS behind a proxy); never on plain local HTTP

PLAIN = {
    "SOURCE_FAILURE": "A live price or quote source didn't answer. Nothing was recorded. Try again in a minute.",
    "REFUSED_OR_SOURCE_FAILURE": "This was refused, or a live price source didn't answer. Nothing was recorded.",
    "REFUSED": "That position can't take this action right now: it may not exist in this account, may already be done, or may not be waiting for approval. Nothing was recorded.",
    "BAD_REQUEST": "Some of the details aren't valid. Check the amount and fields.",
    "BAD_JSON": "The request body must be a JSON object.",
    "INTERNAL": "internal error (details are not returned to the browser)",
    "RATE_LIMITED": "Too many requests from this visitor. Wait a minute, then try again.",
    "PAUSED": "ENCREAZE paper actions are paused by the operator right now. Nothing was recorded. Prices and balances can still be viewed.",
    "SIGNUP_PAUSED": "New sign-ups are paused by the operator right now. Please try again later.",
    "BUSY": "The server is busy right now. Try again in a few seconds.",
    "OPERATOR_APPROVAL_REQUIRED": "Farm and stake approvals are made by the site operator, not by account holders. A position over the approval threshold "
                                  "waits for that approval. Nothing was recorded.",
}
LEAKY_CODES = {"SOURCE_FAILURE", "REFUSED_OR_SOURCE_FAILURE", "REFUSED"}   # their message can carry upstream response text or internal reasons


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class RateLimiter:
    """Token bucket per key. check() True = allowed (consumes a token). The table is bounded (oldest keys dropped)."""

    def __init__(self, per_min: float, burst: int, now=time.monotonic, max_keys: int = 20000):
        self.rate, self.burst, self.now, self.max_keys = per_min / 60.0, float(burst), now, max_keys
        self.b: dict = {}
        self.lock = threading.Lock()

    def check(self, key: str) -> bool:
        """Take one token from this key's bucket. True = allowed; False = rate limited (nothing is consumed)."""
        with self.lock:
            t = self.now()
            tok, last = self.b.pop(key, (self.burst, t))
            tok = min(self.burst, tok + (t - last) * self.rate)
            ok = tok >= 1.0
            self.b[key] = (tok - 1.0 if ok else tok, t)
            while len(self.b) > self.max_keys:
                self.b.pop(next(iter(self.b)))
            return ok


def visitor_key(client_ip: str, headers, account: str | None) -> str:
    """Who a request counts against: the logged-in account id, else the client address (proxy header only when ENCREAZE_TRUST_PROXY=1)."""
    if account:
        return "acct:" + account
    ip = client_ip
    if os.environ.get("ENCREAZE_TRUST_PROXY") == "1":
        xff = [x.strip() for x in str(headers.get("X-Forwarded-For") or "").split(",") if x.strip()]
        if xff:
            ip = xff[-1][:64]
    return "ip:" + ip


def is_live_route(path: str) -> bool:
    """True when this API path can trigger a live price or quote lookup upstream."""
    return any(path == p or (p.endswith("/") and path.startswith(p)) for p in LIVE_PREFIXES)


class Monitor:
    """Append-only local log of unusual paper activity and privilege changes. Only allow-listed, non-secret fields are written."""
    SAFE = {"account", "route", "count", "window_s", "status", "reason", "by", "position", "visitor_kind", "threshold", "chain", "state"}

    def __init__(self, ops_dir: Path | None = None):
        self.dir = Path(ops_dir or OPS_DIR)
        self.path = self.dir / "monitor.jsonl"
        self.lock = threading.Lock()
        self.actions: dict = {}       # account -> deque[timestamps]
        self.refusals: dict = {}      # visitor -> deque[timestamps]
        self.flagged: dict = {}       # (kind, who) -> last flag time
        self.all_actions: deque = deque()

    def event(self, kind: str, **fields) -> dict:
        """Append one event (0600 file, 0700 dir). Only the SAFE fields are written; anything else passed in is dropped."""
        rec = {"ts": _now_iso(), "kind": kind, "mode": C.MODE}
        for k, v in fields.items():
            if k in self.SAFE and v is not None:
                rec[k] = v if isinstance(v, (int, float, bool)) else str(v)[:120]
        line = json.dumps(rec, sort_keys=True) + "\n"
        with self.lock:
            self.dir.mkdir(parents=True, exist_ok=True)
            os.chmod(self.dir, 0o700)
            if self.path.exists() and self.path.stat().st_size > MONITOR_MAX_BYTES:
                os.replace(self.path, self.path.with_suffix(".jsonl.1"))
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a") as f:
                f.write(line)
            os.chmod(self.path, 0o600)
        return rec

    @staticmethod
    def _bump(table: dict, key: str, now: float, window: float = 60.0) -> int:
        q = table.setdefault(key, deque())
        q.append(now)
        while q and q[0] < now - window:
            q.popleft()
        return len(q)

    def _flag_once(self, kind: str, who: str, now: float) -> bool:
        last = self.flagged.get((kind, who))
        if last is not None and now - last < 60:
            return False
        self.flagged[(kind, who)] = now
        return True

    def paper_action(self, account: str | None, route: str, status: int, breaker: "Breaker | None" = None, now: float | None = None) -> None:
        """Count one finished paper action; log a burst from one account, many refusals, and trip the breaker on a site-wide surge."""
        now = time.monotonic() if now is None else now
        who = account or "anonymous"
        if status < 400:
            n = self._bump(self.actions, who, now)
            if n > UNUSUAL_ACTIONS_PER_MIN and self._flag_once("burst", who, now):
                self.event("unusual_activity", reason="paper action burst from one account", account=who, route=route, count=n, window_s=60, threshold=UNUSUAL_ACTIONS_PER_MIN)
            self.all_actions.append(now)
            while self.all_actions and self.all_actions[0] < now - 60:
                self.all_actions.popleft()
            if breaker is not None and len(self.all_actions) > BREAKER_ACTIONS_PER_MIN and not breaker.state()["paused"]:
                breaker.pause(f"automatic: more than {BREAKER_ACTIONS_PER_MIN} paper actions in 60 s across all accounts", by="automatic", monitor=self)
        elif status not in (401, 503):
            n = self._bump(self.refusals, who, now)
            if n > UNUSUAL_REFUSALS_PER_MIN and self._flag_once("refusals", who, now):
                self.event("unusual_activity", reason="many refused paper actions", account=who, route=route, count=n, window_s=60, threshold=UNUSUAL_REFUSALS_PER_MIN)

    def rate_limited(self, visitor: str, route: str, now: float | None = None) -> None:
        """Log a per-visitor rate-limit hit (once a minute per visitor). Anonymous visitors are logged by kind only, never by address."""
        now = time.monotonic() if now is None else now
        kind = "account" if visitor.startswith("acct:") else "anonymous"
        if self._flag_once("rate", visitor, now):     # never the address itself: anonymous visitors are logged as a kind only
            self.event("unusual_activity", reason="per-visitor rate limit hit", visitor_kind=kind, account=visitor[5:] if kind == "account" else None, route=route)

    def tail(self, n: int = 20) -> list:
        """The newest n monitor events (for ./encreaze ops-status)."""
        if not self.path.exists():
            return []
        return [json.loads(x) for x in self.path.read_text().splitlines()[-n:] if x.strip()]


class Breaker:
    """Pause switch. State lives in ops/pause.json so the operator CLI and the running server share it (the server re-reads it when it changes)."""

    def __init__(self, ops_dir: Path | None = None):
        self.dir = Path(ops_dir or OPS_DIR)
        self.path = self.dir / "pause.json"
        self._cache = (None, {"paused": False})
        self.lock = threading.Lock()

    def state(self) -> dict:
        """Current pause state, re-read when the file changes. An unreadable file counts as paused (fail closed)."""
        try:
            m = self.path.stat().st_mtime_ns
        except FileNotFoundError:
            return {"paused": False}
        if self._cache[0] != m:
            try:
                st = json.loads(self.path.read_text())
            except (OSError, ValueError):
                st = {"paused": True, "reason": "pause file unreadable: treated as paused"}     # fail closed
            self._cache = (m, st)
        return self._cache[1]

    def _write(self, st: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(st))
        os.replace(tmp, self.path)

    def pause(self, reason: str, by: str = "operator", monitor: Monitor | None = None) -> dict:
        """Halt every paper action (and sign-ups) until resume(); reads keep working. Logged as a privilege change."""
        st = {"paused": True, "reason": str(reason or "paused by the operator")[:200], "by": by, "since": _now_iso()}
        with self.lock:
            self._write(st)
        if monitor is not None:
            monitor.event("privilege_change", reason="paper actions paused: " + st["reason"], by=by, state="paused")
        return st

    def resume(self, by: str = "operator", monitor: Monitor | None = None) -> dict:
        """Allow paper actions again. Logged as a privilege change."""
        st = {"paused": False, "by": by, "since": _now_iso()}
        with self.lock:
            self._write(st)
        if monitor is not None:
            monitor.event("privilege_change", reason="paper actions resumed", by=by, state="running")
        return st
