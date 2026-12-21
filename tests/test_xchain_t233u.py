"""t233u: xStocks on every chain + cross-chain paper swaps, deposits and contract deposits ($USDC is the common denominator).

Catalog tests read the real catalog built live from the public xStocks API (research/t233u/xstocks-catalog.json). Every price used in the action
tests below is an OFFLINE TEST FIXTURE (labelled source "fixture"), never shown on the site: the site itself only uses live sources and says
"unavailable" when they fail. Paper only: nothing here is signed, sent, bridged or sold on-chain."""
import json
import re
import threading
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

import pytest

from encreaze_app import config as C
from encreaze_app import guard as G
from encreaze_app import xchain as X
from encreaze_app import zeropoint as Z
from encreaze_app.core import SiteError
from test_accounts_t205u import Client
from test_launch_t227u import serve

ROOT = Path(__file__).resolve().parents[1]
FIX = {"USDC": "1", "SOL": "100", "ETH": "2000", "LINK": "10", "AAPLx": "300", "TSLAx": "400", "BONK": "0.00002"}   # offline fixtures


class StubPrices:
    """Fixture PriceBook stand-in: fixed prices for FIX, 'unavailable' for anything else (exactly what the site shows when sources fail)."""
    def __init__(self, fix=None):
        self.fix = dict(FIX if fix is None else fix)

    def spot(self, s):
        if s in self.fix:
            return {"status": "ok", "usd": self.fix[s], "source": "fixture", "at": "t"}
        return {"status": "SOURCE FAILED", "reason": "fixture: every source failed"}

    def spots(self, syms):
        return {s: self.spot(s) for s in syms}


def xfetch(prices, liquidity=50000, fail=()):
    """Offline fixture for XPrice: xStocks price-data, Jupiter v3 and Kraken answers built from 'prices' (symbol -> (xstocks, jupiter, kraken))."""
    by_mint = {a["deployments"].get("solana"): s for s, a in X.xstocks().items()}
    calls = []
    def f(url, timeout=15):
        calls.append(url)
        if any(x in url for x in fail):
            raise OSError("fixture: down")
        if "/price-data" in url:
            s = url.split("/assets/")[1].split("/")[0]
            v = (prices.get(s) or (None,))[0]
            return {"quote": v} if v is not None else {}
        if "price/v3" in url:
            m = url.split("ids=")[1]
            v = (prices.get(by_mint.get(m)) or (None, None))[1]
            return {m: {"usdPrice": v, "liquidity": liquidity}} if v is not None else {}
        if "kraken" in url:
            s = url.split("pair=")[1][:-3]
            v = (prices.get(s) or (None, None, None))[2]
            return {"error": [], "result": {s + "USD": {"c": [str(v), "1"]}}} if v is not None else {"error": ["EQuery:Unknown asset pair"]}
        raise AssertionError(url)
    f.calls = calls
    return f


def pick(n=2, chains=("ethereum", "bnb", "solana")):
    """Real catalog xStocks that are not in the earlier registry, deployed on the given chains and tradable."""
    out = [s for s, a in X.xstocks().items() if s not in C.BY_SYMBOL and not a["halted"] and "Issuance" in a["operations"] and all(c in a["deployments"] for c in chains)]
    return out[:n]


@pytest.fixture
def xapp(app):
    s1, s2 = pick(2)
    app.prices = StubPrices()
    app._xchain = X.XChain(app, X.XPrice(fetch=xfetch({s1: ("50", "50.5", None), s2: ("20", None, "20.2")}), ttl=0), checks=checks())
    app.S1, app.S2 = s1, s2
    return app


def bal(app):
    return app.wallet.balances()


def conf(fn, body):
    """t234u: the user's flow: show the live quote first (preview), then execute exactly that quote."""
    r = fn({**body, "dry_run": True})
    assert r["recorded"] is False
    return fn({**body, **({"quote_id": r["quote_id"]} if r.get("quote_id") else {})})


def fake_rpc(url, method, params, timeout=10):
    assert method == "eth_gasPrice"
    return hex(2 * 10 ** 9)                                                              # fixture: 2 gwei


def fake_ds(liq=None):
    def f(url, timeout=15):
        if "/solana/" in url and liq is not None:
            return [{"dexId": "raydium", "liquidity": {"usd": liq}}]
        return []
    return f


def checks(liq=250000):
    return X.MarketChecks(rpc=fake_rpc, fetch=fake_ds(liq), ttl=0)


# ---- the real catalog ---------------------------------------------------------------------------------------------------------------------
def test_catalog_is_the_full_live_xstocks_list_on_every_chain():
    raw = json.loads((ROOT / "research/t233u/xstocks-catalog.json").read_text())
    cat = X.xstocks()
    assert raw["count"] == len(cat) == len(raw["assets"]) >= 1000
    assert raw["source"].startswith("https://api.xstocks.fi/api/v2/public/assets") and raw["networks_unmapped"] == []
    assert len({s.upper() for s in cat}) == len(cat)                                    # case-insensitive symbols stay unique
    for s, a in cat.items():
        assert s.endswith("x") and "xStock" in a["name"] and set(a["deployments"]) <= set(X.CHAINS)
        for ch, addr in a["deployments"].items():
            fam = X.CHAINS[ch]["family"]
            assert (re.fullmatch(r"0x[0-9a-fA-F]{40}", addr) if fam == "evm" else len(addr) >= 32), (s, ch, addr)
    per = X.chains_summary()
    assert per["solana"]["xstocks"] == per["ethereum"]["xstocks"] == len(cat)
    assert sum(1 for ch in per if per[ch]["xstocks"]) == 12                            # the 12 networks xStocks deploys on
    assert per["cronos"]["xstocks"] == 0 and per["bitcoin"]["xstocks"] == 0              # not deployed there -> not supported there


def test_earlier_23_solana_xstocks_match_the_catalog_and_are_now_on_every_listed_chain():
    cat = X.xstocks()
    for s in C.STOCK_SYMBOLS:
        assert cat[s]["deployments"]["solana"] == C.BY_SYMBOL[s]["mint"], s             # same real mint as the earlier registry
        assert len(X.locations(s)) >= 9, s
        assert X.key(s, "solana") == s and X.key(s, "ethereum") == s + "@ethereum"


def test_sample_contracts_were_read_back_on_chain():
    rb = json.loads((ROOT / "research/t233u/onchain-readback.json").read_text())
    assert rb["readback"] and all(r["status"] == "ok" for r in rb["readback"])
    aapl = {r["chain"]: r for r in rb["readback"] if r["kind"] == "xstock" and r["symbol"] == "AAPLx"}
    assert set(aapl) == {"ethereum", "bnb", "arbitrum", "optimism", "mantle", "ink", "hyperevm", "monad", "xlayer"}
    assert all(r["symbol"] == "AAPLx" for r in aapl.values())
    ids = rb["eth_chainId"]
    for ch, v in ids.items():
        assert v == X.CHAINS[ch]["evm_chain_id"], ch                                   # chain ids read live match the registry
    assets = [r for r in rb["readback"] if r["kind"] == "asset"]
    assert len(assets) >= 40


def test_multichain_existing_assets_only_where_a_real_source_lists_them():
    link = X.locations("LINK")
    assert {"ethereum", "arbitrum", "bnb", "optimism", "solana"} <= set(link) and all(v["token_address"] for v in link.values())
    assert set(X.locations("USDC")) >= {"solana", "ethereum", "bnb", "arbitrum", "cronos", "stellar"}
    assert X.locations("HYPE") == {}                                                    # Hyperliquid is not a supported chain here: nothing invented
    assert "bitcoin" in X.locations("BTC") and X.locations("BTC")["bitcoin"]["token_address"] == "native coin"
    assert X.resolve("pbot") is None and X.resolve("TOKENIZED-STOCKS") is None and X.resolve("nope-token") is None
    assert X.resolve("$aaplx") == "AAPLx" and X.resolve(pick(1)[0].lower()) == pick(1)[0]


def test_position_keys_round_trip():
    for s, ch in (("LINK", "ethereum"), ("LINK", "arbitrum"), ("AAPLx", "solana"), ("AAPLx", "bnb"), ("BTC", "solana"), (pick(1)[0], "solana")):
        k = X.key(s, ch)
        assert X.parse_key(k) == (s, ch)
    assert X.key("USDC", "bnb") == X.key("USDC", "solana") == "USDC"                   # one USDC balance links every chain


# ---- prices: average of the live sources that answered, never a mock --------------------------------------------------------------------
def test_xprice_averages_only_valid_sources_and_reports_unavailable():
    s1, s2, s3 = pick(3)
    xp = X.XPrice(fetch=xfetch({s1: ("100", "102", "101"), s2: ("10", "30", None)}), ttl=0)
    r = xp.spot(s1)
    assert r["status"] == "ok" and r["sources_used"] == 3 and Decimal(r["usd"]) == Decimal("101")
    r2 = xp.spot(s2)                                                                      # two sources 200 % apart: disputed -> unavailable
    assert r2["status"] == "unavailable" and "usd" not in r2 and "disagree" in r2["reason"]
    r3 = xp.spot(s3)                                                                      # no source answers -> unavailable, nothing filled in
    assert r3["status"] == "unavailable" and "usd" not in r3
    thin = X.XPrice(fetch=xfetch({s1: ("100", "250", None)}, liquidity=5), ttl=0).spot(s1)
    assert thin["status"] == "ok" and thin["sources_used"] == 1 and any("thin liquidity" in (x.get("reason") or "") for x in thin["sources"])
    down = X.XPrice(fetch=xfetch({s1: ("100", "100", "100")}, fail=("xstocks", "jup", "kraken")), ttl=0).spot(s1)
    assert down["status"] == "unavailable" and "usd" not in down
    bad = X.XPrice(fetch=xfetch({s1: ("1e999", "abc", None)}), ttl=0).spot(s1)          # tampered numbers are rejected by the data guards
    assert bad["status"] == "unavailable"


# ---- paper execution ---------------------------------------------------------------------------------------------------------------------
def test_same_chain_swap_runs_through_usdc_in_two_legs(xapp):
    xapp.record_receive({"asset": "USDC", "units": "1000"})
    r = conf(xapp.swap, {"from_asset": "USDC", "from_chain": "ethereum", "to_asset": xapp.S1, "to_chain": "ethereum", "units": "100.5"})
    assert r["recorded"] and r["out_asset"] == xapp.S1 + "@ethereum" and Decimal(r["out_units"]) == Decimal("2") and r["cross_chain"] is False
    r = conf(xapp.xchain_swap, {"from_asset": xapp.S1, "from_chain": "ethereum", "to_asset": "AAPLx", "to_chain": "ethereum", "units": "1"})
    assert len(r["seqs"]) == 2 and r["usdc_leg"] == "50.25" and r["out_asset"] == "AAPLx@ethereum"
    legs = r["quote"]["legs"]
    assert legs[0]["for"] == "USDC" and legs[1]["sell"] == "USDC" and r["quote"]["common_denominator"] == "USDC"
    b = bal(xapp)
    assert b[xapp.S1 + "@ethereum"] == Decimal(1) and b["USDC"] == Decimal("899.5") and b["AAPLx@ethereum"] == Decimal("0.1675")


def test_swap_is_possible_on_every_chain_the_asset_is_listed_on(xapp):
    xapp.record_receive({"asset": "USDC", "units": "100000"})
    chains = sorted(X.xstocks()[xapp.S1]["deployments"])
    assert len(chains) >= 11
    for ch in chains:
        r = conf(xapp.xchain_swap, {"from_asset": "USDC", "from_chain": ch, "to_asset": xapp.S1, "to_chain": ch, "units": "100.5"})
        assert r["recorded"] and r["out_asset"] == X.key(xapp.S1, ch) and Decimal(r["out_units"]) == Decimal(2), ch
    assert all(bal(xapp)[X.key(xapp.S1, ch)] == Decimal(2) for ch in chains)


def test_cross_chain_swap_links_chains_through_usdc(xapp):
    xapp.record_receive({"asset": "USDC", "units": "1000"})
    conf(xapp.xchain_swap, {"from_asset": "USDC", "from_chain": "solana", "to_asset": xapp.S1, "to_chain": "solana", "units": "505"})
    r = conf(xapp.xchain_swap, {"from_asset": xapp.S1, "from_chain": "solana", "to_asset": xapp.S2, "to_chain": "bnb", "units": "4"})
    assert r["cross_chain"] and r["in_asset"] == xapp.S1 + "@solana" and r["out_asset"] == xapp.S2 + "@bnb"
    assert Decimal(r["usdc_leg"]) == Decimal("201") and Decimal(r["out_units"]) == Decimal("201") / Decimal("20.1")
    r = xapp.xchain_swap({"from_asset": "LINK", "from_chain": "arbitrum", "to_asset": "TSLAx", "to_chain": "ethereum", "units": "1", "dry_run": True}) \
        if bal(xapp).get("LINK@arbitrum") else None
    assert r is None                                                                     # no LINK on Arbitrum yet -> nothing to swap
    with pytest.raises(SiteError) as e:
        conf(xapp.xchain_swap, {"from_asset": "LINK", "from_chain": "arbitrum", "to_asset": "TSLAx", "to_chain": "ethereum", "units": "1"})
    assert e.value.code == "INSUFFICIENT_PAPER_BALANCE"


def test_refusals_record_nothing(xapp):
    xapp.record_receive({"asset": "USDC", "units": "100"})
    n0 = len(xapp.wallet.records())
    cases = [({"from_asset": "USDC", "from_chain": "ethereum", "to_asset": xapp.S1, "to_chain": "cronos", "units": "1"}, "NOT_ON_CHAIN"),
             ({"from_asset": "USDC", "from_chain": "ethereum", "to_asset": "DAI", "to_chain": "ethereum", "units": "1"}, "PRICE_UNAVAILABLE"),
             ({"from_asset": "USDC", "from_chain": "ethereum", "to_asset": "nope", "to_chain": "ethereum", "units": "1"}, "UNSUPPORTED_ASSET"),
             ({"from_asset": "USDC", "from_chain": "mars", "to_asset": xapp.S1, "to_chain": "ethereum", "units": "1"}, "UNSUPPORTED_CHAIN"),
             ({"from_asset": "USDC", "from_chain": "ethereum", "to_asset": xapp.S1, "to_chain": "ethereum", "units": "1000"}, "INSUFFICIENT_PAPER_BALANCE"),
             ({"from_asset": "USDC", "from_chain": "ethereum", "to_asset": "USDC", "to_chain": "bnb", "units": "1"}, "BAD_REQUEST")]
    halted = next(s for s, a in X.xstocks().items() if a["halted"])
    cases.append(({"from_asset": "USDC", "from_chain": "ethereum", "to_asset": halted, "to_chain": "ethereum", "units": "1"}, "TRADING_HALTED"))
    for body, code in cases:
        with pytest.raises(SiteError) as e:
            conf(xapp.xchain_swap, body)                                                 # the preview itself refuses: nothing is shown or recorded
        assert e.value.code == code, (body, e.value.code)
    assert len(xapp.wallet.records()) == n0


def test_cross_chain_deposit_sells_any_token_to_usdc(xapp):
    r = conf(xapp.xchain_deposit, {"asset": xapp.S1, "chain": "monad", "units": "2"})
    assert r["recorded"] and r["deposit_key"] == xapp.S1 + "@monad" and r["usdc_credited"] == "100.5" and r["usdc_balance_after"] == "100.5"
    assert r["deposit_address"] is None and "none is invented" in r["deposit_address_note"]
    r = conf(xapp.xchain_deposit, {"asset": "LINK", "chain": "arbitrum", "units": "3"})
    assert r["usdc_credited"] == "30" and Decimal(r["usdc_balance_after"]) == Decimal("130.5")
    r = conf(xapp.xchain_deposit, {"asset": "USDC", "chain": "stellar", "units": "5"})          # USDC itself: no sale
    assert r["quote"]["status"] == "no sale needed" and Decimal(r["usdc_balance_after"]) == Decimal("135.5")
    b = bal(xapp)
    assert b.get(xapp.S1 + "@monad") == 0 and b.get("LINK@arbitrum") == 0 and b["USDC"] == Decimal("135.5")
    evs = [e["event"] for e in xapp.wallet.records()]
    assert evs == ["WALLET_RECEIVE", "WALLET_SWAP", "WALLET_RECEIVE", "WALLET_SWAP", "WALLET_RECEIVE"]
    assert all(e.get("onchain") is False or e.get("sent") is False for e in xapp.wallet.records())
    with pytest.raises(SiteError) as e:
        conf(xapp.xchain_deposit, {"asset": "DAI", "chain": "ethereum", "units": "1"})        # price unavailable -> refused, nothing recorded
    assert e.value.code == "PRICE_UNAVAILABLE" and len(xapp.wallet.records()) == 5
    with pytest.raises(SiteError) as e:
        conf(xapp.xchain_deposit, {"asset": "USDC", "chain": "bitcoin", "units": "1"})
    assert e.value.code == "NOT_ON_CHAIN"


def test_contract_deposit_any_asset_then_farm_stake_and_pbot(xapp):
    r = conf(xapp.contract_deposit, {"asset": "ETH", "chain": "ethereum", "units": "0.05", "program": "farm"})
    assert r["usdc_credited"] == "100" and r["continued"] and r["program_result"]["recorded"] and r["program_result"]["asset_in"] == "USDC"
    r = conf(xapp.contract_deposit, {"asset": xapp.S2, "chain": "bnb", "units": "3", "program": "stake"})
    assert r["continued"] and r["program_result"]["product"] == "stake"
    r = conf(xapp.contract_deposit, {"asset": "SOL", "chain": "solana", "units": "0.2", "program": "pbot"})
    assert r["continued"] and r["program_result"]["recorded"] and r["program_result"]["pay_asset"] == "USDC"
    assert bal(xapp)["USDC"] == 0                                                        # every USDC went on into its program
    d = xapp.contract_deposit({"asset": "LINK", "chain": "optimism", "units": "1", "program": "farm", "dry_run": True})
    assert d["recorded"] is False and "would go into protected farm" in d["then"]
    with pytest.raises(SiteError) as e:
        conf(xapp.contract_deposit, {"asset": "LINK", "chain": "optimism", "units": "1", "program": "lottery"})
    assert e.value.code == "BAD_REQUEST"


def test_contract_deposit_keeps_usdc_when_the_program_refuses(xapp, monkeypatch):
    def refuse(kind, body):
        raise SiteError(422, "GUARDRAILS_REFUSED", "fixture guardrail")
    monkeypatch.setattr(xapp, "farm_deposit", refuse)
    r = conf(xapp.contract_deposit, {"asset": "LINK", "chain": "ethereum", "units": "2", "program": "farm"})
    assert r["recorded"] and r["continued"] is False and r["program_refused"]["code"] == "GUARDRAILS_REFUSED"
    assert bal(xapp)["USDC"] == Decimal(20) and "stays in your USDC balance" in r["note"]


def test_holdings_count_cross_chain_positions_and_list_unpriced_ones(xapp):
    xapp.record_receive({"asset": "USDC", "units": "1000"})
    conf(xapp.xchain_swap, {"from_asset": "USDC", "from_chain": "ink", "to_asset": xapp.S1, "to_chain": "ink", "units": "100.5"})
    h = xapp.holdings()
    pos = {p["key"]: p for p in h["cross_chain_positions"]}
    assert pos[xapp.S1 + "@ink"]["usd"] == "100.50" and h["breakdown"]["cross_chain_positions_usd"] == "100.5"
    xapp._xchain.xp = X.XPrice(fetch=xfetch({}), ttl=0)                                  # every source fails now
    h2 = xapp.holdings()
    assert any(i["symbol"] == xapp.S1 + "@ink" for i in h2["incomplete"]) and h2["breakdown"]["cross_chain_positions_usd"] == "0"
    assert {p["key"]: p for p in h2["cross_chain_positions"]}[xapp.S1 + "@ink"]["usd"] is None


def test_concurrent_cross_chain_swaps_never_overdraw(xapp):
    xapp.record_receive({"asset": "USDC", "units": "1005"})
    def one(i):
        try:
            conf(xapp.xchain_swap, {"from_asset": "USDC", "from_chain": "solana", "to_asset": xapp.S1, "to_chain": ["bnb", "ethereum", "monad"][i % 3], "units": "100.5"})
            return 1
        except SiteError as e:
            assert e.code == "INSUFFICIENT_PAPER_BALANCE"
            return 0
    with ThreadPoolExecutor(16) as ex:
        ok = sum(ex.map(one, range(40)))
    assert ok == 10 and bal(xapp)["USDC"] == 0


# ---- HTTP: login, idempotency, error scenarios, zeropointLuck ------------------------------------------------------------------------------
@pytest.fixture
def site(tmp_path, mk, fetch, monkeypatch):
    s1, s2 = pick(2)
    monkeypatch.setattr(X, "XPRICE", X.XPrice(fetch=xfetch({s1: ("50", None, None), s2: ("20", None, None)}), ttl=0))
    monkeypatch.setattr(X, "CHECKS", checks())
    s, base, pool, auth = serve(tmp_path, mk, fetch, limits={"account_write": (6000, 6000), "account_live": (6000, 6000)})
    yield base, pool, auth, s1, s2
    s.shutdown()
    s.server_close()


def post(c, path, body, key=None):
    h = {"Cookie": c.cookie, "Content-Type": "application/json", "X-Encreaze": "paper"}
    if key:
        h["Idempotency-Key"] = key
    req = urllib.request.Request(c.base + path, data=json.dumps(body).encode(), headers=h, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def test_http_xchain_routes_need_login_and_answer_with_scenarios(site):
    base, pool, auth, s1, s2 = site
    for p in ("/api/xchain/chains", "/api/xchain/assets", "/api/xchain/asset?symbol=AAPLx", "/api/xchain/positions"):
        assert Client(base).call(p)[0] == 401
    c = Client(base).signup_login("xc-t233u@example.com")
    st, d = c.call("/api/xchain/chains")
    assert st == 200 and d["chains"]["ethereum"]["xstocks"] == d["catalog"]["count"] and d["common_denominator"] == "USDC"
    st, d = c.call("/api/xchain/assets?q=apple&kind=xstock")
    assert st == 200 and any(r["symbol"] == "AAPLx" for r in d["rows"])
    st, d = c.call("/api/xchain/assets?chain=tron&kind=xstock&limit=100")
    assert st == 200 and d["total"] == X.chains_summary()["tron"]["xstocks"] and all("tron" in r["chains"] for r in d["rows"])
    st, d = c.call("/api/xchain/asset?symbol=" + s1)
    assert st == 200 and d["price"]["status"] == "ok" and len(d["chains"]) >= 11
    assert c.call("/api/xchain/assets?limit=x")[0] == 400
    for path, body, scen, code in [
        ("/api/xchain/swap", {"from_asset": "USDC", "from_chain": "ethereum", "to_asset": s1, "to_chain": "cronos", "units": "1", "dry_run": True}, "cross_chain", "NOT_ON_CHAIN"),
        ("/api/xchain/deposit", {"asset": "DAI", "chain": "ethereum", "units": "1", "dry_run": True}, "cross_chain_deposit", "PRICE_UNAVAILABLE"),
        ("/api/xchain/swap", {"from_asset": "USDC", "from_chain": "ethereum", "to_asset": s1, "to_chain": "bnb", "units": "1"}, "cross_chain", "QUOTE_NOT_SHOWN"),
        ("/api/contracts/deposit", {"asset": s1, "chain": "ethereum", "units": "1", "program": "nope"}, "contract_deposit", "BAD_REQUEST"),
    ]:
        st, r = post(c, path, body)
        e = r["error"]
        assert st >= 400 and e["code"] == code and e["scenario"] == scen and e["recorded"] is False and len(e["fallback"]) > 10, (path, e)
        assert not ({"usd", "price", "total_usd"} & set(e))


def test_http_cross_chain_deposit_and_swap_apply_once_with_zeropoint_score(site):
    base, pool, auth, s1, s2 = site
    c = Client(base).signup_login("xc2-t233u@example.com")
    st, pv = post(c, "/api/xchain/deposit", {"asset": s1, "chain": "ethereum", "units": "4", "dry_run": True})
    assert st == 200 and pv["route"] == f"ethereum[{s1}] => $USDC" and pv["checks"]["gas"][0]["gas_price_gwei"] == "2"
    body = {"asset": s1, "chain": "ethereum", "units": "4", "quote_id": pv["quote_id"]}
    st, r = post(c, "/api/xchain/deposit", body, key="dep-t233u-0001")
    assert st == 200 and r["recorded"] and r["zeropoint_luck"]["blocks"] is False and r["zeropoint_luck"]["mode"] == "score"
    st2, r2 = post(c, "/api/xchain/deposit", body, key="dep-t233u-0001")
    assert st2 == 200 and r2.get("replayed") is True
    app = pool.for_account(auth.account_id("xc2-t233u@example.com"))
    usdc = app.wallet.balances()["USDC"]
    assert usdc > 0 and len([e for e in app.wallet.records() if e["event"] == "WALLET_RECEIVE"]) == 1
    sw = {"from_asset": "USDC", "from_chain": "solana", "to_asset": s2, "to_chain": "bnb", "units": str(usdc)}
    st, r = post(c, "/api/swap", sw, key="swp-t233u-0000")
    assert st == 428 and r["error"]["code"] == "QUOTE_NOT_SHOWN" and r["error"]["recorded"] is False
    st, pv = post(c, "/api/swap", {**sw, "dry_run": True})
    assert st == 200 and pv["route"] == f"solana[USDC] => $USDC => bnb[{s2}]"
    st, r = post(c, "/api/swap", {**sw, "quote_id": pv["quote_id"]}, key="swp-t233u-0001")
    assert st == 200 and r["cross_chain"] and r["route"] == pv["route"] and r["out_asset"] == s2 + "@bnb" and r["path"].startswith("paper swap through USDC")
    st, d = c.call("/api/xchain/positions")
    assert st == 200 and d["positions"][0]["key"] == s2 + "@bnb"
    st, ov = c.call("/api/overview")
    assert st == 200


def test_guard_and_zeropoint_cover_the_new_features():
    for p in ("/api/xchain/swap", "/api/xchain/deposit", "/api/contracts/deposit"):
        assert p in G.IDEMPOTENT_ROUTES
    assert G.scenario_of("/api/xchain/deposit") == "cross_chain_deposit" and G.scenario_of("/api/contracts/deposit") == "contract_deposit"
    assert G.scenario_of("/api/xchain/swap") == "cross_chain" and G.scenario_of("/api/contracts/preview") == "principal_protection"
    feats = {f[0]: f for f in Z.FEATURES}
    assert {"cross_chain", "cross_chain_deposit", "contract_deposit"} <= set(feats) and "xchain" in Z.MODULES
    assert X.ZEROPOINT_LUCK_MODE == "score"


def test_ui_has_the_cross_chain_pane_with_live_data_guards():
    html = (ROOT / "web/dashboard.html").read_text()
    js = (ROOT / "web/static/xchain.js").read_text()
    assert 'id="pane-xchain"' in html and 'data-tab="xchain"' in html and "/static/xchain.js" in html
    assert "<script>" not in html                                                        # no inline script (CSP default-src 'self')
    assert "assetSeq" in js and "searchSeq" in js and "btn.disabled = true" in js          # newest answer only; no double click
    assert "price unavailable" in js and "unavailable" in js and "api(" in js and "esc(" in js
    for bad in ("localStorage", "seed", "privateKey", "mnemonic"):
        assert bad not in js


# ---- t234u: the live quote (route, gas, liquidity) is shown before anything executes ---------------------------------------------------
def test_t234u_cross_chain_swap_cannot_execute_before_its_live_quote_is_shown(xapp):
    xapp.record_receive({"asset": "USDC", "units": "1000"})
    conf(xapp.xchain_swap, {"from_asset": "USDC", "from_chain": "solana", "to_asset": xapp.S1, "to_chain": "solana", "units": "502.5"})
    body = {"from_asset": xapp.S1, "from_chain": "solana", "to_asset": xapp.S2, "to_chain": "bnb", "units": "2"}
    n0, calls0 = len(xapp.wallet.records()), len(xapp._xchain.xp.fetch.calls)
    with pytest.raises(SiteError) as e:
        xapp.xchain_swap(body)                                                           # no preview: refused before any live call
    assert e.value.code == "QUOTE_NOT_SHOWN" and e.value.status == 428
    assert len(xapp.wallet.records()) == n0 and len(xapp._xchain.xp.fetch.calls) == calls0
    with pytest.raises(SiteError) as e:
        xapp.xchain_swap({**body, "quote_id": "q_" + "0" * 24})                          # a quote that was never shown
    assert e.value.code == "QUOTE_NOT_SHOWN" and len(xapp.wallet.records()) == n0
    pv = xapp.xchain_swap({**body, "dry_run": True})
    assert pv["route"] == f"solana[{xapp.S1}] => $USDC => bnb[{xapp.S2}]" == pv["checks"]["route"]
    q = pv["quote"]
    assert [l.get("sell") for l in q["legs"]] == [xapp.S1 + "@solana" if X.key(xapp.S1, "solana") != xapp.S1 else xapp.S1, "USDC"]
    assert q["legs"][0]["for"] == "USDC" and q["legs"][1]["buy"] == xapp.S2 + "@bnb"
    r = xapp.xchain_swap({**body, "quote_id": pv["quote_id"]})
    assert r["recorded"] and r["route"] == pv["route"] and r["shown_quote_id"] == pv["quote_id"]
    with pytest.raises(SiteError) as e:
        xapp.xchain_swap({**body, "quote_id": pv["quote_id"]})                           # single use
    assert e.value.code == "QUOTE_NOT_SHOWN"


def test_t234u_preview_shows_gas_and_liquidity_or_unavailable(xapp):
    xapp.record_receive({"asset": "USDC", "units": "1000"})
    pv = xapp.xchain_swap({"from_asset": "USDC", "from_chain": "solana", "to_asset": xapp.S2, "to_chain": "mantle", "units": "100", "dry_run": True})
    ck = pv["checks"]
    gas = {g["chain"]: g for g in ck["gas"]}
    assert set(gas) == {"solana", "mantle"}
    assert gas["solana"]["status"] == "ok" and gas["solana"]["fee_native"] == "0.000005" and gas["solana"]["fee_usd_estimate"] == "0.0005"
    assert gas["mantle"]["status"] == "ok" and gas["mantle"]["gas_price_gwei"] == "2" and gas["mantle"]["fee_usd_estimate"] is None   # MNT price: none -> no USD fee
    assert "unavailable" in gas["mantle"]["basis"] and ck["network_fees_usd_estimate"] is None
    liq = {x["side"]: x for x in ck["liquidity"]}
    assert set(liq) == {"to"} and liq["to"]["status"] == "none_listed" and liq["to"]["liquidity_usd"] is None
    assert any("no DEX pool is listed" in w for w in ck["warnings"]) and "paper mode" in ck["paper_note"]
    pv2 = xapp.xchain_swap({"from_asset": "USDC", "from_chain": "solana", "to_asset": xapp.S1, "to_chain": "solana", "units": "100", "dry_run": True})
    l2 = pv2["checks"]["liquidity"][0]
    assert l2["status"] == "ok" and Decimal(l2["liquidity_usd"]) == 250000 and "warning" not in l2


def test_t234u_market_checks_unit():
    mc = X.MarketChecks(rpc=fake_rpc, fetch=fake_ds(900), ttl=0)
    ok = {"status": "ok", "usd": "2000"}
    g = mc.gas("ethereum", lambda c: ok)
    assert g["gas_price_gwei"] == "2" and g["fee_native"] == "0.0003" and g["fee_usd_estimate"] == "0.6" and "150,000 gas" in g["basis"]
    assert mc.gas("tron", lambda c: ok)["status"] == "unavailable"                         # no public gas source connected: unavailable
    def down(*a, **k):
        raise OSError("fixture: down")
    assert X.MarketChecks(rpc=down, fetch=down, ttl=0).gas("bnb", lambda c: ok)["status"] == "unavailable"
    l = mc.liquidity("solana", "Mint1111", Decimal(1000))
    assert l["status"] == "ok" and "thin liquidity" in l["warning"]
    assert X.MarketChecks(rpc=down, fetch=down, ttl=0).liquidity("solana", "Mint1111", Decimal(1))["status"] == "unavailable"
    assert mc.liquidity("bitcoin", "native coin", Decimal(1))["status"] == "unavailable"


def test_t234u_quote_expiry_mismatch_and_price_move_execute_nothing(xapp, monkeypatch):
    xapp.record_receive({"asset": "USDC", "units": "1000"})
    body = {"from_asset": "USDC", "from_chain": "ethereum", "to_asset": xapp.S1, "to_chain": "bnb", "units": "100.5"}
    n0 = len(xapp.wallet.records())
    pv = xapp.xchain_swap({**body, "dry_run": True})
    with pytest.raises(SiteError) as e:
        xapp.xchain_swap({**body, "units": "200", "quote_id": pv["quote_id"]})
    assert e.value.code == "QUOTE_MISMATCH"
    pv = xapp.xchain_swap({**body, "dry_run": True})
    monkeypatch.setattr(X, "QUOTE_TTL_S", -1)
    with pytest.raises(SiteError) as e:
        xapp.xchain_swap({**body, "quote_id": pv["quote_id"]})
    assert e.value.code == "QUOTE_EXPIRED"
    monkeypatch.setattr(X, "QUOTE_TTL_S", 90)
    pv = xapp.xchain_swap({**body, "dry_run": True})
    xapp._xchain.xp = X.XPrice(fetch=xfetch({xapp.S1: ("55", "55", None)}), ttl=0)      # the live price moved 9.5 % after the preview
    with pytest.raises(SiteError) as e:
        xapp.xchain_swap({**body, "quote_id": pv["quote_id"]})
    assert e.value.code == "QUOTE_CHANGED" and e.value.extra["shown"] == "2"
    assert len(xapp.wallet.records()) == n0


def test_t234u_deposit_and_contract_deposit_sales_need_a_shown_quote_too(xapp):
    for fn, body in ((xapp.xchain_deposit, {"asset": "LINK", "chain": "arbitrum", "units": "1"}),
                     (xapp.contract_deposit, {"asset": "LINK", "chain": "arbitrum", "units": "1", "program": "farm"})):
        with pytest.raises(SiteError) as e:
            fn(body)
        assert e.value.code == "QUOTE_NOT_SHOWN"
    pv = xapp.xchain_deposit({"asset": "LINK", "chain": "arbitrum", "units": "1", "dry_run": True})
    assert pv["route"] == "arbitrum[LINK] => $USDC" and pv["checks"]["gas"][0]["chain"] == "arbitrum"
    with pytest.raises(SiteError) as e:                                                   # a deposit quote cannot be used for a contract deposit
        xapp.contract_deposit({"asset": "LINK", "chain": "arbitrum", "units": "1", "program": "farm", "quote_id": pv["quote_id"]})
    assert e.value.code == "QUOTE_MISMATCH" and xapp.wallet.records() == []
    r = xapp.xchain_deposit({"asset": "USDC", "chain": "ethereum", "units": "5"})         # USDC itself is not sold: no quote needed
    assert r["recorded"]


def test_t234u_quotes_are_per_account(app, tmp_path, mk, fetch):
    from conftest import FakeNet
    from encreaze_app.core import Encreaze
    from encreaze_app.prices import PriceBook
    s1, = pick(1)
    other = Encreaze(tmp_path / "led2", market=mk, prices=PriceBook(mk, fetch=fetch, ttl=0, hist_ttl=0, fail_ttl=0), net=FakeNet(), venue_prices=mk.prices, label="B")
    for a in (app, other):
        a.prices = StubPrices()
        a._xchain = X.XChain(a, X.XPrice(fetch=xfetch({s1: ("50", None, None)}), ttl=0), checks=checks())
        a.record_receive({"asset": "USDC", "units": "100"})
    body = {"from_asset": "USDC", "from_chain": "ethereum", "to_asset": s1, "to_chain": "ethereum", "units": "50"}
    pv = app.xchain_swap({**body, "dry_run": True})
    with pytest.raises(SiteError) as e:
        other.xchain_swap({**body, "quote_id": pv["quote_id"]})
    assert e.value.code == "QUOTE_NOT_SHOWN"


def test_t234u_ui_shows_the_quote_before_the_record_button_works():
    js = (ROOT / "web/static/xchain.js").read_text()
    assert "quote_id" in js and "lastQuote" in js and "Preview the live quote first" in js
    for word in ("Route", "Gas", "Liquidity", "unavailable", "Warnings"):
        assert word in js, word



# ---------------------------------------------------------------- t236u: ghostSign / ghostTransfer, fee display, regular swap quote -------------
def _ghost_records(app):
    from encreaze_app.ux import GHOST, GHOST_TRANSFER
    gs = [r for r in GHOST._ledger(app).records() if r.get("event") == "GHOSTSIGN_APPROVAL"]
    gt = [r for r in GHOST_TRANSFER._ledger(app).records() if r.get("event") == "GHOST_TRANSFER"]
    return gs, gt


def test_t236u_cross_chain_execution_writes_ghostsign_and_ghosttransfer_paper_records(xapp):
    from encreaze_app.ux import GHOST_TRANSFER
    xapp.record_receive({"asset": "USDC", "units": "1000"})
    conf(xapp.xchain_swap, {"from_asset": "USDC", "from_chain": "solana", "to_asset": xapp.S1, "to_chain": "solana", "units": "505"})
    gs0, gt0 = _ghost_records(xapp)
    pv = xapp.xchain_swap({"from_asset": xapp.S1, "from_chain": "solana", "to_asset": xapp.S2, "to_chain": "bnb", "units": "4", "dry_run": True})
    assert pv["route"].startswith("solana[" + xapp.S1 + "] => $USDC => bnb[" + xapp.S2 + "]") or "=> $USDC =>" in pv["route"]
    assert pv["ghost"]["ghostSign"]["function"] == "cross_chain_swap" and "no key" in pv["ghost"]["ghostSign"]["signature_kind"]
    assert pv["fees"]["paper_fee_charged_usd"] == "0.00" and pv["fees"]["sponsored"] is False and "network_estimate_usd" in pv["fees"]
    assert _ghost_records(xapp) == (gs0, gt0)                                             # a preview writes no ghost record
    r = xapp.xchain_swap({"from_asset": xapp.S1, "from_chain": "solana", "to_asset": xapp.S2, "to_chain": "bnb", "units": "4", "quote_id": pv["quote_id"]})
    gs, gt = _ghost_records(xapp)
    new_gs, new_gt = gs[len(gs0):], gt[len(gt0):]
    assert len(new_gs) == 1 and new_gs[0]["function"] == "cross_chain_swap" and new_gs[0]["signature"].startswith("ghostsign-paper-v1:")
    assert len(new_gs[0]["signature"].split(":")[1]) == 64 and new_gs[0]["moves_funds"] is False and new_gs[0]["signed"] is False and new_gs[0]["sent"] is False
    assert len(new_gt) == 2 and all(x["broadcast"] is False and x["built"] is False and x["moves_funds"] is False and x["network_fee_usd"] == "0.00" for x in new_gt)
    assert new_gt[0]["to_key"] == "USDC" and new_gt[1]["from_key"] == "USDC"                # leg 1 sells to $USDC, leg 2 buys from $USDC
    assert r["ghost_sign"]["seq"] == new_gs[0]["seq"] and r["ghost_transfer"]["broadcast"] is False
    assert r["fees"]["paper_fee_charged_usd"] == "0.00" and r["fees"]["sponsored"] is False
    net = GHOST_TRANSFER.net(xapp)
    assert net["batches_settled"] == 0 and net["chain_ok"] and net["records"] == len(gt)
    assert all(row["key"] != "USDC" or Decimal(row["net_units"]) != 0 for row in net["net"])   # USDC legs net out (only non-zero rows listed)


def test_t236u_network_estimate_is_separate_and_unavailable_when_no_source(xapp):
    def boom(*a, **k):
        raise OSError("offline fixture: source down")
    xapp._xchain = X.XChain(xapp, xapp._xchain.xp, checks=X.MarketChecks(rpc=boom, fetch=boom, ttl=0))
    xapp.record_receive({"asset": "USDC", "units": "1000"})
    pv = xapp.xchain_swap({"from_asset": "USDC", "from_chain": "solana", "to_asset": xapp.S2, "to_chain": "ethereum", "units": "100", "dry_run": True})
    gas = {g["chain"]: g for g in pv["checks"]["gas"]}
    assert gas["ethereum"]["status"] == "unavailable" and pv["fees"]["network_estimate_usd"] is None
    assert all(x["status"] == "unavailable" and x.get("liquidity_usd") is None for x in pv["checks"]["liquidity"])
    assert pv["fees"]["paper_fee_charged_usd"] == "0.00"                                  # the paper fee never stands in for a missing live estimate


def test_t236u_regular_swap_shows_route_gas_and_liquidity_and_needs_the_shown_quote(app, mk):
    app._xchain = X.XChain(app, X.XPrice(fetch=xfetch({}), ttl=0), checks=checks(liq=250000))
    app.record_receive({"asset": "SOL", "units": "1"})
    n = len(app.wallet.records())
    with pytest.raises(SiteError) as e:
        app.swap({"source": "wallet:SOL", "to": "JUP", "units": "0.5"})
    assert e.value.code == "QUOTE_NOT_SHOWN" and len(app.wallet.records()) == n
    pv = app.swap({"source": "wallet:SOL", "to": "JUP", "units": "0.5", "dry_run": True})
    ck = pv["checks"]
    assert ck["route"].startswith("solana[SOL] => solana[JUP]") and pv["quote_id"] and pv["expires_in_s"] == X.QUOTE_TTL_S
    assert ck["gas"][0]["chain"] == "solana" and ck["gas"][0]["fee_native"] == "0.000005"
    liq = {x["side"]: x for x in ck["liquidity"]}
    assert set(liq) == {"from", "to"} and liq["to"]["status"] == "ok" and Decimal(liq["to"]["liquidity_usd"]) == 250000
    assert pv["fees"]["paper_fee_charged_usd"] == "0.00" and pv["fees"]["sponsored"] is False
    with pytest.raises(SiteError) as e:
        app.swap({"source": "wallet:SOL", "to": "JUP", "units": "0.4", "quote_id": pv["quote_id"]})   # quote was for 0.5 SOL
    assert e.value.code.startswith("QUOTE_") and len(app.wallet.records()) == n
    pv = app.swap({"source": "wallet:SOL", "to": "JUP", "units": "0.5", "dry_run": True})
    r = app.swap({"source": "wallet:SOL", "to": "JUP", "units": "0.5", "quote_id": pv["quote_id"]})
    assert r["recorded"] and r["fees"]["paper_fee_charged_usd"] == "0.00"
    with pytest.raises(SiteError) as e:
        app.swap({"source": "wallet:SOL", "to": "JUP", "units": "0.1", "quote_id": pv["quote_id"]})   # single use
    assert e.value.code.startswith("QUOTE_")


def test_t236u_regular_swap_liquidity_unavailable_when_the_source_fails(app, mk):
    def boom(*a, **k):
        raise OSError("offline fixture: source down")
    app._xchain = X.XChain(app, X.XPrice(fetch=xfetch({}), ttl=0), checks=X.MarketChecks(rpc=boom, fetch=boom, ttl=0))
    app.record_receive({"asset": "SOL", "units": "1"})
    pv = app.swap({"source": "wallet:SOL", "to": "JUP", "units": "0.5", "dry_run": True})
    assert all(x["status"] == "unavailable" and x.get("liquidity_usd") is None for x in pv["checks"]["liquidity"])
    assert any("liquidity unavailable" in w for w in pv["checks"]["warnings"])


def test_t236u_http_ghosttransfer_view_needs_login_and_is_paper(site):
    base, pool, auth, s1, s2 = site
    try:
        urllib.request.urlopen(base + "/api/ghosttransfer", timeout=10)
        assert False, "logged-out read must be refused"
    except urllib.error.HTTPError as e:
        assert e.code == 401
    c = Client(base).signup_login("gt-t236u@example.com")
    req = urllib.request.Request(base + "/api/ghosttransfer", headers={"Cookie": c.cookie})
    with urllib.request.urlopen(req, timeout=10) as r:
        d = json.loads(r.read())
    assert d["records"] == 0 and d["batches_settled"] == 0 and d["mode"] == "PAPER" and d["gas"]["sponsored"] is False


def test_t236u_ui_shows_fees_ghost_records_and_gates_the_regular_swap():
    js = (ROOT / "web" / "static" / "dashboard.js").read_text()
    xj = (ROOT / "web" / "static" / "xchain.js").read_text()
    assert "Preview the live quote first" in js and "needsShownQuote" in js and "body.quote_id = el.dataset.quoteId" in js
    assert "XCHAIN_UI.checksHtml(r)" in js and "Paper fee charged" in js and "live network estimate unavailable" in js
    assert "function feesHtml" in xj and "feesHtml(r)" in xj and "Paper fee charged" in xj and "none (paper only; no account abstraction)" in xj

