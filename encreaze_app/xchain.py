"""t233u: xStocks on every chain + cross-chain paper swaps, deposits and contract deposits, with $USDC as the common denominator. PAPER only.

What is real here (nothing is invented):
  * the xStocks catalog: every tokenized stock the public xStocks API lists (https://api.xstocks.fi/api/v2/public/assets, no key), with its own token
    address on each network it is deployed on (research/t233u/xstocks-catalog.json, rebuilt by research/t233u/build_catalog.py). A stock that is not
    deployed on a chain is "not supported on that chain".
  * other chains of the existing assets: the token addresses the existing registry already had (Solana mints, verified USDC contracts) plus the
    platforms CoinGecko's public coins list gives for each asset (research/t233u/multichain-assets.json). EVM contracts on chains with a public RPC
    were read back on-chain (eth_call symbol()/decimals(), research/t233u/onchain-readback.json).
  * prices: the existing aggregated PriceBook for the existing assets; for the other xStocks the average of the live public sources that answered
    (xStocks price-data, Jupiter Price v3 by Solana mint, Kraken xUSD ticker), after the same data guards (guard.check_reading / guard.consensus).
    No source answering -> "unavailable" and nothing is recorded.

How it executes (paper ledger only; nothing is signed, sent, bridged or sold on-chain):
  * one paper wallet ledger per account. A position is keyed by asset AND chain: the existing key (e.g. "AAPLx", "LINK") is the asset on its default
    chain; any other chain is "SYM@chain" (e.g. "AAPLx@ethereum"). $USDC is ONE balance: it is the common denominator that links every chain.
  * every swap here goes asset -> USDC -> asset at live prices: same chain (A@X -> USDC -> B@X) and cross-chain (A@X -> USDC -> B@Y). Both legs are
    written under the account lock after the balance is checked again, so a balance cannot be spent twice.
  * cross-chain deposit: any listed token on any chain where it has a token address is recorded as received and sold to USDC (the account's USDC balance).
  * contract deposit: the same deposit + sale, then the USDC continues as the program says: protected farm, protected stake, or a $pBOT buy (token rules).
zeropointLuck scores these features (score only, never blocks)."""
from __future__ import annotations

import json
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN

from . import assets as AS
from . import config as C
from . import guard as G

ZEROPOINT_LUCK_MODE = "score"
MODE = "LIVE"
RESEARCH = C.ROOT / "research" / "t233u"
CATALOG_FILE = RESEARCH / "xstocks-catalog.json"
MULTI_FILE = RESEARCH / "multichain-assets.json"
READBACK_FILE = RESEARCH / "onchain-readback.json"
XSTOCKS_API = "https://api.xstocks.fi/api/v2/public"
JUP_PRICE = "https://lite-api.jup.ag/price/v3"
KRAKEN_TICKER = "https://api.kraken.com/0/public/Ticker?asset_class=tokenized_asset"
JUP_MIN_LIQUIDITY_USD = Decimal(10000)   # a Jupiter DEX price from a pool thinner than this is left out (one thin pool read 99 % off the xStocks feed)
UA = {"User-Agent": "encreaze-paper/1.0", "Accept": "application/json"}
USDC = "USDC"
USDC_Q = Decimal("0.000001")
UNITS_Q = Decimal("0.000000001")
PRICE_TTL_S = 60

# supported chains: ENCREAZE's chains + every network the xStocks API deploys on. evm_chain_id: from the xStocks API / eth_chainId read live.
CHAINS = {
    "solana": {"name": "Solana", "family": "solana", "evm_chain_id": None},
    "ethereum": {"name": "Ethereum", "family": "evm", "evm_chain_id": 1},
    "bnb": {"name": "BNB Chain", "family": "evm", "evm_chain_id": 56},
    "arbitrum": {"name": "Arbitrum One", "family": "evm", "evm_chain_id": 42161},
    "optimism": {"name": "Optimism", "family": "evm", "evm_chain_id": 10},
    "mantle": {"name": "Mantle", "family": "evm", "evm_chain_id": 5000},
    "ink": {"name": "Ink", "family": "evm", "evm_chain_id": 57073},
    "hyperevm": {"name": "HyperEVM", "family": "evm", "evm_chain_id": 999},
    "monad": {"name": "Monad", "family": "evm", "evm_chain_id": 143},
    "xlayer": {"name": "X Layer", "family": "evm", "evm_chain_id": 196},
    "cronos": {"name": "Cronos", "family": "evm", "evm_chain_id": 25},
    "robinhood": {"name": "Robinhood Chain", "family": "evm", "evm_chain_id": None},
    "ton": {"name": "TON", "family": "ton", "evm_chain_id": None},
    "tron": {"name": "Tron", "family": "tron", "evm_chain_id": None},
    "bitcoin": {"name": "Bitcoin", "family": "bitcoin", "evm_chain_id": None},
    "stellar": {"name": "Stellar", "family": "stellar", "evm_chain_id": None},
    "pi": {"name": "Pi Network", "family": "pi", "evm_chain_id": None},
}
XSTOCK_KIND = {"solana": "SPL Token-2022 (Scaled UI multiplier)", "ton": "TON jetton (multiplier metadata)", "tron": "TRC-20"}


class XError(Exception):
    """A refusal with an HTTP status and a code; core turns it into a SiteError."""
    def __init__(self, status: int, code: str, message: str, extra: dict | None = None):
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra or {}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _f(x: Decimal) -> str:
    s = format(Decimal(x).normalize(), "f")
    return "0" if s in ("-0", "") else s


def http_json(url: str, timeout: int = 15):
    """GET a public JSON API (no key)."""
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        return json.loads(r.read().decode())


# ---- catalogs (loaded once from the live-built research files) --------------------------------------------------------------------------
_CAT: dict = {}
_LOCK = threading.Lock()


def _load() -> dict:
    """Load the xStocks catalog, the multi-chain registry and the on-chain read-back once."""
    with _LOCK:
        if not _CAT:
            cat = json.loads(CATALOG_FILE.read_text())
            multi = json.loads(MULTI_FILE.read_text())
            rb = json.loads(READBACK_FILE.read_text()) if READBACK_FILE.exists() else {"readback": []}
            _CAT["xmeta"] = {k: cat[k] for k in ("source", "fetched_at", "count")}
            _CAT["x"] = {a["symbol"]: a for a in cat["assets"]}
            _CAT["xkey"] = {a["symbol"].upper(): a["symbol"] for a in cat["assets"]}
            _CAT["multi"] = multi["assets"]
            _CAT["mmeta"] = {k: multi[k] for k in ("source", "fetched_at")}
            _CAT["rb"] = {(r["symbol"], r["chain"]): r for r in rb.get("readback", [])}
    return _CAT


def xstocks() -> dict:
    """symbol -> catalog row for every xStock the public API lists."""
    return _load()["x"]


def resolve(text) -> str | None:
    """'$aaplx' / 'LINK' -> the canonical symbol (existing assets first, then the xStocks catalog); None when unknown."""
    if not isinstance(text, str) or not text.strip():
        return None
    t = text.strip().lstrip("$").upper()
    if t in C.BY_KEY:
        s = C.BY_KEY[t]
        return None if (s == C.PBOT or C.BY_SYMBOL[s].get("category") or C.BY_SYMBOL[s].get("fiat")) else s   # t239u: fiat is not a chain asset
    return _load()["xkey"].get(t)


def is_xstock(sym: str) -> bool:
    """True for every symbol in the xStocks catalog (the 23 earlier Solana xStocks included)."""
    return sym in xstocks()


def default_chain(sym: str) -> str | None:
    """The chain the plain key (e.g. 'LINK', 'AAPLx') means in the existing wallet: the asset's native chain, else Solana for a Solana mint."""
    a = C.BY_SYMBOL.get(sym)
    if not a:
        return None
    nc = a.get("native_chain")
    if nc in CHAINS:
        return nc
    if a.get("mint") or a.get("sol_wrapped"):
        return "solana"
    return None


def key(sym: str, chain: str) -> str:
    """Ledger key of a position: USDC is one balance; the existing key on the default chain; 'SYM@chain' elsewhere."""
    if sym == USDC:
        return USDC
    return sym if (sym in C.BY_SYMBOL and chain == default_chain(sym)) else f"{sym}@{chain}"


def parse_key(k: str) -> tuple:
    """'AAPLx@ethereum' -> ('AAPLx', 'ethereum'); 'LINK' -> ('LINK', default chain)."""
    if "@" in k:
        s, ch = k.split("@", 1)
        return s, ch
    return k, (None if k == USDC else default_chain(k))


def locations(sym: str) -> dict:
    """chain -> {token_address, kind, source, onchain_readback?} for one asset, on supported chains only. Nothing is invented: a chain with no
    token address from a real source is simply absent (= not supported on that chain)."""
    d = _load()
    out = {}
    if sym in d["x"]:
        for ch, addr in d["x"][sym]["deployments"].items():
            if ch in CHAINS:
                r = d["rb"].get((sym, ch))
                out[ch] = {"token_address": addr, "kind": XSTOCK_KIND.get(ch, "ERC-20 (rebasing multiplier)"),
                           "source": "xStocks public API deployments", **({"onchain_readback": {k: r[k] for k in ("status", "symbol", "decimals") if k in r}} if r else {})}
        return out
    if sym not in C.BY_SYMBOL:
        return out
    from .interop import locations as base_locations
    for l in base_locations(sym):
        if l.get("chain") in CHAINS and l.get("token_address"):
            out[l["chain"]] = {"token_address": l["token_address"], "kind": l["kind"], "source": "existing ENCREAZE registry (" + str(l.get("verified") or "native") + ")"}
    m = d["multi"].get(sym) or {}
    for ch, v in (m.get("chains") or {}).items():
        if ch not in CHAINS:
            continue
        if ch in out:
            if str(out[ch]["token_address"]).lower() != str(v["address"]).lower() and out[ch]["token_address"] != "native coin":
                out[ch]["other_listing"] = {"address": v["address"], "source": v["source"], "note": "CoinGecko lists a different token here; the registry's verified one is used"}
            continue
        out[ch] = {"token_address": v["address"], "kind": "token listed on this chain", "source": v["source"],
                   **({"onchain_readback": v["onchain_readback"]} if v.get("onchain_readback") else {})}
    return out


def chains_summary() -> dict:
    """Per supported chain: how many xStocks are deployed there and which existing assets have a token address there."""
    d = _load()
    per = {ch: {"name": c["name"], "family": c["family"], "evm_chain_id": c["evm_chain_id"], "xstocks": 0, "assets": []} for ch, c in CHAINS.items()}
    for a in d["x"].values():
        for ch in a["deployments"]:
            if ch in per:
                per[ch]["xstocks"] += 1
    for a in C.SUPPORTED:
        s = a["symbol"]
        if s == C.PBOT or a.get("category") or a.get("fiat") or is_xstock(s):   # t239u: fiat has no chain
            continue
        for ch in locations(s):
            per[ch]["assets"].append(s)
    return per


def search(q: str = "", chain: str = "", kind: str = "", limit: int = 25, offset: int = 0) -> dict:
    """Catalog search (symbol, name or underlying). kind: 'xstock' | 'asset' | ''. Public catalog data only, no prices."""
    d = _load()
    q = (q or "").strip().lower()[:40]
    limit = max(1, min(int(limit or 25), 100))
    offset = max(0, int(offset or 0))
    rows = []
    if kind in ("", "asset"):
        for a in C.SUPPORTED:
            s = a["symbol"]
            if s == C.PBOT or a.get("category") or a.get("fiat") or is_xstock(s):   # t239u: fiat has no chain
                continue
            locs = locations(s)
            if (not q or q in s.lower() or q in str(a.get("name") or "").lower()) and (not chain or chain in locs):
                rows.append({"symbol": s, "name": a.get("name") or s, "kind": "asset", "chains": sorted(locs)})
    if kind in ("", "xstock"):
        for a in d["x"].values():
            if (not q or q in a["symbol"].lower() or q in a["name"].lower() or q == str(a.get("underlying") or "").lower()) and (not chain or chain in a["deployments"]):
                rows.append({"symbol": a["symbol"], "name": a["name"], "kind": "xstock", "underlying": a.get("underlying"), "exchange": a.get("exchange"),
                             "halted": a["halted"], "operations": a["operations"], "chains": sorted(c for c in a["deployments"] if c in CHAINS)})
    return {"total": len(rows), "offset": offset, "limit": limit, "rows": rows[offset:offset + limit], "catalog": d["xmeta"], "mode": MODE}


# ---- prices for the xStocks that are not in the existing PriceBook ---------------------------------------------------------------------
class XPrice:
    """Live price of one xStock: the average of the public sources that answered and passed the data guards. Never a mock value."""

    def __init__(self, fetch=None, clock=time.time, ttl: int = PRICE_TTL_S):
        self.fetch, self.clock, self.ttl = fetch or http_json, clock, ttl
        self.cache, self.lock = {}, threading.Lock()

    def _readings(self, sym: str, row: dict) -> list:
        out = []
        def one(name, fn):
            try:
                v = fn()
                out.append({"source": name, "status": "ok", "usd": str(v)} if v is not None else {"source": name, "status": "failed", "reason": "no price returned"})
            except Exception as e:  # noqa: BLE001
                out.append({"source": name, "status": "failed", "reason": type(e).__name__})
        if row.get("trading_currency") == "USD":
            one("xStocks price-data (api.xstocks.fi, public)", lambda: self.fetch(f"{XSTOCKS_API}/assets/{urllib.parse.quote(sym)}/price-data").get("quote"))
        mint = row["deployments"].get("solana")
        if mint:
            name = "Jupiter Price API v3 (Solana mint, DEX)"
            try:
                r = (self.fetch(f"{JUP_PRICE}?ids={mint}") or {}).get(mint) or {}
                liq = Decimal(str(r.get("liquidity") or 0))
                if r.get("usdPrice") is None:
                    out.append({"source": name, "status": "failed", "reason": "no DEX price returned"})
                elif liq < JUP_MIN_LIQUIDITY_USD:
                    out.append({"source": name, "status": "rejected", "usd": str(r["usdPrice"]),
                                "reason": "thin liquidity (USD %.2f < USD %s)" % (liq, JUP_MIN_LIQUIDITY_USD)})
                else:
                    out.append({"source": name, "status": "ok", "usd": str(r["usdPrice"])})
            except Exception as e:  # noqa: BLE001
                out.append({"source": name, "status": "failed", "reason": type(e).__name__})
        pair = sym + "USD"
        kname = "Kraken " + pair + " last trade"
        try:
            d = self.fetch(KRAKEN_TICKER + "&pair=" + pair)
            res = list((d.get("result") or {}).values())
            if res:
                out.append({"source": kname, "status": "ok", "usd": str(res[0]["c"][0])})
            else:
                out.append({"source": kname, "status": "failed", "reason": "not listed on Kraken" if d.get("error") else "no price returned"})
        except Exception as e:  # noqa: BLE001
            out.append({"source": kname, "status": "failed", "reason": type(e).__name__})
        return out

    def spot(self, sym: str) -> dict:
        """{status ok, usd, sources_used, sources} or {status unavailable, reason}. Cached PRICE_TTL_S per symbol."""
        row = xstocks().get(sym)
        if not row:
            return {"status": "unavailable", "reason": f"{sym} is not in the xStocks catalog"}
        with self.lock:
            hit = self.cache.get(sym)
            if hit and self.clock() - hit[0] < self.ttl:
                return hit[1]
        raw = self._readings(sym, row)
        checked = [G.check_reading(r) for r in raw]
        kept, rejected, disputed = G.consensus(checked)
        if kept:
            vals = [Decimal(str(r["usd"])) for r in kept]
            a = sum(vals) / len(vals)
            usd = a.quantize(Decimal(1).scaleb(min(-2, a.adjusted() - 8))).normalize()
            res = {"status": "ok", "usd": _f(usd), "source": "average of " + ", ".join(r["source"] for r in kept), "sources_used": len(kept),
                   "sources": checked if not rejected else [r for r in checked if r.get("status") != "ok"] + kept + rejected, "at": _now()}
        else:
            why = disputed or "; ".join(f"{r['source']}: {r.get('reason')}" for r in checked if r.get("status") != "ok") or "no source answered"
            res = {"status": "unavailable", "reason": why, "sources": checked + rejected, "at": _now()}
        with self.lock:
            self.cache[sym] = (self.clock(), res)
        return res


XPRICE = XPrice()


# ---- t234u: the live quote is shown before any trade executes (route, gas, liquidity) -------------------------------------------------------
QUOTE_TTL_S = 90                         # a shown quote can be executed for 90 s, once
QUOTE_TOLERANCE_PCT = Decimal(1)         # if the live re-quote at execution moved more than 1 %, nothing executes and a new quote must be shown
ASSUMED_SWAP_GAS = 150000                # stated assumption for the EVM fee estimate (a typical single DEX swap); the gas PRICE is read live
SOLANA_BASE_FEE_LAMPORTS = 5000          # Solana protocol base fee per signature (priority fees are not estimated)
GAS_RPC = {"ethereum": "https://ethereum-rpc.publicnode.com", "bnb": "https://bsc-rpc.publicnode.com", "arbitrum": "https://arbitrum-one-rpc.publicnode.com",
           "cronos": "https://evm.cronos.org", "optimism": "https://optimism-rpc.publicnode.com", "mantle": "https://mantle-rpc.publicnode.com",
           "ink": "https://rpc-gel.inkonchain.com", "hyperevm": "https://rpc.hyperliquid.xyz/evm", "monad": "https://rpc.monad.xyz", "xlayer": "https://rpc.xlayer.tech"}
NATIVE_COIN = {"ethereum": "ETH", "arbitrum": "ETH", "optimism": "ETH", "ink": "ETH", "bnb": "BNB", "cronos": "CRO", "hyperevm": "HYPE", "solana": "SOL",
               "mantle": None, "monad": None, "xlayer": None, "ton": None, "tron": None, "robinhood": None, "bitcoin": "BTC", "stellar": "XLM", "pi": "PI"}
DEXSCREENER = "https://api.dexscreener.com/tokens/v1"
DS_CHAIN = {"solana": "solana", "ethereum": "ethereum", "bnb": "bsc", "arbitrum": "arbitrum", "optimism": "optimism", "mantle": "mantle", "ink": "ink",
            "hyperevm": "hyperevm", "monad": "monad", "xlayer": "xlayer", "ton": "ton", "tron": "tron", "cronos": "cronos"}


def http_rpc(url: str, method: str, params: list, timeout: int = 10):
    """JSON-RPC POST to a public node (no key)."""
    req = urllib.request.Request(url, data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
                                 headers={**UA, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        d = json.loads(r.read().decode())
    if "error" in d:
        raise RuntimeError("rpc error")
    return d["result"]


def route_text(q: dict) -> str:
    """'solana[AAPLx] => $USDC => bnb[TSLAx]': the source chain and asset, then USDC, then the chosen chain and asset."""
    f, t = q["from"], q["to"]
    return f"{f['chain']}[{f['asset']}] => $USDC" + ("" if t["asset"] == USDC else f" => {t['chain']}[{t['asset']}]")


class MarketChecks:
    """Live gas and liquidity read before a trade is shown. Anything a real source does not give is 'unavailable' (never filled in)."""

    def __init__(self, rpc=None, fetch=None, clock=time.time, ttl: int = 30):
        self.rpc, self.fetch, self.clock, self.ttl = rpc or http_rpc, fetch or http_json, clock, ttl
        self.cache, self.lock = {}, threading.Lock()

    def _cached(self, k, fn):
        with self.lock:
            hit = self.cache.get(k)
            if hit and self.clock() - hit[0] < self.ttl:
                return hit[1]
        v = fn()
        with self.lock:
            self.cache[k] = (self.clock(), v)
        return v

    def gas(self, chain: str, price_of) -> dict:
        """Live network fee for one chain. EVM: eth_gasPrice x ASSUMED_SWAP_GAS (stated). Solana: protocol base fee. Paper mode charges nothing."""
        coin = NATIVE_COIN.get(chain)
        base = {"chain": chain, "chain_name": CHAINS.get(chain, {}).get("name", chain), "native_coin": coin, "charged": "no (paper mode: nothing is broadcast)"}
        def coin_usd():
            if not coin:
                return None
            p = price_of(coin)
            return Decimal(str(p["usd"])) if p.get("status") == "ok" else None
        if chain == "solana":
            sol = SOLANA_BASE_FEE_LAMPORTS / Decimal(10 ** 9)
            u = coin_usd()
            return {**base, "status": "ok", "fee_native": _f(sol), "fee_usd_estimate": None if u is None else _f((sol * u).quantize(Decimal("0.000001"))),
                    "basis": "Solana protocol base fee 5,000 lamports per signature (priority fee not estimated)" + ("" if u is not None else "; SOL price unavailable")}
        if chain not in GAS_RPC:
            return {**base, "status": "unavailable", "reason": f"no public gas source connected for {base['chain_name']}"}
        try:
            wei = int(self._cached(("gas", chain), lambda: self.rpc(GAS_RPC[chain], "eth_gasPrice", [])), 16)
        except Exception as e:  # noqa: BLE001
            return {**base, "status": "unavailable", "reason": f"live gas price read failed ({type(e).__name__})"}
        gwei = Decimal(wei) / Decimal(10 ** 9)
        fee_native = Decimal(wei * ASSUMED_SWAP_GAS) / Decimal(10 ** 18)
        u = coin_usd()
        return {**base, "status": "ok", "gas_price_gwei": _f(gwei.quantize(Decimal("0.000000001"))), "fee_native": _f(fee_native.quantize(Decimal("0.000000000001"))),
                "fee_usd_estimate": None if u is None else _f((fee_native * u).quantize(Decimal("0.000001"))),
                "basis": f"live eth_gasPrice ({GAS_RPC[chain].split('/')[2]}) x {ASSUMED_SWAP_GAS:,} gas (stated assumption for one DEX swap)"
                         + ("" if u is not None else f"; {coin or 'native coin'} USD price unavailable, so no USD fee is shown")}

    def liquidity(self, chain: str, token_address, trade_usd: Decimal) -> dict:
        """DEX liquidity listed for one token on one chain (DexScreener public API). No pool listed is reported as such; a failed read is unavailable."""
        base = {"chain": chain, "token_address": token_address, "source": "DexScreener tokens API (public)"}
        ds = DS_CHAIN.get(chain)
        if not ds or not token_address or token_address == "native coin":
            return {**base, "status": "unavailable", "reason": "no DEX liquidity source for this chain / token"}
        try:
            pairs = self._cached(("liq", chain, token_address), lambda: self.fetch(f"{DEXSCREENER}/{ds}/{token_address}"))
        except Exception as e:  # noqa: BLE001
            return {**base, "status": "unavailable", "reason": f"liquidity read failed ({type(e).__name__})"}
        if not isinstance(pairs, list):
            return {**base, "status": "unavailable", "reason": "unexpected answer"}
        if not pairs:
            return {**base, "status": "none_listed", "liquidity_usd": None, "pairs": 0,
                    "warning": "no DEX pool is listed for this token on this chain: a real trade here may not fill"}
        liq = sum((Decimal(str((p.get("liquidity") or {}).get("usd") or 0)) for p in pairs), Decimal(0))
        top = max(pairs, key=lambda p: (p.get("liquidity") or {}).get("usd") or 0)
        out = {**base, "status": "ok", "liquidity_usd": _f(liq.quantize(Decimal("0.01"))), "pairs": len(pairs), "top_dex": top.get("dexId")}
        if trade_usd and liq < trade_usd * 10:
            out["warning"] = "thin liquidity: listed pool liquidity is less than 10x this trade's value (expect price impact)"
        return out


CHECKS = MarketChecks()


def regular_checks(xc, s: str, to: str, q: dict) -> dict:
    """t236u: the regular (single-chain Solana, Jupiter-quoted) swap gets the same display: its own route, live Solana gas, DEX liquidity of both tokens."""
    def mint(x):
        a = C.BY_SYMBOL.get(x) or {}
        if a.get("mint"):
            return a["mint"]
        if a.get("sol_wrapped"):
            return a["sol_wrapped"]["mint"]
        from pbot_token import config as TC
        return (TC.SOLANA_TOKENS.get(x) or (None,))[0]
    trade = Decimal(0)
    pu = xc.price(s)
    if pu.get("status") == "ok":
        trade = Decimal(q["in_units"]) * Decimal(str(pu["usd"]))
    gas = [xc.ck.gas("solana", lambda coin: xc.price(coin))]
    liq = [{"side": side, "asset": x, **xc.ck.liquidity("solana", mint(x), trade)} for side, x in (("from", s), ("to", to)) if x != USDC]
    warnings = [f"{x['asset']} on solana: {x['warning']}" for x in liq if x.get("warning")]
    warnings += [f"{x['asset']} on solana: liquidity unavailable ({x.get('reason')})" for x in liq if x["status"] == "unavailable"]
    warnings += [f"gas on Solana: unavailable ({g.get('reason')})" for g in gas if g["status"] != "ok"]
    hops = [h for h in (q.get("route") or []) if h]
    return {"route": f"solana[{s}] => solana[{to}]" + (f" (Jupiter: {' > '.join(hops)})" if hops else ""), "gas": gas, "liquidity": liq, "warnings": warnings,
            "price_impact_pct": q.get("price_impact_pct"), "network_fees_usd_estimate": gas[0].get("fee_usd_estimate"),
            "paper_note": "paper mode: no gas is paid and no pool is touched; these live readings are shown so problems are visible before you confirm"}


# ---- execution on the account's paper wallet ------------------------------------------------------------------------------------------
class XChain:
    """Cross-chain paper actions for one Encreaze account (its own wallet ledger and lock)."""

    def __init__(self, app, xprice: XPrice | None = None, checks: MarketChecks | None = None):
        self.app = app
        self.xp = xprice or XPRICE
        self.ck = checks or CHECKS
        self.shown, self.qlock = {}, threading.Lock()      # t234u: quotes shown to this account (id -> what was shown), single use, QUOTE_TTL_S

    # t234u: show the live quote first (route, gas, liquidity); execute only a shown, fresh, unchanged quote
    def _checks(self, q: dict) -> dict:
        """Route + live gas per chain + DEX liquidity per token for a quote. Missing data is 'unavailable', never filled in."""
        trade_usd = Decimal(q["usdc"])
        chains = [q["from"]["chain"]] + ([q["to"]["chain"]] if q["to"]["chain"] != q["from"]["chain"] else [])
        gas = [self.ck.gas(c, lambda coin: self.price(coin)) for c in chains]
        liq = [{"side": side, "asset": q[side]["asset"], **self.ck.liquidity(q[side]["chain"], q[side]["token_address"], trade_usd)}
               for side in ("from", "to") if q[side]["asset"] != USDC]
        warnings = [f"{x['asset']} on {x['chain']}: {x['warning']}" for x in liq if x.get("warning")]
        warnings += [f"{x['asset']} on {x['chain']}: liquidity unavailable ({x.get('reason')})" for x in liq if x["status"] == "unavailable"]
        warnings += [f"gas on {g['chain_name']}: unavailable ({g.get('reason')})" for g in gas if g["status"] != "ok"]
        fees = [g.get("fee_usd_estimate") for g in gas]
        return {"route": route_text(q), "gas": gas, "liquidity": liq, "warnings": warnings,
                "network_fees_usd_estimate": _f(sum(Decimal(f) for f in fees)) if fees and all(fees) else None,
                "paper_note": "paper mode: no gas is paid and no pool is touched; these live readings are shown so problems are visible before you confirm"}

    @staticmethod
    def fees(checks: dict, ghost: bool) -> dict:
        """t236u: the paper fee charged (always 0.00: nothing is broadcast) kept separate from the live network estimate (shown, not charged)."""
        from .ux import GAS_MODEL
        return {"paper_fee_charged_usd": "0.00", "network_fee_usd": checks.get("network_fees_usd_estimate") or "unavailable",
                "network_estimate_usd": checks.get("network_fees_usd_estimate"),
                "network_estimate_note": "live network estimate (unavailable when a real source gives none)",
                "ghost": ("wallet signature of the confirmation, then the signed transaction" if ghost else None),
                "sponsored": GAS_MODEL["sponsored"], "paymaster": GAS_MODEL["paymaster"], "account_abstraction": GAS_MODEL["account_abstraction"]}

    def _remember(self, params: tuple, q: dict) -> str:
        import secrets
        now = time.time()
        qid = "q_" + secrets.token_hex(12)
        with self.qlock:
            for k in [k for k, v in self.shown.items() if now - v["at"] > QUOTE_TTL_S]:
                del self.shown[k]
            while len(self.shown) >= 200:
                self.shown.pop(next(iter(self.shown)))
            self.shown[qid] = {"params": params, "out_units": q.get("out_units"), "usdc": q.get("usdc"), "at": now}
        return qid

    def _take(self, params: tuple, qid) -> dict:
        """The shown quote for exactly these params (single use). Raises when none was shown, it expired, or it was for something else."""
        if not isinstance(qid, str) or not qid:
            raise XError(428, "QUOTE_NOT_SHOWN", "preview the live quote first (route, gas and liquidity are shown before anything executes); nothing recorded")
        with self.qlock:
            sh = self.shown.pop(qid, None)
        if sh is None:
            raise XError(428, "QUOTE_NOT_SHOWN", "that quote was not shown to this account or was already used; preview again; nothing recorded")
        if time.time() - sh["at"] > QUOTE_TTL_S:
            raise XError(409, "QUOTE_EXPIRED", f"the shown quote is older than {QUOTE_TTL_S} s; preview again; nothing recorded")
        if sh["params"] != params:
            raise XError(409, "QUOTE_MISMATCH", "the shown quote was for a different asset, chain or amount; preview again; nothing recorded")
        return sh

    @staticmethod
    def _drift(shown: dict, q: dict, field: str) -> None:
        a, b = Decimal(str(shown[field])), Decimal(str(q[field]))
        dev = abs(b - a) * 100 / a if a else Decimal(0)
        if dev > QUOTE_TOLERANCE_PCT:
            raise XError(409, "QUOTE_CHANGED", f"the live quote moved {dev:.2f}% since it was shown (limit {QUOTE_TOLERANCE_PCT}%); preview the new quote; nothing recorded",
                         {"shown": _f(a), "now": _f(b)})

    # prices
    def price(self, sym: str, chain: str | None = None) -> dict:
        """Live USD price of an asset (the same token on every chain; a Solana-wrapped token is valued at its own wrapped price when that is known)."""
        if sym in C.BY_SYMBOL:
            p = self.app.prices.spot(sym)
            a = C.BY_SYMBOL[sym]
            wp = p.get("solana_wrapped") or {}
            if chain == "solana" and a.get("sol_wrapped") and a.get("native_chain") != "solana" and wp.get("status") == "ok":
                return {**wp, "status": "ok", "usd": wp["usd"], "source": wp.get("source", "Solana-wrapped token price")}
            return p
        return self.xp.spot(sym)

    def _asset(self, text, chain, side: str) -> tuple:
        s = resolve(text)
        if not s:
            raise XError(400, "UNSUPPORTED_ASSET", f"{text!r} is not a listed asset or xStock")
        ch = str(chain or "").strip().lower() or (default_chain(s) or "")
        if ch not in CHAINS:
            raise XError(400, "UNSUPPORTED_CHAIN", f"chain must be one of {sorted(CHAINS)}")
        if s == USDC:                       # USDC is the one hub balance that links the chains: its swap leg needs no token address on the chain
            return s, ch, {"token_address": (locations(USDC).get(ch) or {}).get("token_address")}
        locs = locations(s)
        if ch not in locs:
            raise XError(422, "NOT_ON_CHAIN", f"{s} is not supported on {CHAINS[ch]['name']}: no token address from a real source"
                         f" (listed on: {', '.join(sorted(locs)) or 'none'})", {"listed_on": sorted(locs)})
        row = xstocks().get(s)
        if row and row["halted"]:
            raise XError(422, "TRADING_HALTED", f"{s}: xStocks reports trading halted; nothing recorded")
        if row and side == "buy" and "Issuance" not in row["operations"]:
            raise XError(422, "NOT_ISSUABLE", f"{s}: xStocks allows only {row['operations']} (no new issuance); it can be sold, not bought")
        return s, ch, locs[ch]

    def quote(self, from_asset, from_chain, to_asset, to_chain, units: Decimal) -> dict:
        """Live quote: asset -> USDC -> asset at the live aggregated prices. Raises XError when a price is unavailable (nothing is filled in)."""
        s, sc, sl = self._asset(from_asset, from_chain, "sell")
        t, tc, tl = self._asset(to_asset, to_chain, "buy") if to_asset is not None else (USDC, sc, None)
        if key(s, sc) == key(t, tc):
            raise XError(400, "BAD_REQUEST", "choose a different asset or chain")
        pu = self.app.prices.spot(USDC)
        if pu.get("status") != "ok":
            raise XError(422, "PRICE_UNAVAILABLE", "live USDC price unavailable: nothing recorded", {"price_status": {"status": pu.get("status"), "reason": pu.get("reason")}})
        u = Decimal(str(pu["usd"]))
        legs = []
        if s == USDC:
            usdc = units
        else:
            p = self.price(s, sc)
            if p.get("status") != "ok":
                raise XError(422, "PRICE_UNAVAILABLE", f"live price for {s} unavailable: nothing recorded", {"price_status": {"status": p.get("status"), "reason": p.get("reason")}})
            pin = Decimal(str(p["usd"]))
            usdc = (units * pin / u).quantize(USDC_Q, rounding=ROUND_DOWN)
            legs.append({"leg": 1, "sell": key(s, sc), "units": _f(units), "for": USDC, "usdc": _f(usdc), "price_usd": _f(pin), "price_source": p.get("source"),
                         "sources_used": p.get("sources_used")})
        if usdc <= 0:
            raise XError(422, "TOO_SMALL", "amount is worth less than 0.000001 USDC at the live price")
        out = usdc
        if t != USDC:
            p2 = self.price(t, tc)
            if p2.get("status") != "ok":
                raise XError(422, "PRICE_UNAVAILABLE", f"live price for {t} unavailable: nothing recorded", {"price_status": {"status": p2.get("status"), "reason": p2.get("reason")}})
            pout = Decimal(str(p2["usd"]))
            out = (usdc * u / pout).quantize(UNITS_Q, rounding=ROUND_DOWN)
            if out <= 0:
                raise XError(422, "TOO_SMALL", "amount buys less than 0.000000001 of the target at the live price")
            legs.append({"leg": len(legs) + 1, "sell": USDC, "usdc": _f(usdc), "buy": key(t, tc), "units": _f(out), "price_usd": _f(pout), "price_source": p2.get("source"),
                         "sources_used": p2.get("sources_used")})
        return {"status": "quoted", "from": {"asset": s, "chain": sc, "key": key(s, sc), "token_address": sl["token_address"]},
                "to": {"asset": t, "chain": tc, "key": key(t, tc), "token_address": (tl or {}).get("token_address")},
                "in_units": _f(units), "usdc": _f(usdc), "out_units": _f(out), "usdc_price_usd": _f(u), "legs": legs, "cross_chain": sc != tc,
                "common_denominator": USDC, "at": _now(),
                "basis": "paper execution at live aggregated prices (asset -> USDC -> asset). No bridge, DEX fee or slippage is modelled (none is invented); "
                         "nothing is signed, sent, bridged or sold on-chain."}

    def swap(self, body: dict) -> dict:
        """Paper swap on one chain or across chains, always through USDC."""
        from .core import dec
        units = dec(body.get("units"), "units")
        dry = bool(body.get("dry_run"))
        if not dry and not body.get("quote_id"):
            self._take((), None)                                     # t234u: raises QUOTE_NOT_SHOWN before any live call
        q = self.quote(body.get("from_asset") or body.get("asset"), body.get("from_chain") or body.get("chain"), body.get("to_asset"),
                       body.get("to_chain") or body.get("from_chain") or body.get("chain"), units)
        fk, tk = q["from"]["key"], q["to"]["key"]
        params = ("swap", fk, tk, _f(units))
        with self.app.lock:
            self.app._wallet(self.app.wallet.require, fk, units)
        if dry:
            ck = self._checks(q)
            return {"recorded": False, "dry_run": True, "route": route_text(q), "quote": q, "checks": ck, "fees": self.fees(ck, True),
                    "ghost": {"ghostSign": {"function": "cross_chain_swap", "amount": _f(units), "asset": fk, "signature_kind": "browser wallet signature"},
                              "ghostTransfer": {"legs": len(q["legs"]), "settlement": "on-chain swap legs"}},
                    "quote_id": self._remember(params, q),
                    "expires_in_s": QUOTE_TTL_S, "next": f"record with this quote_id within {QUOTE_TTL_S} s to execute (paper)", "mode": MODE}
        shown = self._take(params, body.get("quote_id"))
        self._drift(shown, q, "out_units")
        from . import live_actions as LA
        if q.get("cross_chain") and not LA.is_mock():
            raise XError(422, "BRIDGE_NOT_CONNECTED",
                         "cross-chain settlement needs a live bridge; none is connected. Same-chain swaps execute on-chain.")
        chain = str(q["from"]["chain"])
        if not LA.is_mock() and chain != "solana":
            raise XError(503, "NOT_CONFIGURED", f"live DEX swaps on {chain} need a configured router; none is available")
        from_addr = LA.from_address_for(self.app, "solana" if chain == "solana" else chain) or self.app.sol_address()
        if not LA.is_mock():
            built = LA.build_unsigned_swap(chain="solana", input_asset=str(fk).split("@")[0], output_asset=str(tk).split("@")[0],
                                           amount=_f(units), from_address=from_addr or "", slippage_bps=int(body.get("slippage_bps") or 50))
            if not body.get("signed_tx"):
                iid = LA.store_intent({"kind": "xchain_swap", "account": self.app.account, "quote": q, "fk": fk, "tk": tk,
                                       "units": _f(units), "chain": chain, "unsigned_tx_b64": built["unsigned_tx_b64"]})
                return {"recorded": False, "status": "awaiting_signature", "intent_id": iid, "unsigned_tx_b64": built["unsigned_tx_b64"],
                        "quote": q, "confirmation": LA.confirmation(action="swap", asset=fk, amount=_f(units), destination=tk,
                                                                   fees=self.fees(self._checks(q), False), chain=chain, from_address=from_addr),
                        "mode": MODE}
            LA.require_armed("solana")
            broadcast = LA.broadcast_signed(chain="solana", signed_tx=str(body["signed_tx"]), intent={"intent_id": body.get("intent_id") or "x", "kind": "swap",
                                            "asset": str(fk).split("@")[0], "output_asset": str(tk).split("@")[0], "notional_usd": 1, "slippage_bps": 50},
                                            actor=self.app.account or "owner")
        else:
            broadcast = {"signature": "mock-xchain-" + str(body.get("quote_id") or "swap"), "hash": "mock-xchain",
                         "explorer": LA.explorer_url(chain if chain in LA.EXPLORERS else "solana", "mock-xchain"), "confirmed": True}
        from .ux import GHOST, GHOST_TRANSFER
        ref = {"route": route_text(q), "quote_id": body.get("quote_id"), "signature": broadcast["signature"]}
        with self.app.lock:
            recs = self._legs(fk, units, tk, q, signature=broadcast["signature"], explorer=broadcast["explorer"], chain=chain)
            gs = GHOST.record_internal(self.app, "cross_chain_swap", _f(units), fk, ref)
            legs = ([(fk, _f(units), USDC, q["usdc"])] if fk != USDC else []) + ([(USDC, q["usdc"], tk, q["out_units"])] if tk != USDC else [])
            gt = GHOST_TRANSFER.record(self.app, legs, {**ref, "ghostsign_seq": gs["seq"]})
        return {"recorded": True, "seqs": [r["seq"] for r in recs], "in_asset": fk, "in_units": q["in_units"], "out_asset": tk, "out_units": q["out_units"],
                "usdc_leg": q["usdc"], "cross_chain": q["cross_chain"], "route": route_text(q), "quote": q, "shown_quote_id": body.get("quote_id"),
                "ghost_sign": gs, "ghost_transfer": gt, "fees": self.fees(self._checks(q), False),
                "sent": True, "signed": True, "onchain": True, "signature": broadcast["signature"], "hash": broadcast.get("hash"),
                "explorer": broadcast["explorer"], "mode": MODE, "path": "live swap through USDC (common denominator)"}

    def _legs(self, fk: str, units: Decimal, tk: str, q: dict, signature: str = "", explorer: str = "", chain: str = "solana") -> list:
        """Write the legs under the caller's lock: from -> USDC, then USDC -> to (each re-checks the balance)."""
        W = self.app.wallet
        usdc, recs = Decimal(q["usdc"]), []
        ref = {k: q[k] for k in ("from", "to", "usdc_price_usd", "cross_chain", "common_denominator", "at", "basis")}
        if fk != USDC:
            recs.append(self.app._wallet(W.swap, fk, units, USDC, usdc, {**ref, "leg": q["legs"][0], "source": "live aggregated price (xchain)"},
                                         signature=signature, explorer=explorer, chain=chain))
        if tk != USDC:
            recs.append(self.app._wallet(W.swap, USDC, usdc, tk, Decimal(q["out_units"]), {**ref, "leg": q["legs"][-1], "source": "live aggregated price (xchain)"},
                                         signature=signature, explorer=explorer, chain=chain))
        return recs

    def deposit(self, body: dict, _then: str | None = None) -> dict:
        """Cross-chain deposit: any listed token on a chain where it has a token address is recorded as received there and sold to USDC (paper)."""
        from .core import dec, free_text
        units = dec(body.get("units"), "units")
        s = resolve(body.get("asset"))
        if not s:
            raise XError(400, "UNSUPPORTED_ASSET", f"{body.get('asset')!r} is not a listed asset or xStock")
        ch = str(body.get("chain") or "").strip().lower()
        if s == USDC:
            locs = locations(USDC)
            if ch not in locs:
                raise XError(422, "NOT_ON_CHAIN", f"USDC has no token address on {ch or '?'} from a real source (listed on: {', '.join(sorted(locs))})")
            q = {"status": "no sale needed", "usdc": _f(units), "from": {"asset": USDC, "chain": ch, "key": USDC, "token_address": locs[ch]["token_address"]}, "legs": []}
        else:
            if not body.get("dry_run") and not body.get("quote_id"):
                self._take((), None)                                 # t234u: the sale to USDC is a trade: its live quote must be shown first
            q = self.quote(s, ch, None, None, units)
        fk = q["from"]["key"]
        params = (str(body.get("_kind") or "deposit"), fk, _f(units))
        own = self.app.own_address(ch) if getattr(self.app, "personal", None) else None
        note = free_text(body.get("note"), 200, "note")
        view = {"asset": s, "chain": ch, "units": _f(units), "deposit_key": fk, "token_address": q["from"]["token_address"], "usdc_credited": q["usdc"],
                "deposit_address": own, "deposit_address_note": "this account's own address on this chain" if own else
                "no ENCREAZE address is generated for this chain (none is invented): a real deposit here could not reach this account; paper entry only",
                "quote": q, "onchain": False, "sent": False, "mode": MODE}
        if s != USDC:
            view["route"] = route_text(q)
        if body.get("dry_run"):
            extra = {"checks": self._checks(q), "quote_id": self._remember(params, q), "expires_in_s": QUOTE_TTL_S} if s != USDC else {}
            return {"recorded": False, "dry_run": True, **view, **extra, "onchain": True,
                    "next": "send the token to the deposit address, then confirm with the transaction hash"}
        tx_hash = str(body.get("tx_hash") or body.get("signature") or "").strip()
        from . import live_actions as LA
        if not tx_hash and LA.is_mock():
            tx_hash = "mock-deposit-" + fk + "-" + _f(units)
        if not tx_hash:
            raise XError(400, "TX_HASH_REQUIRED", "paste the transaction hash of the deposit")
        found = LA.lookup_deposit(chain=ch if ch in LA.EXPLORERS else "solana", address=own or "", tx_hash=tx_hash, asset=s)
        with self.app.lock:
            rec = self.app.wallet.receive(fk, units, ("cross-chain deposit on " + ch + (": " + note if note else "")), to_address=own,
                                          signature=found["signature"], explorer=found["explorer"], chain=ch)
            recs = [rec] + (self._legs(fk, units, USDC, q, signature=found["signature"], explorer=found["explorer"], chain=ch) if s != USDC else [])
            bal = self.app.wallet.balances().get(USDC, Decimal(0))
        return {"recorded": True, "seqs": [r["seq"] for r in recs], **view, "usdc_balance_after": _f(bal), "onchain": True,
                "signature": found["signature"], "explorer": found["explorer"], "mode": C.MODE}

    def contract_deposit(self, body: dict) -> dict:
        """Contract deposit: any asset -> deposit + sale to USDC -> continue as programmed: 'farm', 'stake' or 'pbot' (a $pBOT buy under the token rules)."""
        from .core import SiteError
        prog = str(body.get("program") or "").strip().lower()
        if prog not in ("farm", "stake", "pbot"):
            raise XError(400, "BAD_REQUEST", "program must be farm, stake or pbot")
        if body.get("dry_run"):
            d = self.deposit({**body, "dry_run": True, "_kind": "contract:" + prog})
            return {**d, "program": prog, "then": f"{d['usdc_credited']} USDC would go into {self._label(prog)} (that step's own checks run when recorded)"}
        # the live quote is fetched outside the account lock (deposit() locks only to write); the program step takes the lock itself
        d = self.deposit({**{k: v for k, v in body.items() if k not in ("program", "backing", "principal_protection", "_kind")}, "_kind": "contract:" + prog})
        usdc = d["usdc_credited"]
        with self.app.lock:
            try:
                if prog in ("farm", "stake"):
                    nxt = self.app.farm_deposit(prog, {"asset": USDC, "units": usdc, "backing": body.get("backing")})
                else:
                    nxt = self.app.swap({"source": "wallet:USDC", "to": C.PBOT, "units": usdc, "principal_protection": body.get("principal_protection", True),
                                         "backing": body.get("backing")})
                cont = {"continued": True, "program": prog, "program_result": nxt}
            except SiteError as e:
                cont = {"continued": False, "program": prog, "program_refused": {"code": e.code, "message": e.message},
                        "note": f"the deposit was recorded and sold to USDC; {self._label(prog)} refused it, so the {usdc} USDC stays in your USDC balance"}
        return {**d, **cont, "contract": "cross-chain contract deposit (any asset -> USDC -> " + self._label(prog) + ")", "zeropoint_luck_mode": ZEROPOINT_LUCK_MODE}

    @staticmethod
    def _label(prog: str) -> str:
        return {"farm": "protected farm", "stake": "protected stake", "pbot": "a $pBOT buy"}[prog]

    def positions(self, balances: dict | None = None, px: dict | None = None) -> dict:
        """Positions held on a chain other than the asset's default chain ('SYM@chain'), valued at live prices; unpriced ones are listed, not counted."""
        b = balances if balances is not None else self.app.wallet.balances()
        rows, total, missing = [], Decimal(0), []
        for k, units in sorted(b.items()):
            if "@" not in k or not units:
                continue
            s, ch = parse_key(k)
            p = (px or {}).get(s) if (px and s in C.BY_SYMBOL and not (ch == "solana" and (C.BY_SYMBOL[s].get("sol_wrapped")))) else None
            p = p or self.price(s, ch)
            usd = (units * Decimal(str(p["usd"]))) if p.get("status") == "ok" else None
            if usd is None:
                missing.append({"key": k, "units": _f(units), "reason": p.get("reason", "price unavailable")})
            else:
                total += usd
            rows.append({"key": k, "asset": s, "chain": ch, "chain_name": CHAINS.get(ch, {}).get("name", ch), "units": _f(units),
                         "usd": None if usd is None else str(usd.quantize(Decimal("0.01"))), "price": {k2: p.get(k2) for k2 in ("status", "usd", "source", "sources_used", "reason")}})
        return {"positions": rows, "total_usd": str(total.quantize(Decimal("0.01"))), "unpriced": missing, "mode": MODE}


def asset_view(sym_text: str, xc: XChain | None = None) -> dict:
    """Catalog row + every chain it is on + (when an account is given) its live price."""
    s = resolve(sym_text)
    if not s:
        raise XError(404, "UNSUPPORTED_ASSET", f"{sym_text!r} is not a listed asset or xStock")
    row = xstocks().get(s)
    locs = locations(s)
    out = {"symbol": s, "kind": "xstock" if row else "asset", "name": (row or {}).get("name") or C.BY_SYMBOL.get(s, {}).get("name") or s,
           "chains": [{"chain": ch, "chain_name": CHAINS[ch]["name"], **v, "position_key": key(s, ch)} for ch, v in sorted(locs.items())],
           "not_on": sorted(c for c in CHAINS if c not in locs), "mode": MODE}
    if row:
        out.update(underlying=row.get("underlying"), isin=row.get("isin"), exchange=row.get("exchange"), halted=row["halted"], operations=row["operations"])
    if xc is not None:
        out["price"] = xc.price(s)
    return out
