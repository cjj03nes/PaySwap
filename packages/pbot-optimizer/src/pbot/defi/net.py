"""Read-only network layer for the PAPER DeFi venue.

* GET is open (public data). POST is allowed ONLY for: Aave GraphQL queries (no mutations), the three UNSIGNED-transaction builders
  (Jupiter /swap, ParaSwap /transactions, KyberSwap /route/build), and JSON-RPC with a read-only method allow-list.
* Nothing in this package signs anything, and no environment variable or credential file is ever read.
"""
from __future__ import annotations

import base64
import time
from collections import defaultdict
from typing import Any
from urllib.parse import urlparse

import httpx

from . import config as C


class SourceError(RuntimeError):
    """A data source failed or needs a key. Never papered over with made-up data."""

    def __init__(self, source: str, msg: str):
        super().__init__(f"SOURCE FAILED [{source}]: {msg}")
        self.source, self.msg = source, msg


SOL_READ_METHODS = frozenset({"getAccountInfo", "getBalance", "getTokenAccountsByOwner", "simulateTransaction", "getMinimumBalanceForRentExemption",
                              "getLatestBlockhash", "getSlot", "getHealth", "getMultipleAccounts", "getRecentPrioritizationFees"})
EVM_READ_METHODS = frozenset({"eth_call", "eth_estimateGas", "eth_gasPrice", "eth_getBalance", "eth_blockNumber", "eth_chainId", "eth_getLogs",
                              "eth_getTransactionReceipt", "eth_getBlockByNumber", "eth_feeHistory"})
BUILDER_PATHS = ("/swap/v1/swap", "/transactions/", "/route/build")        # unsigned-tx builders only
BUILDER_HOSTS = {"lite-api.jup.ag", "api.paraswap.io", "aggregator-api.kyberswap.com"}


class Net:
    def __init__(self, timeout: float = 30.0, client: httpx.Client | None = None):
        self._c = client or httpx.Client(timeout=timeout, headers={"User-Agent": "pbot-optimizer-paper/0.3 (read-only research)"})
        self.stats: dict[str, list[float]] = defaultdict(list)       # host -> latencies in ms (successful calls)
        self.calls = 0

    def _send(self, method: str, url: str, source: str, tries: int, **kw) -> httpx.Response:
        last = ""
        for attempt in range(tries):
            t0 = time.perf_counter()
            self.calls += 1
            try:
                r = self._c.request(method, url, **kw)
            except httpx.HTTPError as e:
                last = repr(e)[:160]
                time.sleep(1.5 * (attempt + 1))
                continue
            if r.status_code == 429 or r.status_code >= 500:
                last = f"HTTP {r.status_code}"
                time.sleep(2 * (attempt + 1) ** 1.5)
                continue
            self.stats[urlparse(url).netloc].append((time.perf_counter() - t0) * 1000)
            return r
        raise SourceError(source, f"{last or 'no response'} after {tries} tries")

    def get(self, url: str, source: str, params: dict | None = None, headers: dict | None = None, tries: int = 3) -> Any:
        r = self._send("GET", url, source, tries, params=params, headers=headers)
        if r.status_code in (401, 402, 403):
            raise SourceError(source, f"HTTP {r.status_code} (needs a key or blocks keyless access): {r.text[:120]}")
        if r.status_code >= 400:
            raise SourceError(source, f"HTTP {r.status_code}: {r.text[:200]}")
        try:
            return r.json()
        except ValueError:
            raise SourceError(source, f"non-JSON response: {r.text[:120]}")

    def post_builder(self, url: str, body: dict, source: str, params: dict | None = None) -> Any:
        u = urlparse(url)
        if u.netloc not in BUILDER_HOSTS or not any(p in u.path for p in BUILDER_PATHS):
            raise PermissionError(f"POST to {url} is not an allow-listed unsigned-transaction builder (paper-only)")
        r = self._send("POST", url, source, 2, json=body, params=params)
        if r.status_code >= 400:
            raise SourceError(source, f"HTTP {r.status_code}: {r.text[:300]}")
        return r.json()

    def post_read(self, url: str, body: dict, source: str) -> Any:
        """POST used purely as a read query (e.g. Jito's stats endpoint takes a JSON filter). Allow-listed hosts only."""
        if urlparse(url).netloc not in {"kobe.mainnet.jito.network"}:
            raise PermissionError(f"POST read to {url} is not allow-listed")
        r = self._send("POST", url, source, 3, json=body)
        if r.status_code >= 400:
            raise SourceError(source, f"HTTP {r.status_code}: {r.text[:200]}")
        return r.json()

    def graphql(self, query: str, source: str = "aave-api") -> Any:
        if "mutation" in query.lower() or "subscription" in query.lower():
            raise PermissionError("only read-only GraphQL queries are allowed")
        r = self._send("POST", C.AAVE_GQL, source, 3, json={"query": query})
        if r.status_code >= 400:
            raise SourceError(source, f"HTTP {r.status_code}: {r.text[:200]}")
        j = r.json()
        if j.get("errors"):
            raise SourceError(source, f"GraphQL errors: {str(j['errors'])[:300]}")
        return j["data"]


class SolRpc:
    def __init__(self, net: Net, url: str = C.SOLANA_RPC):
        self.net, self.url = net, url

    def call(self, method: str, params: list):
        if method not in SOL_READ_METHODS:
            raise PermissionError(f"Solana RPC method {method!r} is not allowed: paper-only, read-only")
        r = self.net._send("POST", self.url, "solana-rpc", 4, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        if r.status_code >= 400:
            raise SourceError("solana-rpc", f"HTTP {r.status_code}: {r.text[:200]}")
        j = r.json()
        if "error" in j:
            raise SourceError("solana-rpc", f"{method}: {j['error']}")
        return j["result"]

    def balance(self, addr: str) -> int:
        return self.call("getBalance", [addr])["value"]

    def token_balance(self, owner: str, mint: str) -> tuple[int, bool]:
        """(spendable raw balance, any account of that mint is frozen). Frozen accounts (e.g. blacklisted USDC) make every swap touching them fail."""
        v = self.call("getTokenAccountsByOwner", [owner, {"mint": mint}, {"encoding": "jsonParsed"}])["value"]
        infos = [a["account"]["data"]["parsed"]["info"] for a in v]
        frozen = any(i.get("state") == "frozen" for i in infos)
        return sum(int(i["tokenAmount"]["amount"]) for i in infos if i.get("state") != "frozen"), frozen

    def account_b64(self, addr: str) -> bytes | None:
        v = self.call("getAccountInfo", [addr, {"encoding": "base64"}])["value"]
        return None if v is None else base64.b64decode(v["data"][0])

    def simulate(self, tx_b64: str, accounts: list[str] | None = None) -> dict:
        cfg: dict = {"encoding": "base64", "sigVerify": False, "replaceRecentBlockhash": True, "commitment": "confirmed"}
        if accounts:
            cfg["accounts"] = {"encoding": "base64", "addresses": accounts}
        return self.call("simulateTransaction", [tx_b64, cfg])["value"]


class EvmRpc:
    def __init__(self, net: Net, chain: str, url: str | None = None):
        self.net, self.chain, self.url = net, chain, url or C.EVM_RPC[chain]

    def call(self, method: str, params: list):
        if method not in EVM_READ_METHODS:
            raise PermissionError(f"EVM RPC method {method!r} is not allowed: paper-only, read-only")
        r = self.net._send("POST", self.url, f"{self.chain}-rpc", 3, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        if r.status_code >= 400:
            raise SourceError(f"{self.chain}-rpc", f"HTTP {r.status_code}: {r.text[:200]}")
        j = r.json()
        if "error" in j:
            raise SourceError(f"{self.chain}-rpc", f"{method}: {j['error']}")
        return j["result"]

    def eth_call(self, to: str, data: str, frm: str | None = None, value: int = 0, override: dict | None = None) -> str:
        tx = {"to": to, "data": data}
        if frm:
            tx["from"] = frm
        if value:
            tx["value"] = hex(value)
        params = [tx, "latest"] + ([override] if override else [])
        return self.call("eth_call", params)

    def gas_price(self) -> int:
        return int(self.call("eth_gasPrice", []), 16)

    def balance(self, addr: str) -> int:
        return int(self.call("eth_getBalance", [addr, "latest"]), 16)


# ---- tiny ABI helpers (read-only calldata / return decoding) --------------------------------------------------------------------
def word(n: int) -> str:
    return f"{n:064x}"


def addr_word(a: str) -> str:
    return a.lower().replace("0x", "").rjust(64, "0")


def words(hexstr: str) -> list[int]:
    h = hexstr[2:] if hexstr.startswith("0x") else hexstr
    return [int(h[i:i + 64], 16) for i in range(0, len(h) - len(h) % 64, 64)]


def decode_string(hexstr: str) -> str:
    h = hexstr[2:]
    if len(h) == 64:                                     # bytes32 symbol (old tokens)
        return bytes.fromhex(h).rstrip(b"\0").decode(errors="replace")
    off = int(h[:64], 16) * 2
    n = int(h[off:off + 64], 16)
    return bytes.fromhex(h[off + 64:off + 64 + 2 * n]).decode(errors="replace")
