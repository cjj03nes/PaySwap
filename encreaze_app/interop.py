"""InstilledInteroperability (owner request t198u) - PAPER model.

What it does (nothing is signed, sent, bridged, deployed or ordered; every record says onchain=false):
  * chain registry: bitcoin, ethereum, BNB Chain, Cronos, Pi Network, Stellar, Arbitrum, Robinhood Chain, Solana, TON, ... + the Chainlink Runtime
    Environment as the interoperability / oracle ROUTING LAYER (no live CRE connection exists here).
  * asset locations ('decipher' multi-chain assets): which token address an asset has on which chain (e.g. USDC on Ethereum, BNB Chain, Solana,
    Cronos, Stellar, Arbitrum: contract / issuer addresses read back on-chain or from the issuer's own stellar.toml).
  * deposit routing: a deposit (chain, asset) is routed to the asset's correct token address on that chain, or 'bounced': returned to sender, or
    swapped to USDC at the live marketPrice and routed to USDC's correct address. Destination wallet = a receive address on file for that chain
    (only Solana is on file) or the logged-in user's connected PUBLIC address for that chain. No address is invented.
  * universal principal protection: any asset with a live marketPrice can be quoted under the existing protection rules (t185u settlement,
    $20 enable fee to reserves, backings USDY / USYC / OUSG / USDC). The settlement splits are the existing ones, unchanged.
  * price aggregation: public, key-free tickers / quotes / oracle reads are queried live; marketPrice = average of the sources that responded.
    Sources that need keys/accounts or did not respond are listed as not connected / failed, never simulated.
Design reference only: the pasted QuantumInstilledInteroperability contract (its mocked prices and mocked market cap / supply are NOT used)."""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from . import assets as A
from . import config as C
from .prices import _f, avg, dnum, http_json

UA = {"User-Agent": "encreaze-paper/1 (local dashboard)", "Accept": "application/json", "Content-Type": "application/json"}


def http_post_json(url: str, body: dict, timeout: int = 12):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------------------------------------------------------------------
# chains
CHAINS = [
    {"id": A.SOLANA, "name": "Solana", "family": "solana", "receive_on_file": C.RECEIVE_ADDRESS,
     "wallets": ["Phantom / Solflare / Brave (window.solana)"], "address_format": "base58, 32 bytes"},
    {"id": A.BITCOIN, "name": "Bitcoin", "family": "bitcoin", "receive_on_file": None, "wallets": ["UniSat (window.unisat)", "Xverse"],
     "address_format": "bech32 bc1… / base58check 1… 3…"},
    {"id": A.ETHEREUM, "name": "Ethereum", "family": "evm", "evm_chain_id": 1, "receive_on_file": None, "wallets": ["MetaMask / Brave / Zerion (window.ethereum)"],
     "address_format": "0x + 40 hex"},
    {"id": A.BNB, "name": "BNB Chain (Binance)", "family": "evm", "evm_chain_id": 56, "receive_on_file": None, "wallets": ["MetaMask / Brave / Zerion (window.ethereum)"],
     "address_format": "0x + 40 hex"},
    {"id": A.CRONOS, "name": "Cronos", "family": "evm", "evm_chain_id": 25, "receive_on_file": None, "wallets": ["MetaMask / Brave / Zerion (window.ethereum)"],
     "address_format": "0x + 40 hex"},
    {"id": A.ARBITRUM, "name": "Arbitrum One", "family": "evm", "evm_chain_id": 42161, "receive_on_file": None, "wallets": ["MetaMask / Brave / Zerion (window.ethereum)"],
     "address_format": "0x + 40 hex"},
    {"id": A.ROBINHOOD, "name": "Robinhood Chain", "family": "evm", "evm_chain_id": None, "receive_on_file": None, "wallets": ["EVM browser wallet (window.ethereum)"],
     "address_format": "0x + 40 hex", "note": "Robinhood Chain is an EVM chain (Arbitrum Orbit); its chain id is not on file here, so the wallet is recorded by address only"},
    {"id": A.STELLAR, "name": "Stellar Network", "family": "stellar", "receive_on_file": None, "wallets": ["Freighter (enter its public G… address)"],
     "address_format": "G… strkey (56 chars, CRC16 checked)"},
    {"id": A.PI, "name": "Pi Network", "family": "pi", "receive_on_file": None, "wallets": ["Pi Browser (window.Pi SDK)"],
     "address_format": "G… strkey (Pi uses the Stellar address format)"},
    {"id": A.TON, "name": "TON", "family": "ton", "receive_on_file": None, "wallets": [], "address_format": "not validated here", "connect": False},
    {"id": "chainlink-cre", "name": "Chainlink Runtime Environment (CRE)", "family": "layer", "receive_on_file": None, "wallets": [], "connect": False,
     "note": "an interoperability / oracle ROUTING LAYER, not a chain with its own wallet: CRE workflows run against EVM chains. No live CRE workflow is connected "
             "(that needs the CRE CLI and an account; nothing is deployed). Chainlink Data Feeds are read live on Ethereum through a public RPC."},
]
CHAIN_BY_ID = {c["id"]: c for c in CHAINS}
CONNECTABLE = [c["id"] for c in CHAINS if c.get("connect", True)]
EVM = {c["id"] for c in CHAINS if c["family"] == "evm"}

# ---------------------------------------------------------------------------------------------------------------------------------------
# address checks (public addresses only)
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def b58decode(s: str) -> bytes | None:
    n = 0
    for ch in s:
        if ch not in B58:
            return None
        n = n * 58 + B58.index(ch)
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    return b"\x00" * (len(s) - len(s.lstrip("1"))) + raw


def _bech32_polymod(values):
    gen = [0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3]
    chk = 1
    for v in values:
        b = chk >> 25
        chk = (chk & 0x1FFFFFF) << 5 ^ v
        for i in range(5):
            chk ^= gen[i] if ((b >> i) & 1) else 0
    return chk


def bech32_ok(addr: str) -> bool:
    a = addr.lower()
    if addr != a and addr != addr.upper():
        return False
    if "1" not in a:
        return False
    hrp, data = a.rsplit("1", 1)
    cs = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
    if hrp != "bc" or len(data) < 6 or any(c not in cs for c in data):
        return False
    vals = [cs.index(c) for c in data]
    pm = _bech32_polymod([ord(x) >> 5 for x in hrp] + [0] + [ord(x) & 31 for x in hrp] + vals)
    return pm in (1, 0x2BC830A3)            # bech32 (v0) / bech32m (v1+)


def base58check_ok(addr: str, versions: tuple) -> bool:
    raw = b58decode(addr)
    if not raw or len(raw) != 25 or raw[0] not in versions:
        return False
    return hashlib.sha256(hashlib.sha256(raw[:-4]).digest()).digest()[:4] == raw[-4:]


def _crc16_xmodem(data: bytes) -> int:
    crc = 0
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def strkey_ok(addr: str, prefix: str = "G") -> bool:
    import base64
    if len(addr) != 56 or not addr.startswith(prefix) or not re.fullmatch(r"[A-Z2-7]{56}", addr):
        return False
    raw = base64.b32decode(addr)
    if len(raw) != 35:
        return False
    return _crc16_xmodem(raw[:-2]) == int.from_bytes(raw[-2:], "little")


def solana_ok(addr: str) -> bool:
    raw = b58decode(addr) if 32 <= len(addr) <= 44 else None
    return bool(raw) and len(raw) == 32


SECRET_WORDS = re.compile(r"^[a-z]{3,8}$")


def _in_range(d: Decimal) -> bool:
    """t202u: bounds huge exponents so a value like 1e999999999 cannot expand into a giant string / integer."""
    return -24 <= d.adjusted() <= 24 and len(d.as_tuple().digits) <= 60


SECRET_SPLIT = re.compile(r"[\s,;:=\"'`()\[\]{}<>|/\\]+")


def looks_secret(text: str) -> str | None:
    """Return why the input looks like a seed phrase or private key (it is then refused and never stored, logged, or echoed).
    t230u: the whole value is checked first; then every token of it (split on spaces and punctuation), so a key inside a sentence, after a label
    ("key: ..."), in quotes, or a phrase separated by commas is refused too. (128 hex characters are NOT refused:
    a 64-byte ed25519 signature, which the wallet ownership proof must send, looks exactly like a 64-byte secret in hex.)"""
    t = (text or "").strip()
    why = _looks_secret_whole(t)
    if why:
        return why
    toks = [x for x in SECRET_SPLIT.split(t) if x]
    if toks and toks != [t]:
        if len(toks) >= 12 and sum(bool(SECRET_WORDS.match(w.lower())) for w in toks) >= 12:
            return "looks like a seed / recovery phrase"
        for x in toks:
            why = _looks_secret_whole(x, whole=False)
            if why:
                return why
    return None


def _looks_secret_whole(t: str, whole: bool = True) -> str | None:
    words = t.split()
    if len(words) >= 12 and sum(bool(SECRET_WORDS.match(w.lower())) for w in words) >= 12:
        return "looks like a seed / recovery phrase"
    if re.fullmatch(r"(0x)?[0-9a-fA-F]{64}", t):
        return "looks like a 32-byte private key (64 hex characters)"
    if whole and t.startswith("[") and t.count(",") >= 31:
        return "looks like a keypair byte array"
    if re.fullmatch(r"S[A-Z2-7]{55}", t):
        return "looks like a Stellar / Pi secret seed (S…)"
    raw = b58decode(t) if 80 <= len(t) <= 90 else None
    if raw and len(raw) == 64:
        return "looks like a Solana secret key (64 bytes base58)"
    if len(t) in (51, 52) and t[0] in "5KLc" and b58decode(t) and len(b58decode(t)) in (37, 38) and b58decode(t)[0] in (0x80, 0xEF):
        return "looks like a Bitcoin WIF private key"
    if t.lower().startswith(("xprv", "yprv", "zprv", "tprv")):
        return "looks like an extended private key"
    return None


def check_address(chain: str, addr: str) -> tuple[bool, str]:
    c = CHAIN_BY_ID.get(chain)
    if not c or not c.get("connect", True):
        return False, f"{chain}: no wallet connection for this chain"
    a = (addr or "").strip()
    fam = c["family"]
    if fam == "solana":
        return solana_ok(a), "Solana base58 32-byte public key"
    if fam == "evm":
        return bool(re.fullmatch(r"0x[0-9a-fA-F]{40}", a)), "EVM 0x address (format checked; EIP-55 checksum not verified here)"
    if fam == "bitcoin":
        if a.lower().startswith("bc1"):
            return bech32_ok(a), "Bitcoin bech32/bech32m (checksum verified)"
        return base58check_ok(a, (0x00, 0x05)), "Bitcoin base58check P2PKH/P2SH (checksum verified)"
    if fam in ("stellar", "pi"):
        return strkey_ok(a, "G"), "Stellar-format G… public key (CRC16 verified)"
    return False, "unsupported"


# ---------------------------------------------------------------------------------------------------------------------------------------
# multi-chain asset locations
def locations(sym: str) -> list:
    a = C.BY_SYMBOL[sym]
    out = []
    if sym == "USDC":
        for ch, v in A.USDC_CHAINS.items():
            addr = v["address"] or (a["mint"] if ch == A.SOLANA else None)
            out.append({"chain": ch, "token_address": addr, "decimals": v["decimals"], "kind": "native issuance (Circle)" if ch != A.BNB else "Binance-Peg USDC",
                        "verified": v["verified"]})
        return out
    if a.get("category"):
        return []
    if sym == C.PBOT:
        return [{"chain": A.SOLANA, "token_address": None, "kind": "not launched (paper lots only)", "verified": None}]
    if a.get("mint"):
        out.append({"chain": A.SOLANA, "token_address": a["mint"], "decimals": a.get("decimals"), "kind": "SPL token" + (" (mint UNVERIFIED)" if a.get("mint_verified") is False else ""),
                    "verified": a.get("verification") or "existing registry / Solana RPC + Jupiter (research/solana-mints-verification.json)"})
        if a.get("ethereum"):
            out.append({"chain": A.ETHEREUM, "token_address": a["ethereum"], "kind": "ERC-20 (existing backing registry)", "verified": "existing pbot-api backing registry"})
    else:
        native_coin = sym in ("BTC", "ETH", "BNB", "XLM", "CRO", "PI", "GRAM", "XMR", "HYPE", "BCH", "ETC", "ZEC")
        out.append({"chain": a["native_chain"], "token_address": "native coin" if native_coin else None, "kind": "native coin" if native_coin else "token on its native chain",
                    "verified": None if native_coin else "contract address not on file (not invented)"})
        if a.get("sol_wrapped"):
            w = a["sol_wrapped"]
            out.append({"chain": A.SOLANA, "token_address": w["mint"], "decimals": w["decimals"], "kind": f"wrapped / bridged SPL: {w['name']}",
                        "verified": "Solana RPC mint exists + Jupiter verified token list (research/solana-mints-verification.json)"})
    return out


# ---------------------------------------------------------------------------------------------------------------------------------------
# venues (price aggregation)
CHAINLINK_FEEDS = {"BTC": "0xF4030086522a5bEEa4988F8cA5B36dbC97BeE88c", "ETH": "0x5f4eC3Df9cbd43714FE2740f5E3616155c5b8419"}   # Ethereum mainnet, 8 decimals
ETH_RPC = "https://ethereum-rpc.publicnode.com"
STELLAR_USDC_ISSUER = A.USDC_CHAINS[A.STELLAR]["address"].split(":")[1]
KRAKEN = {"BTC": "XBT"}

NOT_CONNECTED = [
    {"venue": "Uniswap", "kind": "DEX", "status": "not connected", "reason": "the Uniswap trading API needs an API key (unauthenticated call returned HTTP 409)"},
    {"venue": "Zerion", "kind": "portfolio / swap API", "status": "not connected", "reason": "the Zerion API needs a paid API key (HTTP 402)"},
    {"venue": "pump.fun", "kind": "launchpad / AMM", "status": "not connected (direct)", "reason": "pump.fun's frontend API returned 404/530 to this computer; pump.fun tokens are priced through Jupiter (which routes pump.fun pools) and GeckoTerminal"},
    {"venue": "MetaMask", "kind": "wallet swaps", "status": "not connected", "reason": "MetaMask swap quotes run inside the extension; no key-free public quote API is used"},
    {"venue": "Pyth (Hermes)", "kind": "oracle", "status": "not connected", "reason": "hermes.pyth.network returned HTTP 401 (key now required)"},
    {"venue": "VVS Finance", "kind": "Cronos DEX", "status": "not used", "reason": "the public pairs feed (api.vvs.finance/info/api/pairs) is reachable but its price field is not a decimal-adjusted USD price (WCRO/USDT read 1.99e11), so it is not used"},
    {"venue": "ult", "kind": "unknown", "status": "unresolved", "reason": "no live source identifies 'ult' as an exchange or market; not guessed"},
]


class Interop:
    def __init__(self, prices, fetch=http_json, post=http_post_json, ledger=None, clock=time.time, ttl: int = 30):
        self.prices, self.fetch, self.post, self.ledger, self.clock, self.ttl = prices, fetch, post, ledger, clock, ttl
        self._cache: dict = {}
        self._lock = threading.Lock()

    # ---- venue adapters: each returns {"venue", "kind", "status", "usd"?, "pair"?, "reason"?} -----------------------------------------
    def _usdt(self):
        p = self.prices.spot("USDT")
        return dnum(p["usd"]) if p.get("status") == "ok" else None

    def _q(self, venue, kind, fn):
        t = time.time()
        try:
            r = fn()
        except Exception as e:  # noqa: BLE001
            msg = f"{type(e).__name__}: {e}"
            st = "not connected" if any(x in msg for x in ("451", "401", "402", "403")) else "not listed" if "HTTP Error 400" in msg or "HTTP Error 404" in msg else "failed"
            return {"venue": venue, "kind": kind, "status": st, "reason": msg[:160], "ms": int((time.time() - t) * 1000)}
        if r is None:
            return {"venue": venue, "kind": kind, "status": "not listed", "reason": "no market for this asset on this venue", "ms": int((time.time() - t) * 1000)}
        r.update(venue=venue, kind=kind, ms=int((time.time() - t) * 1000))
        r.setdefault("status", "ok")
        return r

    def _usdt_quoted(self, price, pair, usdt):
        if usdt is None:
            raise RuntimeError("USDT/USD marketPrice unavailable, so a USDT-quoted price cannot be expressed in USD")
        return {"usd": _f(dnum(price) * usdt), "pair": pair, "quoted_in": "USDT", "converted": f"× live USDT marketPrice {_f(usdt)}"}

    def _venues(self, sym: str, a: dict, usdt):
        t = sym.upper()
        quotes = []
        if t in ("USDT",):
            return quotes
        quotes.append(("Binance", "CEX", lambda: self._usdt_quoted(self.fetch(f"https://api.binance.com/api/v3/ticker/price?symbol={t}USDT")["price"], f"{t}USDT", usdt)))
        def binus():
            try:
                d = self.fetch(f"https://api.binance.us/api/v3/ticker/price?symbol={t}USD")
                return {"usd": _f(dnum(d["price"])), "pair": f"{t}USD"}
            except Exception:  # noqa: BLE001
                d = self.fetch(f"https://api.binance.us/api/v3/ticker/price?symbol={t}USDT")
                return self._usdt_quoted(d["price"], f"{t}USDT", usdt)
        quotes.append(("Binance.US", "CEX", binus))
        def okx():
            d = self.fetch(f"https://www.okx.com/api/v5/market/ticker?instId={t}-USDT")
            if d.get("code") != "0" or not d.get("data"):
                return None
            return self._usdt_quoted(d["data"][0]["last"], f"{t}-USDT", usdt)
        quotes.append(("OKX", "CEX", okx))
        def coinbase():
            try:
                d = self.fetch(f"https://api.coinbase.com/v2/prices/{t}-USD/spot")
            except Exception as e:  # noqa: BLE001
                if "404" in str(e) or "400" in str(e):
                    return None
                raise
            return {"usd": _f(dnum(d["data"]["amount"])), "pair": f"{t}-USD"}
        quotes.append(("Coinbase", "CEX", coinbase))
        def kraken():
            d = self.fetch(f"https://api.kraken.com/0/public/Ticker?pair={KRAKEN.get(t, t)}USD")
            if d.get("error") or not d.get("result"):
                return None
            row = next(iter(d["result"].values()))
            return {"usd": _f(dnum(row["c"][0])), "pair": f"{KRAKEN.get(t, t)}USD"}
        quotes.append(("Kraken", "CEX", kraken))
        def cdc():
            for inst, conv in ((f"{t}_USD", False), (f"{t}_USDT", True)):
                d = self.fetch(f"https://api.crypto.com/exchange/v1/public/get-tickers?instrument_name={inst}")
                rows = (d.get("result") or {}).get("data") or []
                if d.get("code") == 0 and rows and rows[0].get("a"):
                    return self._usdt_quoted(rows[0]["a"], inst, usdt) if conv else {"usd": _f(dnum(rows[0]["a"])), "pair": inst}
            return None
        quotes.append(("Crypto.com", "CEX", cdc))
        def aster():
            d = self.fetch(f"https://fapi.asterdex.com/fapi/v1/ticker/price?symbol={t}USDT")
            r = self._usdt_quoted(d["price"], f"{t}USDT perp", usdt)
            r["note"] = "perpetual-futures last price"
            return r
        quotes.append(("Aster", "perp DEX", aster))
        def pionex():
            d = self.fetch(f"https://api.pionex.com/api/v1/market/tickers?symbol={t}_USDT")
            rows = (d.get("data") or {}).get("tickers") or []
            return self._usdt_quoted(rows[0]["close"], f"{t}_USDT", usdt) if d.get("result") and rows else None
        quotes.append(("Pionex", "CEX", pionex))
        mint = a.get("mint") or (a.get("sol_wrapped") or {}).get("mint")
        if mint:
            def jup():
                d = self.fetch(f"{C.TC.JUPITER_PRICE}?ids={mint}")
                row = d.get(mint)
                if not row or row.get("usdPrice") is None:
                    return None
                return {"usd": _f(dnum(row["usdPrice"])), "pair": "Solana " + ("wrapped " if not a.get("mint") else "") + "mint", "note": None if a.get("mint") else "price of the Solana-wrapped token"}
            quotes.append(("Jupiter (Solana DEX aggregator)", "DEX aggregator", jup))
        if t == "XLM":
            def sdex():
                d = self.fetch("https://horizon.stellar.org/order_book?selling_asset_type=native&buying_asset_type=credit_alphanum4&buying_asset_code=USDC"
                               f"&buying_asset_issuer={STELLAR_USDC_ISSUER}&limit=1")
                bid, ask = d.get("bids") or [], d.get("asks") or []
                if not bid or not ask:
                    return None
                mid = (dnum(bid[0]["price"]) + dnum(ask[0]["price"])) / 2
                return {"usd": _f(mid), "pair": "XLM/USDC (Circle issuer) order book mid", "note": "USDC counted as USD"}
            quotes.append(("Stellar DEX (Horizon)", "on-chain order book", sdex))
        if t in CHAINLINK_FEEDS:
            def cl():
                d = self.post(ETH_RPC, {"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": [{"to": CHAINLINK_FEEDS[t], "data": "0xfeaf968c"}, "latest"]})
                res = d.get("result") or ""
                if len(res) < 2 + 64 * 5:
                    raise RuntimeError(f"bad eth_call result: {str(d)[:80]}")
                ans = int(res[2 + 64:2 + 128], 16)
                upd = int(res[2 + 192:2 + 256], 16)
                return {"usd": _f(Decimal(ans) / Decimal(10 ** 8)), "pair": f"{t}/USD Data Feed {CHAINLINK_FEEDS[t][:8]}… (Ethereum)",
                        "updated_at": datetime.fromtimestamp(upd, timezone.utc).isoformat(timespec="seconds"), "note": "read live with eth_call latestRoundData() via a public RPC"}
            quotes.append(("Chainlink Data Feed", "oracle", cl))
        if a.get("cg"):
            def cg():
                d = self.fetch(f"https://api.coingecko.com/api/v3/simple/price?ids={a['cg']}&vs_currencies=usd")
                v = (d.get(a["cg"]) or {}).get("usd")
                return None if v is None else {"usd": _f(dnum(v)), "pair": a["cg"]}
            quotes.append(("CoinGecko", "price aggregator", cg))
        if t == "EURC":
            def fx():
                d = self.fetch("https://api.frankfurter.app/latest?from=EUR&to=USD")
                return {"usd": _f(dnum(d["rates"]["USD"])), "pair": "EUR/USD (ECB reference rate, " + d.get("date", "") + ")", "note": "forex reference for the euro EURC tracks; not averaged",
                        "reference_only": True}
            quotes.append(("Forex (ECB via Frankfurter)", "forex reference", fx))
        return quotes

    def aggregate(self, sym: str) -> dict:
        s = C.BY_KEY.get(str(sym).strip().lstrip("$").upper())
        if not s:
            raise KeyError(f"unsupported asset {sym!r}")
        a = C.BY_SYMBOL[s]
        if s == C.PBOT or a.get("category"):
            return {"asset": s, "status": "no market", "reason": "$pBOT is not launched (paper price rule only)" if s == C.PBOT else "category: no single market", "quotes": [],
                    "not_connected": NOT_CONNECTED}
        now = self.clock()
        with self._lock:
            hit = self._cache.get(s)
            if hit and now < hit[0]:
                return hit[1]
        usdt = self._usdt()
        fns = self._venues(s, a, usdt)
        with ThreadPoolExecutor(max_workers=8) as ex:
            quotes = list(ex.map(lambda v: self._q(*v), fns))
        oracle = self.prices.spot(s)
        quotes.append({"venue": "DefiLlama / Jupiter marketPrice (dashboard oracle)", "kind": "price feed", "status": "ok" if oracle.get("status") == "ok" else "failed",
                       "usd": oracle.get("usd"), "pair": oracle.get("source"), "reason": oracle.get("reason")})
        ok = [q for q in quotes if q["status"] == "ok" and q.get("usd") and not q.get("reference_only") and "wrapped" not in (q.get("note") or "")]
        if len(ok) >= 3:                                  # sanity: a reading more than 25% from the median is reported, not averaged
            med = sorted(dnum(q["usd"]) for q in ok)[len(ok) // 2]
            for q in ok:
                if med and abs(dnum(q["usd"]) - med) / med > Decimal("0.25"):
                    q["status"], q["reason"] = "rejected outlier", f"more than 25% from the median of the responding sources ({_f(med)})"
            ok = [q for q in ok if q["status"] == "ok"]
        res = {"asset": s, "at": _now(), "quotes": quotes, "not_connected": NOT_CONNECTED, "rule": "average price = marketPrice, over the sources that responded"}
        if ok:
            vals = [dnum(q["usd"]) for q in ok]
            lo, hi = min(ok, key=lambda q: dnum(q["usd"])), max(ok, key=lambda q: dnum(q["usd"]))
            res.update(status="ok", market_price_usd=_f(avg(vals)), responded=len(ok), best_buy={"venue": lo["venue"], "usd": lo["usd"]},
                       best_sell={"venue": hi["venue"], "usd": hi["usd"]}, spread_pct=_f(((max(vals) - min(vals)) / min(vals) * 100).quantize(Decimal("0.001"))) if min(vals) else None)
        else:
            res.update(status="no source responded")
        res["failed"] = [{"venue": q["venue"], "status": q["status"], "reason": q.get("reason")} for q in quotes if q["status"] not in ("ok",)]
        with self._lock:
            self._cache[s] = (now + self.ttl, res)
        return res

    # ---- universal principal protection quote (existing rules, live prices) ----------------------------------------------------------
    def protection_quote(self, sym: str, units, backings_info: dict | None = None) -> dict:
        s = C.BY_KEY.get(str(sym).strip().lstrip("$").upper())
        if not s:
            raise KeyError(f"unsupported asset {sym!r}")
        u = dnum(units)
        if not u.is_finite() or u <= 0 or not _in_range(u):
            raise ValueError("units must be > 0")
        p = self.prices.spot(s) if s != C.PBOT else {"status": "pbot"}
        if p.get("status") != "ok":
            return {"asset": s, "eligible": False, "reason": "no live marketPrice, so the principal cannot be fixed in USD: " + str(p.get("reason") or p.get("status")),
                    "mode": C.MODE}
        principal = (u * dnum(p["usd"])).quantize(Decimal("0.00000001"))
        legs = []
        for b in C.AC.BACKINGS:
            bp = self.prices.spot(b)
            legs.append({"backing": b, "price_usd": bp.get("usd"), "units_to_hold": _f((principal / dnum(bp["usd"])).quantize(Decimal("0.000001"))) if bp.get("status") == "ok" else None,
                         "status": bp.get("status"), "source": bp.get("source") or bp.get("reason")})
        return {"asset": s, "units": _f(u), "eligible": True, "market_price_usd": p["usd"], "price_source": p["source"], "principal_usd": _f(principal),
                "backing_options": legs, "enable_fee_usd": _f(C.TC.PROTECTION_FEE_USD) if hasattr(C.TC, "PROTECTION_FEE_USD") else "20",
                "rules": "existing principal protection: $20 enable fee once per holder to the reserves; principal held as pr_$USDC(USYC|USDY|OUSG|USDC, USDDenomination); "
                         "settlement per t185u (unchanged). This is a paper quote: nothing is held, bought or sent.",
                "layer": "InstilledInteroperability + Chainlink Runtime Environment (routing layer, not live)", "mode": C.MODE, "at": _now()}

    # ---- deposit routing (paper) ---------------------------------------------------------------------------------------------------
    def route(self, body: dict, user_wallets: dict | None = None, own: dict | None = None) -> dict:
        chain = str(body.get("chain", "")).strip().lower()
        if chain not in CHAIN_BY_ID or CHAIN_BY_ID[chain]["family"] == "layer":
            raise ValueError(f"chain must be one of {[c['id'] for c in CHAINS if c['family'] != 'layer']}")
        s = C.BY_KEY.get(str(body.get("asset", "")).strip().lstrip("$").upper())
        if not s:
            raise KeyError(f"unsupported asset {body.get('asset')!r}")
        if C.BY_SYMBOL[s].get("fiat"):   # t239u: fiat currencies have no chain, so they cannot be routed
            raise ValueError(f"{s} is a fiat currency (Fiat category): it has no chain, so it cannot be routed")
        try:
            units = Decimal(str(body.get("units")))
        except (InvalidOperation, TypeError):
            raise ValueError("units must be a number > 0") from None
        if not units.is_finite() or units <= 0 or not _in_range(units):
            raise ValueError("units must be a number > 0 (and within range)")
        mode = str(body.get("mode") or "route").lower()
        if mode not in ("route", "swap_to_usdc"):
            raise ValueError("mode must be 'route' or 'swap_to_usdc'")
        user_wallets = user_wallets or {}

        own = own or {}

        def dest_wallet(ch):
            if own.get(ch):                                   # t208u: the logged-in account's own personal address on this chain
                return {"address": own[ch], "whose": "this account's own personal address (generated for this account only)"}
            if CHAIN_BY_ID[ch]["receive_on_file"]:
                return {"address": CHAIN_BY_ID[ch]["receive_on_file"], "whose": "site receive address on file (owner's Solana address)"}
            if user_wallets.get(ch):
                return {"address": user_wallets[ch], "whose": "your connected wallet (public address)"}
            return None

        locs = {l["chain"]: l for l in locations(s)}
        rec = {"chain": chain, "asset": s, "units": _f(units), "mode": mode, "onchain": False, "sent": False, "signed": False,
               "layer": "InstilledInteroperability routing (Chainlink Runtime Environment represented as the routing layer; no live CRE call)"}
        here = locs.get(chain)
        if mode == "route" and here and here.get("token_address"):
            w = dest_wallet(chain)
            rec.update(decision="ROUTED", token_address=here["token_address"], token_kind=here["kind"], destination=w,
                       note="deposit routed to the asset's own token address on this chain" + ("" if w else "; HELD: no receive address on file for this chain and no connected wallet"))
            if not w:
                rec["decision"] = "HELD_NO_ADDRESS"
        elif mode == "route":
            rec.update(decision="BOUNCE", reason=f"{s} has no known token address on {chain}" if not here else f"{s} token address on {chain} is not on file",
                       known_chains=sorted(locs), note="returned to sender (paper), or re-submit with mode=swap_to_usdc")
        else:
            p, pu = self.prices.spot(s), self.prices.spot("USDC")
            if s == "USDC":
                raise ValueError("asset is already USDC: use mode=route")
            if p.get("status") != "ok" or pu.get("status") != "ok":
                raise RuntimeError("live marketPrice unavailable for " + (s if p.get("status") != "ok" else "USDC") + ": not swapped, nothing recorded")
            usdc = (units * dnum(p["usd"]) / dnum(pu["usd"])).quantize(Decimal("0.000001"))
            target = chain if A.USDC_CHAINS.get(chain) else A.SOLANA
            tok = A.USDC_CHAINS[target]["address"] or C.BY_SYMBOL["USDC"]["mint"]
            w = dest_wallet(target)
            rec.update(decision="SWAP_TO_USDC" if w else "SWAP_TO_USDC_HELD_NO_ADDRESS", usdc_out=_f(usdc), usdc_chain=target, usdc_token_address=tok, destination=w,
                       price_basis={"asset_market_price": p["usd"], "asset_source": p["source"], "usdc_market_price": pu["usd"]},
                       note=("USDC on " + target) + ("" if target == chain else f" (USDC address on {chain} not on file; cross-chain route is paper only, no bridge connected)"))
        if body.get("dry_run") or not self.ledger:
            rec["recorded"] = False
            return rec
        e = self.ledger.append("INTEROP_ROUTE", **{k: v for k, v in rec.items()})
        rec.update(recorded=True, seq=e["seq"])
        return rec

    def records(self) -> list:
        return self.ledger.records() if self.ledger else []


INTEGRATIONS = {
    "exchanges_dex": ["Binance", "Binance.US", "OKX", "Coinbase", "Kraken", "Crypto.com", "Aster", "Pionex", "Jupiter (Solana DEX aggregator)", "Stellar DEX (Horizon)",
                      "Chainlink Data Feed", "CoinGecko", "Forex (ECB via Frankfurter)"],
    "markets": [
        {"name": "Polymarket", "status": "research only", "detail": "public Gamma API (read-only market data); no orders, no wallet"},
        {"name": "Kalshi", "status": "paper only", "detail": "existing pbot optimizer Kalshi paper ledger; public market data read-only; no real orders, accounts or keys"},
        {"name": "PrizePicks", "status": "not connected", "detail": "no public API used; no account"},
        {"name": "Stake", "status": "not connected", "detail": "no public API used; no account"},
        {"name": "DraftKings", "status": "not connected", "detail": "no public API used; no account (the existing optimizer sportsbook ledger is paper)"},
        {"name": "pump.fun", "status": "paper", "detail": "existing optimizer pump.fun paper ledger; token prices via Jupiter / GeckoTerminal"},
        {"name": "ult", "status": "unresolved", "detail": "no live source identifies 'ult'; not guessed"},
    ],
    "extensions": [
        {"name": "Brave", "detect": "window.ethereum.isBraveWallet || window.solana.isBraveWallet", "detail": "Brave Wallet injects EVM + Solana providers"},
        {"name": "Google (Chrome)", "detect": "browser", "detail": "Chrome is the browser that hosts these extensions; it has no wallet of its own"},
        {"name": "Pi Network", "detect": "window.Pi", "detail": "Pi Browser SDK (only inside the Pi Browser)"},
        {"name": "MetaMask", "detect": "window.ethereum.isMetaMask", "detail": "EVM wallet (Ethereum, BNB Chain, Cronos, Arbitrum, Robinhood Chain)"},
        {"name": "Zerion", "detect": "window.ethereum.isZerion || window.zerionWallet", "detail": "EVM + Solana wallet"},
    ],
}
