"""Live market data for the dashboard (t198u / t200u: real, current data only).

Rule (InstilledInteroperability oracle rule): average price = marketPrice, computed ONLY from the sources that actually returned a price for this asset.
A source that fails is left out of the average and named in 'failed_sources'. Nothing is estimated, defaulted, or filled in; no par assumptions.
  * DefiLlama coins API (coins.llama.fi/prices/current): coingecko:<id> or solana:<mint>          - every asset with an identifier
  * Jupiter Price API v3 (api.jup.ag/price/v3) by Solana mint                                     - Solana-native tokens
  * pbot_token Market.spot_usd (Jupiter) for SOL / mSOL                                           - existing source, kept
  * USDY / USYC / OUSG: asset_storage LivePriceProvider (issuer NAV / oracle, cross-checked)      - existing source, kept
  * graphs: DefiLlama coins chart (daily, 30 d); fallback GeckoTerminal pool OHLCV (daily close) for Solana tokens DefiLlama does not chart
t231u aggregation: + CoinGecko simple price, Coinbase exchange rates, Pyth Hermes (oracle) and Kraken crypto tickers. Every reading is checked
(guard.check_reading: finite, positive, sane bounds, fresh) and compared (guard.consensus: outliers vs the median dropped; two sources far apart = disputed,
price unavailable) before the average. Rejected readings are listed with their reason; nothing is filled in.
For assets native to another chain, the Jupiter price of the Solana-wrapped token is shown separately ('solana_wrapped') and NOT mixed into the
native asset's marketPrice (a wrapped token can trade away from the native asset)."""
from __future__ import annotations

import json
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from . import config as C
from . import guard as G
from . import fiat as FIAT

JUP_PRICE = C.TC.JUPITER_PRICE
LLAMA_PRICES = "https://coins.llama.fi/prices/current/"
LLAMA_CHART = "https://coins.llama.fi/chart/"
GECKOTERMINAL = "https://api.geckoterminal.com/api/v2"
JUP_TOKENS = "https://lite-api.jup.ag/tokens/v2/search"
KRAKEN_TICKER = "https://api.kraken.com/0/public/Ticker"
NAV_ASSETS = ("USDY", "USYC", "OUSG")
SPOT_VIA_MARKET = ("SOL", "MSOL")
COINGECKO_SIMPLE = "https://api.coingecko.com/api/v3/simple/price"
COINBASE_RATES = "https://api.coinbase.com/v2/exchange-rates?currency=USD"
PYTH_FEEDS = "https://hermes.pyth.network/v2/price_feeds?asset_type=crypto"
PYTH_LATEST = "https://hermes.pyth.network/v2/updates/price/latest"
KRAKEN_PAIRS = "https://api.kraken.com/0/public/AssetPairs"
KRAKEN_BASE = {"XBT": "BTC", "XDG": "DOGE"}
PYTH_ENABLED = False     # t231u: Pyth Hermes latest-price answered HTTP 401 (unauthorized) on 2026-12-15 without a key; no key is added. Probed by sources.probe().
NO_TICKER_MATCH = ("GRAM", "ASTER")     # their exchange ticker is not their ENCREAZE symbol: symbol-matched sources are not used for them


def http_json(url: str, timeout: int = 20):
    req = urllib.request.Request(url, headers={"User-Agent": "encreaze-paper/1 (local dashboard)", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def failed(why: str, **extra) -> dict:
    return {"status": "SOURCE FAILED", "reason": why, "at": _now(), **extra}


def dnum(x) -> Decimal:
    """t231u: a source value that is not a number (tampered / injected text) becomes NaN, which guard.check_reading rejects; it no longer raises
    out of the price path (that crashed the whole spot reading for the asset)."""
    try:
        return Decimal(str(x))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal("NaN")


def _f(x) -> str:
    return format(Decimal(x), "f")


def avg(vals) -> Decimal:
    vals = [dnum(v) for v in vals]
    a = sum(vals) / len(vals)
    return a.quantize(Decimal(1).scaleb(min(-2, a.adjusted() - 8))).normalize() if a else a


def llama_key(a: dict) -> str | None:
    if a.get("llama_key"):
        return a["llama_key"]
    if a.get("cg"):
        return "coingecko:" + a["cg"]
    if a.get("mint"):
        return "solana:" + a["mint"]
    if a.get("ethereum"):
        return "ethereum:" + a["ethereum"]
    return None


def solana_mints() -> dict:
    """symbol -> mint for every Solana-native or Jupiter-verified wrapped token (Jupiter price batch)."""
    out = {}
    for a in C.SUPPORTED:
        if a.get("mint"):
            out[a["symbol"]] = a["mint"]
        elif a.get("sol_wrapped"):
            out[a["symbol"]] = a["sol_wrapped"]["mint"]
    return out


class PriceBook:
    def __init__(self, market, fetch=http_json, ttl: int = 60, hist_ttl: int = 900, fail_ttl: int = 20, clock=time.time, extra_sources=None, max_age_s="auto"):
        self.market, self.fetch, self.ttl, self.hist_ttl, self.fail_ttl, self.clock = market, fetch, ttl, hist_ttl, fail_ttl, clock
        live = fetch is http_json
        self.extra = live if extra_sources is None else bool(extra_sources)      # t231u: the extra aggregated sources (live default; fixtures opt in)
        self.max_age = (G.MAX_PRICE_AGE_S if live else None) if max_age_s == "auto" else max_age_s
        self._cache: dict = {}
        self._lock = threading.Lock()

    def _cached(self, key: str, ttl: int, fn):
        now = self.clock()
        with self._lock:
            hit = self._cache.get(key)
            if hit and now < hit[0]:
                return hit[1]
        val = fn()
        with self._lock:
            self._cache[key] = (now + (ttl if val.get("status") == "ok" else self.fail_ttl), val)
        return val

    # ---- batches (one live call each per TTL) ---------------------------------------------------------------------------------------
    def llama_batch(self) -> dict:
        def f():
            keys = sorted({k for k in (llama_key(a) for a in C.SUPPORTED if a["symbol"] not in NAV_ASSETS) if k})
            try:
                d = self.fetch(LLAMA_PRICES + ",".join(keys))
                return {"status": "ok", "data": d.get("coins", {}), "at": _now(), "asked": len(keys)}
            except Exception as e:  # noqa: BLE001
                return failed(f"DefiLlama coins API: {type(e).__name__}: {e}")
        return self._cached("llama-batch", self.ttl, f)

    def jup_batch(self) -> dict:
        def f():
            mints = list(dict.fromkeys(solana_mints().values()))
            data = {}
            try:
                for i in range(0, len(mints), 50):           # t205u: Jupiter Price v3 takes at most 50 ids per call
                    d = self.fetch(f"{JUP_PRICE}?ids={','.join(mints[i:i + 50])}")
                    data.update(d or {})
                return {"status": "ok", "data": data, "at": _now()}
            except Exception as e:  # noqa: BLE001
                return failed(f"Jupiter Price API v3: {type(e).__name__}: {e}")
        return self._cached("jup-batch", self.ttl, f)

    def frankfurter_batch(self) -> dict:
        """t239u: Frankfurter live reference rates, one call for every fiat currency (units of each currency per 1 USD)."""
        def f():
            try:
                d = self.fetch(FIAT.FRANKFURTER_RATES_USD)
                return {"status": "ok", "data": FIAT.parse_rates(d), "at": _now()}
            except Exception as e:  # noqa: BLE001
                return failed(f"Frankfurter ({FIAT.FRANKFURTER_RATES_USD}): {type(e).__name__}: {e}")
        return self._cached("frankfurter-usd", self.ttl, f)

    def _fiat_spot(self, s: str) -> dict:
        """t239u: base rate of a fiat currency = USDDenomination / USD = USD value of 1 unit = 1 / Frankfurter rate (units per 1 USD)."""
        b = self.frankfurter_batch()
        rule = {"base_rate_rule": FIAT.BASE_RATE_RULE, "category": "Fiat"}
        if b["status"] != "ok":
            return {**failed(b["reason"]), **rule}
        row = b["data"].get(s)
        if not row:
            return {**failed(f"Frankfurter returned no USD rate for {s}"), **rule}
        try:
            v = FIAT.base_rate(row["rate"])
        except (ValueError, InvalidOperation, ArithmeticError) as e:
            return {**failed(f"Frankfurter rate for {s} unusable: {e}"), **rule}
        if FIAT.rate_is_stale(row.get("date"), datetime.now(timezone.utc).date()):
            return {**failed(f"Frankfurter rate for {s} is stale (dated {row.get('date')})"), **rule}
        src = f"Frankfurter ({FIAT.FRANKFURTER_RATES_USD}), reference date {row.get('date')}"
        return {"status": "ok", "usd": _f(v), "source": "base rate = USDDenomination / USD = 1 / " + str(row["rate"]) + " (" + src + ")",
                "frankfurter_rate_per_usd": str(row["rate"]), "rate_date": row.get("date"), "at": b["at"], "measured": True,
                "sources": [{"source": src, "status": "ok", "usd": _f(v)}], "failed_sources": [], **rule}

    def kraken_batch(self) -> dict:
        """t205u: Kraken tokenized-asset (xStocks) tickers, one call for every stock pair."""
        def f():
            pairs = [a["kraken_pair"] for a in C.SUPPORTED if a.get("kraken_pair")]
            if not pairs:
                return {"status": "ok", "data": {}, "at": _now()}
            try:
                d = self.fetch(KRAKEN_TICKER + "?asset_class=tokenized_asset&pair=" + ",".join(pairs))
                if d.get("error"):
                    return failed(f"Kraken Ticker: {d['error']}")
                return {"status": "ok", "data": d.get("result") or {}, "at": _now()}
            except Exception as e:  # noqa: BLE001
                return failed(f"Kraken Ticker: {type(e).__name__}: {e}")
        return self._cached("kraken-batch", self.ttl, f)

    # ---- t231u: extra aggregated sources (one batch call each per TTL) -------------------------------------------------------------------
    @staticmethod
    def _ticker_assets() -> list:
        return [a for a in C.SUPPORTED if a.get("cg") and a.get("group") != "tokenized-stocks" and a["symbol"] not in NO_TICKER_MATCH and a["symbol"] not in NAV_ASSETS]

    def cg_batch(self) -> dict:
        """t231u: CoinGecko simple price for every asset with a CoinGecko id (one call per TTL; no key)."""
        def f():
            ids = sorted({a["cg"] for a in C.SUPPORTED if a.get("cg") and a["symbol"] not in NAV_ASSETS})
            try:
                d = self.fetch(COINGECKO_SIMPLE + "?ids=" + ",".join(ids) + "&vs_currencies=usd&include_last_updated_at=true")
                return {"status": "ok", "data": d or {}, "at": _now()}
            except Exception as e:  # noqa: BLE001
                return failed(f"CoinGecko simple price: {type(e).__name__}: {e}")
        return self._cached("cg-batch", self.ttl, f)

    def cb_batch(self) -> dict:
        """t231u: Coinbase exchange rates (units per 1 USD; price = 1 / rate), one call per TTL; no key."""
        def f():
            try:
                d = self.fetch(COINBASE_RATES)
                return {"status": "ok", "data": ((d or {}).get("data") or {}).get("rates") or {}, "at": _now()}
            except Exception as e:  # noqa: BLE001
                return failed(f"Coinbase exchange rates: {type(e).__name__}: {e}")
        return self._cached("cb-batch", self.ttl, f)

    def pyth_batch(self) -> dict:
        """t231u: Pyth Hermes oracle prices by feed id (off while Hermes answers 401 without a key: PYTH_ENABLED)."""
        def feeds():
            try:
                rows = self.fetch(PYTH_FEEDS)
                want = {a["symbol"].upper() for a in self._ticker_assets()}
                ids = {}
                for r in rows if isinstance(rows, list) else []:
                    at = r.get("attributes") or {}
                    sym = str(at.get("symbol") or "")                       # e.g. "Crypto.SOL/USD" (the feed list has no separate base field)
                    base = sym[len("Crypto."):].split("/")[0].upper() if sym.startswith("Crypto.") and "/" in sym else ""
                    if at.get("quote_currency") == "USD" and sym.endswith("/USD") and base in want and base not in ids:
                        ids[base] = r["id"]
                return {"status": "ok", "ids": ids, "at": _now()}
            except Exception as e:  # noqa: BLE001
                return failed(f"Pyth Hermes feed list: {type(e).__name__}: {e}")

        def f():
            fl = self._cached("pyth-feeds", 86400, feeds)
            if fl["status"] != "ok":
                return fl
            try:
                q = "&".join("ids[]=" + i for i in fl["ids"].values())
                d = self.fetch(PYTH_LATEST + "?" + q + "&parsed=true") if q else {"parsed": []}
                by_id = {}
                for p in (d or {}).get("parsed") or []:
                    pr = p.get("price") or {}
                    if pr.get("price") is None:
                        continue
                    usd = Decimal(str(pr["price"])) * (Decimal(10) ** int(pr.get("expo", 0)))
                    by_id[p["id"].lower().removeprefix("0x")] = {"usd": usd, "publish_time": pr.get("publish_time")}
                data = {sym: by_id.get(fid.lower().removeprefix("0x")) for sym, fid in fl["ids"].items()}
                return {"status": "ok", "data": {k: v for k, v in data.items() if v}, "at": _now()}
            except Exception as e:  # noqa: BLE001
                return failed(f"Pyth Hermes latest prices: {type(e).__name__}: {e}")
        return self._cached("pyth-batch", self.ttl, f)

    def kraken_crypto_batch(self) -> dict:
        """t231u: Kraken last trade for every listed coin with a SYM/USD pair (pairs from AssetPairs, cached a day)."""
        def pairs():
            try:
                d = self.fetch(KRAKEN_PAIRS)
                if d.get("error"):
                    return failed(f"Kraken AssetPairs: {d['error']}")
                want = {a["symbol"].upper() for a in self._ticker_assets()}
                m = {}
                for key, r in (d.get("result") or {}).items():
                    ws = str(r.get("wsname") or "")
                    if "/" not in ws:
                        continue
                    base, quote = ws.split("/", 1)
                    base = KRAKEN_BASE.get(base, base).upper()
                    if quote == "USD" and base in want and base not in m:
                        m[base] = key
                return {"status": "ok", "pairs": m, "at": _now()}
            except Exception as e:  # noqa: BLE001
                return failed(f"Kraken AssetPairs: {type(e).__name__}: {e}")

        def f():
            pm = self._cached("kraken-pairs", 86400, pairs)
            if pm["status"] != "ok":
                return pm
            try:
                d = self.fetch(KRAKEN_TICKER + "?pair=" + ",".join(pm["pairs"].values())) if pm["pairs"] else {"result": {}}
                if d.get("error"):
                    return failed(f"Kraken Ticker: {d['error']}")
                res = d.get("result") or {}
                return {"status": "ok", "data": {sym: res[k]["c"][0] for sym, k in pm["pairs"].items() if (res.get(k) or {}).get("c")}, "at": _now()}
            except Exception as e:  # noqa: BLE001
                return failed(f"Kraken Ticker: {type(e).__name__}: {e}")
        return self._cached("kraken-crypto-batch", self.ttl, f)

    def _extra_readings(self, a: dict) -> list:
        """CoinGecko (by id), Coinbase / Pyth / Kraken (by ticker) readings for one asset; a source with no entry for it is simply not listed."""
        out = []
        if a.get("cg"):
            b = self.cg_batch()
            if b["status"] != "ok":
                out.append({"source": "CoinGecko simple price", "status": "failed", "reason": b["reason"]})
            else:
                row = b["data"].get(a["cg"]) or {}
                if row.get("usd") is not None:
                    ts = row.get("last_updated_at")
                    out.append({"source": "CoinGecko simple price (api.coingecko.com)", "status": "ok", "usd": _f(dnum(row["usd"])),
                                "as_of": datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds") if ts else b["at"]})
        if a in self._ticker_assets():
            sym = a["symbol"].upper()
            b = self.cb_batch()
            if b["status"] != "ok":
                out.append({"source": "Coinbase exchange rates", "status": "failed", "reason": b["reason"]})
            elif b["data"].get(sym) not in (None, "", "0"):
                try:
                    r = dnum(b["data"][sym])
                    out.append({"source": "Coinbase exchange rates (api.coinbase.com)", "status": "ok", "usd": _f((Decimal(1) / r).quantize(Decimal(1).scaleb((Decimal(1) / r).adjusted() - 11)).normalize()) if r > 0 else "0", "as_of": b["at"]})
                except Exception:  # noqa: BLE001
                    out.append({"source": "Coinbase exchange rates", "status": "failed", "reason": "unreadable rate"})
            b = self.pyth_batch() if PYTH_ENABLED else {"status": "off"}
            if b["status"] == "off":
                pass
            elif b["status"] != "ok":
                out.append({"source": "Pyth Hermes (oracle)", "status": "failed", "reason": b["reason"]})
            elif b["data"].get(sym):
                r = b["data"][sym]
                pt = r.get("publish_time")
                out.append({"source": "Pyth Hermes oracle (hermes.pyth.network)", "status": "ok", "usd": _f(r["usd"]),
                            "as_of": datetime.fromtimestamp(pt, timezone.utc).isoformat(timespec="seconds") if pt else b["at"]})
            b = self.kraken_crypto_batch()
            if b["status"] != "ok":
                out.append({"source": "Kraken Ticker (crypto)", "status": "failed", "reason": b["reason"]})
            elif b["data"].get(sym):
                out.append({"source": "Kraken Ticker crypto last trade (api.kraken.com)", "status": "ok", "usd": _f(dnum(b["data"][sym])), "as_of": b["at"]})
        return out

    def _kraken(self, pair: str) -> dict:
        b = self.kraken_batch()
        if b["status"] != "ok":
            return {"source": "Kraken (xStocks market)", "status": "failed", "reason": b["reason"]}
        row = b["data"].get(pair)
        if not row or not row.get("c"):
            return {"source": "Kraken (xStocks market)", "pair": pair, "status": "failed", "reason": f"Kraken returned no ticker for {pair}"}
        return {"source": f"Kraken {pair} last trade (api.kraken.com)", "pair": pair, "status": "ok", "usd": _f(dnum(row["c"][0])), "as_of": b["at"]}

    # ---- per-source readings ----------------------------------------------------------------------------------------------------------
    def _llama(self, a: dict) -> dict:
        key = llama_key(a)
        if not key:
            return {"source": "DefiLlama coins API", "status": "no identifier", "reason": "no CoinGecko id or Solana mint on file"}
        b = self.llama_batch()
        if b["status"] != "ok":
            return {"source": "DefiLlama coins API", "status": "failed", "reason": b["reason"]}
        row = b["data"].get(key)
        if not row or row.get("price") is None:
            return {"source": "DefiLlama coins API", "key": key, "status": "failed", "reason": f"DefiLlama returned no price for {key}"}
        ts = row.get("timestamp")
        return {"source": "DefiLlama coins API (coins.llama.fi)", "key": key, "status": "ok", "usd": _f(dnum(row["price"])), "confidence": row.get("confidence"),
                "as_of": datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds") if ts else b["at"]}

    def _jup(self, mint: str) -> dict:
        b = self.jup_batch()
        if b["status"] != "ok":
            return {"source": "Jupiter Price API v3", "status": "failed", "reason": b["reason"]}
        row = (b["data"] or {}).get(mint)
        if not row or row.get("usdPrice") is None:
            return {"source": "Jupiter Price API v3", "mint": mint, "status": "failed", "reason": "Jupiter returned no price for this mint"}
        return {"source": "Jupiter Price API v3 (api.jup.ag/price/v3)", "mint": mint, "status": "ok", "usd": _f(dnum(row["usdPrice"])), "as_of": b["at"]}

    def _spot(self, s: str) -> dict:
        a = C.BY_SYMBOL[s]
        if a.get("fiat"):                                   # t239u: foreign currencies priced from Frankfurter only
            return self._fiat_spot(s)
        if a.get("category"):
            return {"status": "category", "reason": "Tokenized Stocks is a category, not one asset: it has no single price", "at": _now()}
        if s in NAV_ASSETS:
            try:
                q = self.market.backing_quote(s)
                return {"status": "ok", "usd": str(q.usd), "source": q.source, "at": q.asof, "checks": list(q.checks), "measured": True,
                        "sources": [{"source": q.source, "status": "ok", "usd": str(q.usd)}], "failed_sources": []}
            except Exception as e:  # noqa: BLE001
                return failed(getattr(e, "why", None) or f"{type(e).__name__}: {e}")
        readings = []
        if s in SPOT_VIA_MARKET:
            try:
                q = self.market.spot_usd(s)
                readings.append({"source": q["source"], "status": "ok", "usd": str(q["usd"]), "as_of": q["at"]})
            except Exception as e:  # noqa: BLE001
                readings.append({"source": "pbot_token Market.spot_usd (Jupiter)", "status": "failed", "reason": f"{type(e).__name__}: {e}"})
        elif a.get("mint"):
            readings.append(self._jup(a["mint"]))
        readings.append(self._llama(a))
        if a.get("kraken_pair"):
            readings.append(self._kraken(a["kraken_pair"]))
        if self.extra:
            readings.extend(self._extra_readings(a))
        # t231u data guards: bad numbers / stale readings are rejected, then outliers (3+ sources) or a dispute (2 sources far apart)
        now = self.clock()
        readings = [G.check_reading(r, now=now, max_age_s=self.max_age) for r in readings]
        ok, rejected, disputed = G.consensus(readings)
        rej_ids = {id(r) for r in readings if r.get("status") == "ok"} - {id(r) for r in ok}
        readings = [r for r in readings if id(r) not in rej_ids] + rejected
        bad = [r for r in readings if r["status"] != "ok"]
        extra = {}
        if a.get("sol_wrapped"):
            extra["solana_wrapped"] = {**self._jup(a["sol_wrapped"]["mint"]), "token": a["sol_wrapped"]["name"],
                                       "note": "price of the Solana-wrapped token; shown for reference, not averaged into the native asset's marketPrice"}
        if not ok:
            return failed(("live sources disagree: " + disputed + "; no price is shown") if disputed else
                          ("; ".join(f"{r['source']}: {r.get('reason')}" for r in bad) or "no live source for this asset"), sources=readings, failed_sources=bad, **extra)
        return {"status": "ok", "usd": _f(avg([r["usd"] for r in ok])), "source": "marketPrice = average of " + " + ".join(r["source"].split(" (")[0] for r in ok),
                "at": _now(), "measured": True, "sources": readings, "failed_sources": bad, "sources_used": len(ok),
                "rule": "average price = marketPrice (only sources that returned a valid, fresh, non-outlier price)", **extra}

    def spot(self, sym: str) -> dict:
        s = C.BY_KEY.get(sym.upper(), sym)
        return self._cached("spot:" + s, self.ttl, lambda: self._spot(s))

    def spots(self, syms) -> dict:
        syms = list(syms)
        self.llama_batch(), self.jup_batch()            # warm the batches once
        if self.extra:
            with ThreadPoolExecutor(max_workers=4) as ex:   # t231u: the extra batches in parallel (one call each per TTL)
                list(ex.map(lambda f: f(), (self.cg_batch, self.cb_batch, self.kraken_crypto_batch) + ((self.pyth_batch,) if PYTH_ENABLED else ())))
        if any(C.BY_SYMBOL.get(C.BY_KEY.get(str(x).upper(), x), {}).get("kraken_pair") for x in syms):
            self.kraken_batch()
        if any(C.BY_SYMBOL.get(C.BY_KEY.get(str(x).upper(), x), {}).get("fiat") for x in syms):
            self.frankfurter_batch()                     # t239u: one Frankfurter call for every fiat currency
        with ThreadPoolExecutor(max_workers=6) as ex:
            return dict(zip(syms, ex.map(self.spot, syms)))

    # ---- graphs -----------------------------------------------------------------------------------------------------------------------
    def _geckoterminal(self, mint: str, days: int) -> dict:
        pools = self.fetch(f"{GECKOTERMINAL}/networks/solana/tokens/{mint}/pools?page=1")
        data = pools.get("data") or []
        if not data:
            return failed("GeckoTerminal: no pool for this mint")
        pool = data[0]["attributes"]["address"]
        o = self.fetch(f"{GECKOTERMINAL}/networks/solana/pools/{pool}/ohlcv/day?aggregate=1&limit={days}&currency=usd&token=base")
        rows = ((o.get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
        if not rows:
            return failed("GeckoTerminal: no OHLCV for the top pool")
        rows = sorted(rows, key=lambda r: r[0])
        return {"status": "ok", "points": [[int(r[0]), _f(dnum(r[4]))] for r in rows],
                "source": f"GeckoTerminal pool OHLCV (daily close, top pool {pool[:6]}…{pool[-4:]}), {len(rows)} days", "at": _now()}

    def _fiat_history(self, s: str, days: int) -> dict:
        """t239u: daily base rate (USDDenomination / USD = 1 / Frankfurter rate) history of one fiat currency."""
        from datetime import timedelta

        def f():
            start = (datetime.now(timezone.utc).date() - timedelta(days=days)).isoformat()
            url = FIAT.FRANKFURTER_HISTORY.format(code=urllib.parse.quote(s), start=start)
            try:
                pts = FIAT.parse_history(self.fetch(url), s)
            except Exception as e:  # noqa: BLE001
                return failed(f"Frankfurter history: {type(e).__name__}: {e}")
            if not pts:
                return failed(f"Frankfurter returned no history for {s}")
            return {"status": "ok", "points": pts, "source": f"Frankfurter daily reference rates ({url}); base rate = USDDenomination / USD = 1 / rate, {len(pts)} days",
                    "at": _now()}
        return self._cached(f"fiat-hist:{s}:{days}", self.hist_ttl, f)

    def history(self, sym: str, days: int = 30) -> dict:
        s = C.BY_KEY.get(sym.upper())
        a = C.BY_SYMBOL.get(s) if s else None
        if not a:
            return failed(f"{sym} is not a supported asset")
        if a.get("fiat"):
            return self._fiat_history(a["symbol"], days)
        key = llama_key(a)
        if not key:
            return failed(f"{a['symbol']} has no market identifier on file, so there is no market price history")

        def f():
            errs = []
            url = LLAMA_CHART + urllib.parse.quote(key, safe=":") + "?" + urllib.parse.urlencode({"span": days, "period": "1d"})
            try:
                d = self.fetch(url)
                pts = d.get("coins", {}).get(key, {}).get("prices") or []
                if pts:
                    return {"status": "ok", "points": [[int(p["timestamp"]), str(p["price"])] for p in pts], "source": "DefiLlama coins chart (coins.llama.fi), daily, %d days" % days,
                            "at": _now()}
                errs.append(f"DefiLlama coins chart returned no points for {key}")
            except Exception as e:  # noqa: BLE001
                errs.append(f"DefiLlama coins chart: {type(e).__name__}: {e}")
            if a.get("mint"):
                try:
                    g = self._geckoterminal(a["mint"], days)
                    if g["status"] == "ok":
                        g["note"] = "fallback: " + errs[-1]
                        return g
                    errs.append(g["reason"])
                except Exception as e:  # noqa: BLE001
                    errs.append(f"GeckoTerminal: {type(e).__name__}: {e}")
            return failed("; ".join(errs))
        return self._cached(f"hist:{a['symbol']}:{days}", self.hist_ttl, f)

    # ---- Tokenized Stocks: live examples (not holdings) --------------------------------------------------------------------------------
    def stock_examples(self, limit: int = 12) -> dict:
        def f():
            try:
                d = self.fetch(JUP_TOKENS + "?query=xStock")
            except Exception as e:  # noqa: BLE001
                return failed(f"Jupiter token search: {type(e).__name__}: {e}")
            rows = [x for x in (d if isinstance(d, list) else []) if x.get("isVerified") and "xStock" in (x.get("name") or "")]
            rows.sort(key=lambda x: -(x.get("liquidity") or 0))
            return {"status": "ok", "source": "Jupiter token search (lite-api.jup.ag/tokens/v2/search?query=xStock), verified tokens, live", "at": _now(),
                    "label": "EXAMPLES from that live source (xStocks on Solana). They are not the owner's holdings and not a list he named.",
                    "examples": [{"symbol": x.get("symbol"), "name": x.get("name"), "mint": x.get("id"), "decimals": x.get("decimals"),
                                  "usd": None if x.get("usdPrice") is None else _f(dnum(x["usdPrice"])), "liquidity_usd": None if x.get("liquidity") is None else round(x["liquidity"])}
                                 for x in rows[:limit]]}
        return self._cached("stocks", 120, f)
