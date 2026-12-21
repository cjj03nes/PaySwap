"""t205u / t206u: REAL balances of a logged-in account's connected PUBLIC wallet addresses, read from public chain APIs that need no key.

  * Solana   : api.mainnet-beta.solana.com  getBalance (SOL) + getTokenAccountsByOwner (SPL Token and Token-2022) -> every supported mint
               (Solana-native tokens, xStocks, and the Jupiter-verified Solana-wrapped versions of other-chain assets, reported as wrapped)
  * Ethereum / BNB Chain / Arbitrum One / Cronos : publicnode / cronos public JSON-RPC eth_getBalance (native coin) + USDC balanceOf (verified contract)
  * Bitcoin  : mempool.space address API (confirmed chain_stats funded - spent)
  * Stellar  : horizon.stellar.org accounts (native XLM + Circle USDC issuer only)
  * Pi       : api.mainnet.minepi.com accounts (native Pi)
  * Robinhood Chain: no public key-free RPC on file -> reported as unavailable (never estimated)
Read-only: no transaction is built or signed, no key is used. A chain that cannot be read is reported 'unavailable' with the reason; nothing is filled in.
A connected address is a public address the user typed or a browser wallet shared: reading it proves what that address holds, not who owns it."""
from __future__ import annotations

import json
import threading
import time
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal

from . import assets as AS
from . import config as C

SOL_RPC = "https://api.mainnet-beta.solana.com"
TOKEN_PROGRAMS = ("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA", "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb")
EVM_RPC = {AS.ETHEREUM: ("https://ethereum-rpc.publicnode.com", "ETH"), AS.BNB: ("https://bsc-rpc.publicnode.com", "BNB"),
           AS.ARBITRUM: ("https://arbitrum-one-rpc.publicnode.com", "ETH"), AS.CRONOS: ("https://evm.cronos.org", "CRO")}
BTC_API = "https://mempool.space/api/address/"
HORIZON = {AS.STELLAR: ("https://horizon.stellar.org/accounts/", "XLM"), AS.PI: ("https://api.mainnet.minepi.com/accounts/", "PI")}
UA = {"User-Agent": "encreaze-paper/1 (local dashboard, read-only balances)", "Accept": "application/json"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def http_get(url: str, timeout: int = 15):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        return json.loads(r.read().decode())


def http_rpc(url: str, method: str, params: list, timeout: int = 15):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    with urllib.request.urlopen(urllib.request.Request(url, data=body, headers={**UA, "Content-Type": "application/json"}), timeout=timeout) as r:
        d = json.loads(r.read().decode())
    if d.get("error"):
        raise RuntimeError(f"{method}: {d['error']}")
    return d["result"]


def mint_index() -> dict:
    """Solana mint -> (supported symbol, decimals, how). Wrapped tokens of other-chain assets are flagged so they are never mixed up with the native coin."""
    out = {}
    for a in C.SUPPORTED:
        if a.get("mint") and a.get("mint_verified") is not False:
            out[a["mint"]] = (a["symbol"], a.get("decimals"), "native SPL" if a.get("group") != "tokenized-stocks" else "xStocks SPL (Token-2022)")
        elif a.get("sol_wrapped"):
            out[a["sol_wrapped"]["mint"]] = (a["symbol"], a["sol_wrapped"]["decimals"], "Solana-wrapped " + a["sol_wrapped"]["name"])
    return out


def pooled_get(url: str, timeout: int = 15):
    """t231u: REST GET with failover across the public pool for that API (sources.REST_POOLS)."""
    from .sources import failover_get
    return failover_get(url, timeout=timeout, get=http_get)


def pooled_rpc(url: str, method: str, params: list, timeout: int = 15):
    """t231u: JSON-RPC with failover across the chain's public node pool (sources.RPC_POOLS). A balance is exact, so nodes are not averaged."""
    from .sources import failover_rpc
    return failover_rpc(url, method, params, timeout=timeout, rpc=http_rpc)


class ChainReader:
    def __init__(self, get=pooled_get, rpc=pooled_rpc, ttl: int = 30, clock=time.time):
        self.get, self.rpc, self.ttl, self.clock = get, rpc, ttl, clock
        self._cache: dict = {}
        self._lock = threading.Lock()

    def read(self, chain: str, address: str) -> dict:
        key = (chain, address)
        now = self.clock()
        with self._lock:
            hit = self._cache.get(key)
            if hit and now < hit[0]:
                return hit[1]
        try:
            val = {"status": "ok", "chain": chain, "address": address, "holdings": self._read(chain, address), "at": _now()}
        except NotImplementedError as e:
            val = {"status": "unavailable", "chain": chain, "address": address, "reason": str(e), "at": _now()}
        except Exception as e:  # noqa: BLE001
            val = {"status": "unavailable", "chain": chain, "address": address, "reason": f"{type(e).__name__}: {e}"[:300], "at": _now()}
        with self._lock:
            self._cache[key] = (now + (self.ttl if val["status"] == "ok" else 10), val)
        return val

    # each returns [{"symbol", "units" (str), "how", "source"}], only non-zero rows of supported assets
    def _read(self, chain: str, address: str) -> list:
        if chain == AS.SOLANA:
            return self._solana(address)
        if chain in EVM_RPC:
            return self._evm(chain, address)
        if chain == AS.BITCOIN:
            st = self.get(BTC_API + address)["chain_stats"]
            sats = int(st["funded_txo_sum"]) - int(st["spent_txo_sum"])
            return [{"symbol": "BTC", "units": str(Decimal(sats) / Decimal(10**8)), "how": "native BTC (confirmed)", "source": "mempool.space address API"}] if sats else []
        if chain in HORIZON:
            url, native = HORIZON[chain]
            d = self.get(url + address)
            rows = []
            usdc_issuer = AS.USDC_CHAINS[AS.STELLAR]["address"].split(":")[1]
            for b in d.get("balances", []):
                amt = Decimal(b["balance"])
                if not amt:
                    continue
                if b.get("asset_type") == "native":
                    rows.append({"symbol": native, "units": str(amt), "how": "native " + native, "source": url.split("/accounts/")[0].split("//")[1] + " Horizon"})
                elif chain == AS.STELLAR and b.get("asset_code") == "USDC" and b.get("asset_issuer") == usdc_issuer:
                    rows.append({"symbol": "USDC", "units": str(amt), "how": "Circle USDC on Stellar", "source": "horizon.stellar.org Horizon"})
            return rows
        raise NotImplementedError(f"no public key-free balance API on file for chain '{chain}': balance not read (not estimated)")

    def _solana(self, address: str) -> list:
        rows = []
        lam = int(self.rpc(SOL_RPC, "getBalance", [address])["value"])
        if lam:
            rows.append({"symbol": "SOL", "units": str(Decimal(lam) / Decimal(10**9)), "how": "native SOL", "source": "Solana RPC getBalance"})
        idx = mint_index()
        agg: dict = {}
        for prog in TOKEN_PROGRAMS:
            for acc in self.rpc(SOL_RPC, "getTokenAccountsByOwner", [address, {"programId": prog}, {"encoding": "jsonParsed"}])["value"]:
                info = acc["account"]["data"]["parsed"]["info"]
                m = info["mint"]
                if m not in idx:
                    continue
                amt = Decimal(info["tokenAmount"]["amount"]) / (Decimal(10) ** int(info["tokenAmount"]["decimals"]))
                if amt:
                    agg[m] = agg.get(m, Decimal(0)) + amt
        for m, amt in agg.items():
            s, _d, how = idx[m]
            rows.append({"symbol": s, "units": str(amt), "how": how, "mint": m, "wrapped": how.startswith("Solana-wrapped"), "source": "Solana RPC getTokenAccountsByOwner"})
        return rows

    def _evm(self, chain: str, address: str) -> list:
        url, native = EVM_RPC[chain]
        rows = []
        wei = int(self.rpc(url, "eth_getBalance", [address, "latest"]), 16)
        if wei:
            rows.append({"symbol": native, "units": str(Decimal(wei) / Decimal(10**18)), "how": f"native {native} on {chain}", "source": url.split("//")[1] + " eth_getBalance"})
        u = AS.USDC_CHAINS.get(chain)
        if u and u.get("address"):
            data = "0x70a08231" + address.lower().replace("0x", "").rjust(64, "0")
            raw = self.rpc(url, "eth_call", [{"to": u["address"], "data": data}, "latest"])
            n = int(raw, 16) if raw and raw != "0x" else 0
            if n:
                rows.append({"symbol": "USDC", "units": str(Decimal(n) / (Decimal(10) ** u["decimals"])), "how": f"USDC on {chain} ({u['address']})", "source": url.split("//")[1] + " eth_call balanceOf"})
        return rows

    def read_all(self, wallets: dict) -> list:
        """wallets = {chain: {"address": ...}} (the account's connected public addresses)."""
        from concurrent.futures import ThreadPoolExecutor
        items = [(ch, (w or {}).get("address")) for ch, w in (wallets or {}).items() if (w or {}).get("address")]
        if not items:
            return []
        with ThreadPoolExecutor(max_workers=6) as ex:
            return list(ex.map(lambda it: self.read(*it), items))


# ---------------------------------------------------------------------------------------------------------------------------------------
# t210u: "is this freshly generated address already in use on-chain?" (read-only, key-free public sources). Used by vault.py before a new
# personal wallet is accepted. A failed lookup is reported as "failed" (with the source and reason) and is NEVER treated as unused.
class ChainUsage:
    EVM_CHAINS = (AS.ETHEREUM, AS.BNB, AS.ARBITRUM, AS.CRONOS)

    def __init__(self, get=None, rpc=None, timeout: int = 10):
        self.get = get or (lambda url: pooled_get(url, timeout=timeout))            # t231u: public-pool failover
        self.rpc = rpc or (lambda url, method, params: pooled_rpc(url, method, params, timeout=timeout))
        self.backoff = 1.0

    @staticmethod
    def _res(chain, source, status, detail=None, reason=None):
        r = {"chain": chain, "source": source, "status": status, "at": _now()}
        if detail is not None:
            r["detail"] = detail
        if reason:
            r["reason"] = str(reason)[:200]
        return r

    def solana(self, addr: str) -> dict:
        src = "api.mainnet-beta.solana.com getAccountInfo + getSignaturesForAddress"
        try:
            acct = self.rpc(SOL_RPC, "getAccountInfo", [addr, {"encoding": "base64"}])
            sigs = self.rpc(SOL_RPC, "getSignaturesForAddress", [addr, {"limit": 1}])
            used = (acct or {}).get("value") is not None or bool(sigs)
            return self._res(AS.SOLANA, src, "in_use" if used else "unused", {"account_exists": (acct or {}).get("value") is not None, "has_signatures": bool(sigs)})
        except Exception as e:  # noqa: BLE001
            return self._res(AS.SOLANA, src, "failed", reason=f"{type(e).__name__}: {e}")

    def evm(self, chain: str, addr: str) -> dict:
        url = EVM_RPC[chain][0]
        src = url.split("//")[1] + " eth_getTransactionCount + eth_getCode + eth_getBalance"
        try:
            nonce = int(self.rpc(url, "eth_getTransactionCount", [addr, "latest"]), 16)
            code = self.rpc(url, "eth_getCode", [addr, "latest"])
            bal = int(self.rpc(url, "eth_getBalance", [addr, "latest"]), 16)
            used = nonce > 0 or (code not in ("0x", "0x0", "", None)) or bal > 0
            return self._res(chain, src, "in_use" if used else "unused", {"nonce": nonce, "has_code": code not in ("0x", "0x0", "", None), "balance_wei_nonzero": bal > 0})
        except Exception as e:  # noqa: BLE001
            return self._res(chain, src, "failed", reason=f"{type(e).__name__}: {e}")

    BTC_SOURCES = (("mempool.space", BTC_API), ("blockstream.info", "https://blockstream.info/api/address/"))

    def bitcoin(self, addr: str) -> dict:
        """mempool.space first, blockstream.info (same Esplora API) as fallback; 'failed' only when neither answered."""
        errs = []
        for name, base in self.BTC_SOURCES:
            src = f"{name} address API (chain_stats + mempool_stats tx_count)"
            try:
                d = self.get(base + addr)
                n = int(d["chain_stats"]["tx_count"]) + int(d["mempool_stats"]["tx_count"])
                r = self._res(AS.BITCOIN, src, "in_use" if n else "unused", {"tx_count": n})
                if errs:
                    r["fallback_after"] = errs
                return r
            except Exception as e:  # noqa: BLE001
                errs.append(f"{name}: {type(e).__name__}: {e}"[:160])
        return self._res(AS.BITCOIN, " + ".join(n for n, _ in self.BTC_SOURCES) + " address APIs", "failed", reason=" | ".join(errs))

    def check(self, addrs: dict) -> dict:
        """addrs = {"solana", "evm", "bitcoin"} (public). Returns per-source results + a summary; lookups run in parallel."""
        jobs = [("solana", lambda: self.solana(addrs["solana"]))]
        jobs += [("evm", (lambda c: lambda: self.evm(c, addrs["evm"]))(c)) for c in self.EVM_CHAINS]
        jobs.append(("bitcoin", lambda: self.bitcoin(addrs["bitcoin"])))
        out = [None] * len(jobs)

        def run(i, f):
            out[i] = f()
        th = [threading.Thread(target=run, args=(i, f), daemon=True) for i, (_k, f) in enumerate(jobs)]
        [t.start() for t in th]
        [t.join(30) for t in th]
        results = [r if r else {"chain": jobs[i][0], "source": "lookup thread", "status": "failed", "reason": "timed out"} for i, r in enumerate(out)]
        return summarize(results)


    # ---- t215u: many addresses at once (every chain address + asset address of one account) -----------------------------------------------
    def solana_many(self, addrs: list) -> dict:
        """getMultipleAccounts (batches of 100) for account existence + getSignaturesForAddress per address. Returns {addr: result}."""
        src = "api.mainnet-beta.solana.com getMultipleAccounts + getSignaturesForAddress"
        out, exists = {}, {}
        for i in range(0, len(addrs), 100):
            chunk = addrs[i:i + 100]
            try:
                vals = (self.rpc(SOL_RPC, "getMultipleAccounts", [chunk, {"encoding": "base64", "dataSlice": {"offset": 0, "length": 0}}]) or {}).get("value") or []
                if len(vals) != len(chunk):
                    raise RuntimeError("getMultipleAccounts returned %d of %d" % (len(vals), len(chunk)))
                exists.update({a: v is not None for a, v in zip(chunk, vals)})
            except Exception as e:  # noqa: BLE001
                for a in chunk:
                    out[a] = self._res(AS.SOLANA, src, "failed", reason=f"{type(e).__name__}: {e}")
        from concurrent.futures import ThreadPoolExecutor

        def sig(a):
            if a in out:
                return
            if exists.get(a):
                out[a] = self._res(AS.SOLANA, src, "in_use", {"account_exists": True})
                return
            last = None
            for wait in (0, 2, 5):                     # public RPC rate limit (HTTP 429): back off and retry; still failing -> unchecked
                if wait:
                    time.sleep(wait * self.backoff)
                try:
                    sigs = self.rpc(SOL_RPC, "getSignaturesForAddress", [a, {"limit": 1}])
                    out[a] = self._res(AS.SOLANA, src, "in_use" if sigs else "unused", {"account_exists": False, "has_signatures": bool(sigs)})
                    return
                except Exception as e:  # noqa: BLE001
                    last = e
                    if "429" not in str(e):
                        break
            out[a] = self._res(AS.SOLANA, src, "failed", reason=f"{type(last).__name__}: {last}")
        with ThreadPoolExecutor(max_workers=3) as ex:
            list(ex.map(sig, addrs))
        return out

    def horizon(self, chain: str, addr: str) -> dict:
        """Stellar / Pi: Horizon accounts endpoint. HTTP 404 = no such account (unused); any other error = failed (unchecked)."""
        import urllib.error
        base = HORIZON[chain][0]
        src = base.split("//")[1].split("/")[0] + " Horizon accounts (404 = account does not exist)"
        try:
            d = self.get(base + addr)
            return self._res(chain, src, "in_use", {"account_exists": True, "sequence": str((d or {}).get("sequence"))})
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return self._res(chain, src, "unused", {"account_exists": False})
            return self._res(chain, src, "failed", reason=f"HTTP {e.code}")
        except Exception as e:  # noqa: BLE001
            return self._res(chain, src, "failed", reason=f"{type(e).__name__}: {e}")

    def check_list(self, items: list) -> dict:
        """items = [{"id", "chain", "address"}] (public). Each address is looked up on ITS OWN chain. Robinhood Chain has no public key-free RPC on file,
        so its addresses are reported as failed (unchecked), never as unused."""
        from concurrent.futures import ThreadPoolExecutor
        sol = [it["address"] for it in items if it["chain"] == AS.SOLANA]
        solres = self.solana_many(sol) if sol else {}

        def one(it):
            c, a = it["chain"], it["address"]
            if c == AS.SOLANA:
                r = dict(solres[a])
            elif c in EVM_RPC:
                r = self.evm(c, a)
            elif c == AS.BITCOIN:
                r = self.bitcoin(a)
            elif c in HORIZON:
                r = self.horizon(c, a)
            else:
                r = self._res(c, "none", "failed", reason=f"no public key-free {c} RPC on file: unchecked")
            r.update(id=it["id"], address=a)
            return r
        with ThreadPoolExecutor(max_workers=6) as ex:
            results = list(ex.map(one, items))
        return summarize(results)


def summarize(results: list) -> dict:
    in_use = [r for r in results if r["status"] == "in_use"]
    failed = [r for r in results if r["status"] == "failed"]
    status = "in_use" if in_use else ("partial" if failed else "all_unused")
    return {"status": status, "results": results, "checked_unused": [r["chain"] for r in results if r["status"] == "unused"],
            "failed_sources": [{"chain": r["chain"], "source": r["source"], "reason": r.get("reason")} for r in failed],
            "in_use": [r["chain"] for r in in_use],
            "scope": "public on-chain lookups of THIS address only (account / history / nonce / code / balance). There is no global registry of every "
                     "generated address: an unused freshly generated address cannot be compared against every wallet on every chain. A failed lookup is "
                     "reported as unchecked, never as unused."}
