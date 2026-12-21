"""t233u throughput: cross-chain paper swaps and deposits under concurrency (in-process throwaway server). PRICES ARE OFFLINE TEST FIXTURES
(labelled "fixture"; never shown on the site). Correctness first: exact balances, no lost / duplicated / overdrawn writes; low speed floors."""
import secrets
from decimal import Decimal

import pytest

from encreaze_app import xchain as X
from test_accounts_t205u import Client
from test_launch_t227u import serve
from test_throughput_t231u import post, record, timed
from test_xchain_t233u import checks, pick, xfetch


def jpost(base, cookie, path, body):
    import json
    import urllib.request
    req = urllib.request.Request(base + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"Cookie": cookie, "Content-Type": "application/json", "X-Encreaze": "paper"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


@pytest.fixture
def site(tmp_path, mk, fetch, monkeypatch):
    s1, = pick(1)
    monkeypatch.setattr(X, "XPRICE", X.XPrice(fetch=xfetch({s1: ("50", None, None)}), ttl=60))
    monkeypatch.setattr(X, "CHECKS", checks())
    s, base, pool, auth = serve(tmp_path, mk, fetch, limits={"account_write": (100000, 100000), "account_live": (100000, 100000), "anon_api": (100000, 100000)})
    yield base, pool, auth, s1
    s.shutdown()
    s.server_close()


def test_throughput_cross_chain_swaps_exact_balances(site):
    base, pool, auth, s1 = site
    c = Client(base).signup_login("tp-xc-t233u@example.com")
    assert post(base, c.cookie, "/api/receive", {"asset": "USDC", "units": "6000"}, secrets.token_hex(8)) == 200
    chains = sorted(X.xstocks()[s1]["deployments"])
    def one(i):                     # t234u: each trade = show the live quote (preview) + execute that quote: 2 requests
        b = {"from_asset": "USDC", "from_chain": "solana", "to_asset": s1, "to_chain": chains[i % len(chains)], "units": "50"}
        st, pv = jpost(base, c.cookie, "/api/xchain/swap", {**b, "dry_run": True})
        assert st == 200 and pv["route"].endswith(f"=> $USDC => {b['to_chain']}[{s1}]")
        return post(base, c.cookie, "/api/xchain/swap", {**b, "quote_id": pv["quote_id"]}, "xs-" + secrets.token_hex(8))
    m, codes = timed(one, 120, 8)
    record("cross-chain trade = preview (live quote shown) + execute, USDC -> xStock on 12 chains (fixture prices)", **m)
    assert codes.count(200) == 120 and m["rps"] > 5
    app = pool.for_account(auth.account_id("tp-xc-t233u@example.com"))
    b = app.wallet.balances()
    assert b["USDC"] == Decimal(0) and sum(v for k, v in b.items() if k.startswith(s1 + "@")) == Decimal(120)


def test_throughput_cross_chain_deposit_duplicate_storm_applies_once(site):
    base, pool, auth, s1 = site
    c = Client(base).signup_login("tp-xd-t233u@example.com")
    key = "xd-" + secrets.token_hex(8)
    st, pv = jpost(base, c.cookie, "/api/xchain/deposit", {"asset": s1, "chain": "ethereum", "units": "2", "dry_run": True})
    assert st == 200
    m, codes = timed(lambda i: post(base, c.cookie, "/api/xchain/deposit", {"asset": s1, "chain": "ethereum", "units": "2", "quote_id": pv["quote_id"]}, key), 80, 12)
    record("duplicate storm: 80 copies of one cross-chain deposit (fixture prices)", **m)
    assert set(codes) <= {200, 409} and codes.count(200) >= 1
    app = pool.for_account(auth.account_id("tp-xd-t233u@example.com"))
    assert len([e for e in app.wallet.records() if e["event"] == "WALLET_RECEIVE"]) == 1 and app.wallet.balances()["USDC"] == Decimal(100)
