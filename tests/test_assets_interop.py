"""t198u / t200u: the 42 supported assets, live-only prices (recorded REAL responses, not invented numbers), InstilledInteroperability paper model."""
import json
import urllib.error
from decimal import Decimal
from pathlib import Path

import pytest

from encreaze_app import assets as AS
from encreaze_app import config as C
from encreaze_app import interop as I
from encreaze_app.prices import PriceBook, avg
from pbot.ledger import Ledger

REC = Path(__file__).parent / "recorded"
LLAMA = json.loads((REC / "llama-prices-2026-12-15.json").read_text())["coins"]
JUPG = json.loads((REC / "jup-price-given-mints-2026-12-15.json").read_text())["data"]
VEN = json.loads((REC / "btc-venues-2026-12-15.json").read_text())["venues"]

OWNER_ORDER = ["BTC", "ETH", "SOL", "BNB", "LINK", "XLM", "pBOT", "ALLHAIL", "PE", "PUMP", "TEEF", "mg", "GBZS", "GUAPI", "USDC", "USDT", "byWHO", "CRO", "PI", "ONDO",
               "TOKENIZED-STOCKS", "JUP", "UNI", "GRAM", "PEPE", "AAVE", "CAKE", "ASTER", "ARB", "EURC", "PYUSD", "DAI", "XAUt", "PAXG", "XMR", "USDD", "TUSD", "HYPE", "BCH",
               "ETC", "SHIB", "ZEC"]
GIVEN = {"ALLHAIL": "FZa5SU5piBXKsjiwfpMemsjM1ipekXrVwjnYJtxjpump", "PE": "2mUVzjZkV1hhubR47tuFGyQp44ucSttX29C3WJRTpump", "TEEF": "9BjKy1WNsi8ddk8XmYQH493gZJd5X3NFA845Gw6cpump",
         "mg": "7d3saiQ1yWw3Sf2vbuafHePsSVLZrJFKQz4Tp94Ppump", "GBZS": "C5cGHzFBVpVtdER8ap5hbQUtsURBC5MEzVqvzAEZn3T2", "GUAPI": "2P7zv6dNzC5axCmvhkvfgubcfmBto2JdvftDCkBmpump",
         "byWHO": "CPVtH4PhzpeBzbbYUhuLjR8C4LY1rHb1NThikiCqpump"}


class RecordedFetch:
    """Serves REAL responses recorded on 2026-12-15; anything not recorded raises (= source failed)."""

    def __init__(self):
        self.calls = []

    def __call__(self, url, timeout=20):
        self.calls.append(url)
        if "coins.llama.fi/prices/current/" in url:
            keys = url.split("/prices/current/")[1].split(",")
            return {"coins": {k: LLAMA[k] for k in keys if k in LLAMA}}
        if "price/v3" in url:
            ids = url.split("ids=")[1].split(",")
            return {m: JUPG[m] for m in ids if m in JUPG}
        for name, frag in (("okx", "okx.com"), ("coinbase", "coinbase.com"), ("kraken", "kraken.com"), ("cryptocom", "crypto.com"), ("aster", "asterdex"),
                           ("pionex", "pionex"), ("binance_us", "binance.us"), ("binance", "api.binance.com")):
            if frag in url:
                v = VEN[name]
                if isinstance(v, dict) and "_err" in v:
                    raise urllib.error.HTTPError(url, 451, "", {}, None)
                if "BTC" not in url and "XBT" not in url:
                    raise urllib.error.HTTPError(url, 400, "Bad Request", {}, None)
                return v
        raise OSError("not recorded: " + url.split("?")[0])


class NoMarket:
    def spot_usd(self, s):
        raise RuntimeError("market not used in this test")

    def backing_quote(self, s):
        raise RuntimeError("backing NAV not recorded")


@pytest.fixture
def pb():
    return PriceBook(NoMarket(), fetch=RecordedFetch(), ttl=0, hist_ttl=0, fail_ttl=0)


def test_owner_42_in_his_order_then_ecosystem_assets():
    syms = [a["symbol"] for a in C.SUPPORTED]
    assert syms[:42] == OWNER_ORDER and len(OWNER_ORDER) == 42
    assert syms[42:49] == ["USDY", "USYC", "OUSG", "MSOL", "JITOSOL", "BONK", "WIF"]   # t205u: individual tokenized stocks follow (grouped under #21)
    assert [a["order"] for a in C.SUPPORTED] == list(range(1, 50 + len(C.STOCK_SYMBOLS) + len(C.FIAT_SYMBOLS) + len(C.EXTRA_BACKING_SYMBOLS)))   # t239u: + fiat currencies from Frankfurter
    assert C.BY_SYMBOL["TOKENIZED-STOCKS"]["category"] and C.BY_SYMBOL["TOKENIZED-STOCKS"]["mint"] is None


def test_given_mints_kept_exactly_and_verification_recorded():
    for s, m in GIVEN.items():
        assert C.BY_SYMBOL[s]["mint"] == m
    for s in ("ALLHAIL", "PE", "TEEF", "mg", "GBZS"):
        assert AS.GIVEN_MINTS[s]["verified"] and AS.GIVEN_MINTS[s]["decimals"] == 6
    for s in ("GUAPI", "byWHO"):
        assert C.BY_SYMBOL[s]["mint_verified"] is False and "UNVERIFIED" in C.BY_SYMBOL[s]["verification"]
    v = json.loads((C.ROOT / "research" / "solana-mints-verification.json").read_text())["mints"]
    assert v["GUAPI"]["rpc_exists"] is False and v["GBZS"]["rpc_exists"] is True and v["GBZS"]["rpc_decimals"] == 6


def test_registry_holds_no_prices_and_no_contract_mock_numbers():
    for a in C.SUPPORTED:
        assert not any(k in a for k in ("price", "usd", "price_usd", "balance"))
    src = "".join(p.read_text() for p in (C.ROOT / "encreaze_app").glob("*.py")) + "".join(p.read_text(errors="ignore") for p in (C.ROOT / "web").rglob("*.*"))   # t202u: web/ now holds PNG logos
    for mock in ("100 * 10**6", "105 * 10**6", "110 * 10**6", "fetchCoinMarketCapPrice", "1000000 * 10**6"):
        assert mock not in src


def test_live_prices_from_recorded_real_responses(pb):
    btc = pb.spot("BTC")
    assert btc["status"] == "ok" and Decimal(btc["usd"]) == Decimal(str(LLAMA["coingecko:bitcoin"]["price"]))
    g = pb.spot("GBZS")
    assert g["status"] == "ok" and Decimal(g["usd"]) == Decimal(str(JUPG[GIVEN["GBZS"]]["usdPrice"])).quantize(Decimal(g["usd"]))
    assert any(f["source"].startswith("DefiLlama") for f in g["failed_sources"])          # failed source named, left out of the average
    gu = pb.spot("GUAPI")
    assert gu["status"] == "SOURCE FAILED" and "Jupiter" in gu["reason"] and "DefiLlama" in gu["reason"]
    assert pb.spot("TOKENIZED-STOCKS")["status"] == "category"
    gram = pb.spot("GRAM")
    assert gram["status"] == "SOURCE FAILED" or gram["usd"]          # gram id was not in the first recording; either way nothing is invented


def test_average_rule():
    assert avg(["1", "3"]) == Decimal(2)


def test_unpriced_asset_excluded_from_total(app):
    app.record_receive({"asset": "GUAPI", "units": "1000"})       # app fixture: GUAPI has no price source answering
    h = app.holdings()
    assert h["total_usd"] == "0" and not h["complete"] and h["incomplete"][0]["symbol"] == "GUAPI"


# ---- InstilledInteroperability ---------------------------------------------------------------------------------------------------------
def test_address_checks():
    assert I.check_address("bitcoin", "1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa")[0]
    assert I.check_address("bitcoin", "BC1QW508D6QEJXTDG4Y5R3ZARVARY0C5XW7KV8F3T4")[0]
    assert not I.check_address("bitcoin", "1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNb")[0]
    assert I.check_address("stellar", "GA5ZSEJYB37JRC5AVCIA5MOP4RHTM335X2KGX3IHOJAPP5RE34K4KZVN")[0]
    assert not I.check_address("stellar", "GA5ZSEJYB37JRC5AVCIA5MOP4RWTPBTVCQQ7WE3OTOD4FD5BMZXXIR4C")[0]   # bad CRC
    assert I.check_address("ethereum", "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48")[0]
    assert I.check_address("solana", C.RECEIVE_ADDRESS)[0]
    assert not I.check_address("chainlink-cre", "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48")[0]


def test_secret_detection():
    import os
    phrase = " ".join(["abandon"] * 11 + ["about"])                  # the public BIP-39 test vector
    assert I.looks_secret(phrase)
    assert I.looks_secret(os.urandom(32).hex())
    n = int.from_bytes(os.urandom(64), "big")
    b58 = ""
    while n:
        n, r = divmod(n, 58)
        b58 = I.B58[r] + b58
    assert I.looks_secret(b58)
    assert I.looks_secret("S" + "A" * 55)
    assert I.looks_secret("[" + ",".join(["1"] * 64) + "]")
    assert I.looks_secret(C.RECEIVE_ADDRESS) is None and I.looks_secret("0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48") is None


def test_usdc_multichain_locations():
    locs = {l["chain"]: l for l in I.locations("USDC")}
    assert set(locs) == {"solana", "ethereum", "bnb", "arbitrum", "cronos", "stellar"}
    assert locs["ethereum"]["token_address"] == "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48" and locs["bnb"]["decimals"] == 18
    assert locs["stellar"]["token_address"].endswith("GA5ZSEJYB37JRC5AVCIA5MOP4RHTM335X2KGX3IHOJAPP5RE34K4KZVN")
    btc = {l["chain"] for l in I.locations("BTC")}
    assert btc == {"bitcoin", "solana"}


def test_aggregate_btc_from_recorded_tickers(pb):
    def post(url, body, timeout=12):
        raise OSError("eth rpc not recorded")
    io = I.Interop(pb, fetch=RecordedFetch(), post=post, ttl=0)
    r = io.aggregate("BTC")
    by = {q["venue"]: q for q in r["quotes"]}
    assert by["Binance"]["status"] == "not connected"
    assert by["Coinbase"]["status"] == "ok" and by["Coinbase"]["usd"] == VEN["coinbase"]["data"]["amount"]
    assert by["Chainlink Data Feed"]["status"] == "failed"                       # failed source reported, not filled
    ok = [q for q in r["quotes"] if q["status"] == "ok"]
    assert r["responded"] == len(ok) >= 5
    assert Decimal(r["market_price_usd"]) == avg([q["usd"] for q in ok])
    assert Decimal(r["best_buy"]["usd"]) == min(Decimal(q["usd"]) for q in ok)
    assert {n["venue"] for n in r["not_connected"]} >= {"Uniswap", "Zerion", "pump.fun", "ult"}


def test_route_bounce_swap_and_record(tmp_path, pb):
    io = I.Interop(pb, fetch=RecordedFetch(), ledger=Ledger(tmp_path / "interop-paper.jsonl"), ttl=0)
    pb.spot = lambda s: {"status": "ok", "usd": {"BTC": "50000", "USDC": "1", "GBZS": "0.000002"}[s], "source": "test"}   # isolate routing arithmetic
    r = io.route({"chain": "solana", "asset": "GBZS", "units": "1000"})
    assert r["decision"] == "ROUTED" and r["token_address"] == GIVEN["GBZS"] and r["destination"]["address"] == C.RECEIVE_ADDRESS and r["recorded"] and r["onchain"] is False
    b = io.route({"chain": "ethereum", "asset": "BTC", "units": "0.1", "dry_run": True})
    assert b["decision"] == "BOUNCE" and not b["recorded"]
    sw = io.route({"chain": "ethereum", "asset": "BTC", "units": "0.1", "mode": "swap_to_usdc", "dry_run": True})
    assert Decimal(sw["usdc_out"]) == 5000 and sw["usdc_token_address"] == "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48" and sw["decision"] == "SWAP_TO_USDC_HELD_NO_ADDRESS"
    sw2 = io.route({"chain": "ethereum", "asset": "BTC", "units": "0.1", "mode": "swap_to_usdc", "dry_run": True}, {"ethereum": "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"})
    assert sw2["decision"] == "SWAP_TO_USDC" and sw2["destination"]["whose"].startswith("your connected")
    with pytest.raises(ValueError):
        io.route({"chain": "chainlink-cre", "asset": "BTC", "units": "1"})
    assert len(io.records()) == 1 and Ledger(tmp_path / "interop-paper.jsonl").verify_chain()


def test_route_refuses_without_live_price(tmp_path, pb):
    io = I.Interop(pb, fetch=RecordedFetch(), ledger=Ledger(tmp_path / "i.jsonl"), ttl=0)
    with pytest.raises(RuntimeError):
        io.route({"chain": "solana", "asset": "GUAPI", "units": "5", "mode": "swap_to_usdc"})
    assert io.records() == []


def test_protection_quote_universal(pb):
    io = I.Interop(pb, fetch=RecordedFetch(), ttl=0)
    q = io.protection_quote("BTC", "0.01")
    assert q["eligible"] and Decimal(q["principal_usd"]) == (Decimal("0.01") * Decimal(pb.spot("BTC")["usd"])).quantize(Decimal("0.00000001"))
    assert [b["backing"] for b in q["backing_options"]] == list(C.AC.BACKINGS) and q["enable_fee_usd"] == "20"
    assert io.protection_quote("GUAPI", "1")["eligible"] is False
