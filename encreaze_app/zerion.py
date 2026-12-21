"""t232u: Zerion API as ONE read-only source in the ENCREAZE data aggregation (wallet positions, incl. Robinhood Chain DeFi positions).

  * Key: read at call time from accounts/zerion.env (mode 0600, ZERION_API_KEY) or the ZERION_API_KEY environment variable. It is sent only as the
    HTTP Basic username to api.zerion.io. It is never returned, logged, written or put in an error message (errors carry the HTTP status only).
  * Solana addresses: GET /v1/wallets/{address}/positions/?currency=usd WITHOUT filter[positions] (Zerion answers 400 to only_complex / no_filter
    for Solana addresses).
  * EVM addresses: Robinhood Chain DeFi positions = filter[chain_ids]=robinhood & filter[positions]=only_complex.
  * Real responses only: each position keeps Zerion's protocol name, position type (deposit, loan, staked, reward, locked, wallet), token quantity,
    USD value (None when Zerion gives none) and group_id. If Zerion fails, the answer says unavailable; no position or value is invented.
Read-only: nothing is sent, signed or moved. PAPER mode. Not counted into the ENCREAZE balance (shown beside it as a source)."""
from __future__ import annotations

import base64
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from . import config as C

ZEROPOINT_LUCK_MODE = "score"
BASE = "https://api.zerion.io/v1"
UA = "encreaze-paper/1.0"                      # Zerion answers 403 without a User-Agent
KEY_FILE = C.ROOT / "accounts" / "zerion.env"
EVM_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
SOL_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _key(path: Path | None = None) -> str | None:
    """The API key, or None. Read fresh each call; never cached in a module constant, never returned to a caller outside this module."""
    v = os.environ.get("ZERION_API_KEY")
    if v:
        return v.strip()
    p = Path(path or KEY_FILE)
    try:
        for line in p.read_text().splitlines():
            if line.strip().startswith("ZERION_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'") or None
    except OSError:
        return None
    return None


def http_get(url: str, timeout: int = 20, key_path: Path | None = None):
    """GET with Basic auth (key as username, empty password). Raises on HTTP errors (status only in the message)."""
    k = _key(key_path)
    if not k:
        raise PermissionError("no Zerion key configured")
    auth = base64.b64encode((k + ":").encode()).decode()
    req = urllib.request.Request(url, headers={"Authorization": "Basic " + auth, "User-Agent": UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code}") from None
    finally:
        k = auth = None  # noqa: F841


def positions_url(address: str) -> str | None:
    """The positions URL for an address under the rules above, or None for an address that is neither Solana nor EVM."""
    a = str(address or "").strip()
    q = {"currency": "usd"}
    if EVM_RE.match(a):
        q.update({"filter[chain_ids]": "robinhood", "filter[positions]": "only_complex"})
    elif not SOL_RE.match(a):
        return None
    return f"{BASE}/wallets/{urllib.parse.quote(a)}/positions/?" + urllib.parse.urlencode(q)


def _num(x):
    try:
        return None if x is None else format(float(x), ".10g") if not isinstance(x, str) else x
    except (TypeError, ValueError):
        return None


def normalize(item: dict) -> dict:
    """One Zerion position -> the fields ENCREAZE shows (Zerion's own values; missing stays None)."""
    at = (item or {}).get("attributes") or {}
    fi = at.get("fungible_info") or {}
    q = at.get("quantity") or {}
    app = at.get("application_metadata") or {}
    rel = ((item or {}).get("relationships") or {}).get("chain", {}).get("data", {})
    return {"id": item.get("id"), "chain": rel.get("id"), "protocol": at.get("protocol") or app.get("name"), "position_type": at.get("position_type"),
            "name": at.get("name"), "token": fi.get("symbol"), "quantity": _num(q.get("numeric")), "value_usd": _num(at.get("value")),
            "price_usd": _num(at.get("price")), "group_id": at.get("group_id")}


class Zerion:
    def __init__(self, fetch=http_get):
        self.fetch = fetch

    def chains(self) -> dict:
        """Zerion's supported chains (live): count and whether robinhood is listed; unavailable on any failure."""
        try:
            d = self.fetch(f"{BASE}/chains/")
            ids = [c.get("id") for c in (d or {}).get("data") or []]
            return {"status": "ok", "count": len(ids), "robinhood": "robinhood" in ids, "at": _now(), "source": "Zerion API /v1/chains"}
        except Exception as e:  # noqa: BLE001
            return {"status": "unavailable", "reason": f"Zerion: {type(e).__name__}: {str(e)[:40]}", "at": _now()}

    def positions(self, address: str) -> dict:
        """Live positions for one public address under the Solana / EVM rules; unavailable (positions None) on any failure."""
        url = positions_url(address)
        if url is None:
            return {"status": "unsupported", "address": address, "reason": "not a Solana or EVM address"}
        kind = "evm" if EVM_RE.match(address.strip()) else "solana"
        try:
            d = self.fetch(url)
            rows = [normalize(x) for x in (d or {}).get("data") or [] if isinstance(x, dict)]
            return {"status": "ok", "address": address, "kind": kind, "scope": "Robinhood Chain DeFi positions (only_complex)" if kind == "evm" else "all Solana positions",
                    "positions": rows, "count": len(rows), "at": _now(), "source": "Zerion API /v1/wallets/{address}/positions (live, read-only)"}
        except Exception as e:  # noqa: BLE001
            return {"status": "unavailable", "address": address, "kind": kind, "reason": f"Zerion: {type(e).__name__}: {str(e)[:40]}", "at": _now(),
                    "positions": None, "note": "no position or value is shown (nothing is invented)"}
