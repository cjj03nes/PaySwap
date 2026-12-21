"""t288u tests: contract interest allocations match runtime computation and connect to the configured owner account
(ENCREAZE_OWNER_EMAIL, read at runtime); Manage Company transfer "Address to" validation, receipts, history, owner-only + CSRF + strict CSP."""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from decimal import Decimal
from pathlib import Path

import pytest

from encreaze_app import config as C
from encreaze_app import paper_contracts as PC
from encreaze_app.company import ADDRESS_CHAINS, CONTRACT_INTEREST_RULES, CompanyLedger, validate_destination_address

ROOT = Path(__file__).resolve().parents[1]
PW = "ValidPassword123!"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http(url, method="GET", body=None, cookie=None, csrf=True):
    headers = {"Accept": "application/json"}
    data = None
    if cookie:
        headers["Cookie"] = cookie
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
        if csrf:
            headers["X-Encreaze"] = "paper"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=15) as r:
            raw = r.read().decode("utf-8", errors="replace")
            try:
                return r.status, json.loads(raw), dict(r.headers)
            except ValueError:
                return r.status, raw, dict(r.headers)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            return e.code, json.loads(raw), dict(e.headers)
        except ValueError:
            return e.code, raw, dict(e.headers)


def _login(base, email):
    _http(base + "/api/auth/signup", "POST", {"email": email, "password": PW})
    st, _, hdrs = _http(base + "/api/auth/login", "POST", {"email": email, "password": PW})
    assert st == 200
    return (hdrs.get("Set-Cookie") or hdrs.get("set-cookie") or "").split(";", 1)[0]


@pytest.fixture()
def srv(tmp_path):
    import socket
    import threading
    from encreaze_app.accounts import AccountApps
    from encreaze_app.auth import Auth
    from encreaze_app.prices import PriceBook
    from encreaze_app.server import make_server
    from tests.conftest import FakeFetch, FakeMarket, FakeNet
    auth = Auth(tmp_path / "accounts" / "users.json", iterations=1000)
    mk = FakeMarket()
    pr = PriceBook(mk, fetch=FakeFetch(), ttl=0)
    pool = AccountApps(tmp_path / "ledger", market=mk, prices=pr, net=FakeNet(), venue_prices=mk.prices, chain_reader=False)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = make_server(pool, port=port, auth=auth, require_login=True, ops_dir=tmp_path / "ops")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", tmp_path, auth
    finally:
        server.shutdown()
        server.server_close()


def _rules(ov):
    return {r["id"]: r for r in ov["contract_interest_allocations"]["rules"]}


def _pcts(rule):
    return [s["pct"] for s in rule["shares"]]


# ------------------------------------------------------------------ interest allocations
def test_contract_rules_sum_to_100_and_match_stated_splits():
    expected = {
        "encreazeReserves": ["50", "25", "25"],
        "storage_interest": ["25", "25", "50"],
        "reserve_interest": ["25", "25", "50"],
        "farm_interest": ["30", "30", "40"],
        "stake_interest": ["30", "30", "40"],
        "optimizer_winnings": ["25", "50", "25"],
    }
    got = {r["id"]: [s["pct"] for s in r["shares"]] for r in CONTRACT_INTEREST_RULES}
    assert got == expected
    for pcts in got.values():
        assert sum(Decimal(p) for p in pcts) == 100


def test_runtime_split_constants_match_contracts():
    from asset_storage import settlement as ST
    from pbot.defi import protected as PF
    assert (ST.SHARE_SOL_BPS, ST.SHARE_USDC_BPS, ST.SHARE_RESERVES_BPS) == (2500, 2500, 5000)
    assert (PF.SHARE_FARMER_BPS, PF.SHARE_ADDRESS_BPS, PF.SHARE_RESERVES_BPS) == (3000, 3000, 4000)
    s = ST.split_interest(Decimal("100"))
    assert Decimal(s["sol_address"]["amount_usd"]) == 25 and Decimal(s["usdc_address"]["amount_usd"]) == 25
    assert Decimal(s["principal_protection_reserves"]["amount_usd"]) == 50
    for kind, who in (("farm", "farmer"), ("stake", "farmer")):
        f = PF.split_interest(kind, Decimal("100"))
        assert Decimal(f[who]["amount_usd"]) == 30
        assert Decimal(f["owner_usdc_address"]["amount_usd"]) == 30
        assert Decimal(f["principal_protection_reserves"]["amount_usd"]) == 40
    er = PC.preview("encreazeReserves", "100", {})["allocation_preview"]
    assert (er["principal_protection_reserves_usd"], er["owner_usdc_usd"], er["owner_btc_usd"]) == ("50", "25", "25")
    assert PC.CONTRACTS["cheesepizzacheesecake"]["share_pct"] == Decimal(25)
    assert PC.CONTRACTS["ethereumLoss"]["share_pct"] == Decimal(100)


def test_manage_company_allocations_connected_to_owner_account(srv, monkeypatch):
    base, _, auth = srv
    owner = "t288u-owner@example.invalid"
    monkeypatch.setenv("ENCREAZE_OWNER_EMAIL", owner)
    assert C.owner_email() == owner
    oc = _login(base, owner)
    st, me, _ = _http(base + "/api/auth/me", "GET", cookie=oc)
    assert st == 200 and me["is_owner"] is True
    st, ov, _ = _http(base + "/api/company/overview", "GET", cookie=oc)
    assert st == 200
    conn = ov["contract_interest_allocations"]["owner_connection"]
    assert conn["owner_email"] == owner and ov["owner_and_founder"] == owner
    assert conn["connected"] is True and conn["owner_account_id"] == me["account"]
    assert conn["owner_account_receiving_addresses"]["bitcoin"].startswith("bc1q")
    rules = _rules(ov)
    assert _pcts(rules["encreazeReserves"]) == ["50", "25", "25"]
    for rid, rule in rules.items():
        assert rule["total_pct"] == "100"
        for sh in rule["shares"]:
            if sh["recipient"] in ("owner_sol", "owner_usdc", "owner_btc"):
                assert sh["connected_owner_account"] == owner
                assert sh["connected_owner_account_id"] == me["account"]
                assert sh["address"], f"{rid} owner share has no address"
    # treasury env addresses (synthetic in tests) are the encreazeReserves destinations
    er = {s["recipient"]: s for s in rules["encreazeReserves"]["shares"]}
    assert er["owner_usdc"]["address"] == C.treasury_usdc_address()
    assert er["owner_btc"]["address"] == C.treasury_btc_address()

    # yield distribution records the connected owner account
    st, yd, _ = _http(base + "/api/company/distribute-yield", "POST", {"amount_usd": "200"}, cookie=oc)
    assert st == 200
    e = yd["entry"]
    assert (e["to_reserves_usd"], e["to_owner_usdc_usd"], e["to_owner_btc_usd"]) == ("100", "50", "50")
    assert e["owner_account"] == owner and e["owner_account_id"] == me["account"] and e["owner_account_connected"] is True
    assert e["owner"] == owner


def test_owner_share_falls_back_to_owner_account_generated_addresses(srv, monkeypatch, tmp_path):
    base, _, _ = srv
    owner = "t288u-owner2@example.invalid"
    monkeypatch.setenv("ENCREAZE_OWNER_EMAIL", owner)
    monkeypatch.setenv("ENCREAZE_TREASURY_USDC_ADDRESS", "")
    monkeypatch.setenv("ENCREAZE_TREASURY_BTC_ADDRESS", "")
    oc = _login(base, owner)
    st, me, _ = _http(base + "/api/auth/me", "GET", cookie=oc)
    chains = me["account_addresses"]["chains"]
    st, ov, _ = _http(base + "/api/company/overview", "GET", cookie=oc)
    d = ov["contract_interest_allocations"]["owner_connection"]["destinations"]
    assert d["owner_usdc"]["address"] == chains["solana"] and d["owner_usdc"]["source"] == "owner account generated receiving address"
    assert d["owner_btc"]["address"] == chains["bitcoin"]
    assert ov["yield_distribution_rule"]["owner_btc_address"] == chains["bitcoin"]


def test_no_fallback_to_default_owner_when_env_set(monkeypatch):
    monkeypatch.setenv("ENCREAZE_OWNER_EMAIL", "someone-else@example.invalid")
    assert C.owner_email() == "someone-else@example.invalid"
    led = CompanyLedger(Path(os.environ.get("TMPDIR", "/tmp")) / "t288u-ledger-x")
    assert led.overview()["owner_and_founder"] == "someone-else@example.invalid"


def test_local_private_env_file_is_read_but_env_wins(monkeypatch, tmp_path):
    from encreaze_app import private_env as PE
    f = tmp_path / ".env.private"
    f.write_text("ENCREAZE_OWNER_EMAIL=file-owner@example.invalid\nENCREAZE_MODE=LIVE\n")
    f.chmod(0o600)
    monkeypatch.setenv("ENCREAZE_PRIVATE_ENV_FILE", str(f))
    monkeypatch.delenv("ENCREAZE_OWNER_EMAIL", raising=False)
    assert PE.get_private("ENCREAZE_OWNER_EMAIL") == "file-owner@example.invalid"
    assert "ENCREAZE_MODE" not in PE.load_local_private_file()   # non-whitelisted names ignored
    monkeypatch.setenv("ENCREAZE_OWNER_EMAIL", "env-owner@example.invalid")
    assert PE.get_private("ENCREAZE_OWNER_EMAIL") == "env-owner@example.invalid"


# ------------------------------------------------------------------ Address to
def _generated():
    import tempfile
    from encreaze_app import account_addresses as AA
    from encreaze_app.encryption import ZeroPointEncryption
    pub, _ = AA.generate_account_addresses("t288u", ZeroPointEncryption(tempfile.mkdtemp()))
    return pub["chains"]


def test_address_validation_accepts_generated_and_rejects_malformed():
    chains = _generated()
    for c in ADDRESS_CHAINS:
        assert validate_destination_address(c, chains[c]), c
    bad = {"bitcoin": "bc1qinvalidinvalidinvalid", "solana": "0OIl", "ethereum": "0x1234", "stellar": "GABC", "pi": "XABC",
           "xrpl": "r000", "litecoin": "ltc1bad", "dogecoin": "D123", "tron": "T123", "bitcoin-cash": "1bad", "zcash": "t1bad"}
    for c, a in bad.items():
        assert not validate_destination_address(c, a), c
    assert not validate_destination_address("bitcoin", chains["solana"])
    assert not validate_destination_address("solana", chains["ethereum"])


def test_transfer_address_to_records_and_history(srv):
    base, _, _ = srv
    oc = _login(base, C.owner_email())
    chains = _generated()
    st, _, _ = _http(base + "/api/company/action", "POST", {"action": "deposit", "bucket": "encreaze_reserves", "amount_usd": "1000"}, cookie=oc)
    assert st == 200
    cases = [("bitcoin", chains["bitcoin"]), ("solana", chains["solana"]), ("ethereum", chains["ethereum"]), ("stellar", chains["stellar"]),
             ("pi", chains["pi"]), ("xrpl", chains["xrpl"]), ("litecoin", chains["litecoin"]), ("dogecoin", chains["dogecoin"]),
             ("tron", chains["tron"]), ("bitcoin-cash", chains["bitcoin-cash"]), ("zcash", chains["zcash"])]
    for chain, addr in cases:
        st, res, _ = _http(base + "/api/company/action", "POST", {"action": "transfer", "from_bucket": "encreaze_reserves", "to_bucket": "address",
                                                                   "address_to": addr, "address_chain": chain, "amount_usd": "10"}, cookie=oc)
        assert st == 200, (chain, res)
        e = res["entry"]
        assert e["address_to"] == addr and e["address_chain"] == chain and e["to_bucket"] == "external_address"
        assert e["sent"] is False and e["broadcast"] is False
    # auto-detect
    st, res, _ = _http(base + "/api/company/action", "POST", {"action": "transfer", "from_bucket": "encreaze_reserves", "address_to": chains["tron"],
                                                               "amount_usd": "5"}, cookie=oc)
    assert st == 200 and res["entry"]["address_chain"] == "tron"
    ov = res["overview"]
    assert ov["buckets"]["encreaze_reserves"]["balance_usd"] == "885"
    assert ov["total_company_paper_usd"] == "885"
    hist = ov["transfer_history"]
    assert len(hist) == 12 and all(h["address_to"] for h in hist)
    st, led, _ = _http(base + "/api/company/ledger", "GET", cookie=oc)
    assert st == 200 and led["chain"]["ok"] is True
    assert sum(1 for r in led["entries"] if r.get("address_to")) == 12
    # internal transfer still works and records no address
    st, res, _ = _http(base + "/api/company/action", "POST", {"action": "transfer", "from_bucket": "encreaze_reserves", "to_bucket": "pbot_marketcap",
                                                               "amount_usd": "75"}, cookie=oc)
    assert st == 200 and res["entry"]["address_to"] is None
    assert res["overview"]["buckets"]["pbot_marketcap"]["balance_usd"] == "75"


def test_transfer_address_to_rejects_malformed(srv):
    base, _, _ = srv
    oc = _login(base, C.owner_email())
    _http(base + "/api/company/action", "POST", {"action": "deposit", "bucket": "encreaze_reserves", "amount_usd": "100"}, cookie=oc)
    for chain, addr in (("bitcoin", "bc1qnotvalid"), ("solana", "not-a-solana-address!"), ("ethereum", "0x123"), ("auto", "garbage"), ("dogecoin", "Dxx")):
        st, res, _ = _http(base + "/api/company/action", "POST", {"action": "transfer", "from_bucket": "encreaze_reserves", "to_bucket": "address",
                                                                   "address_to": addr, "address_chain": chain, "amount_usd": "1"}, cookie=oc)
        assert st in (400, 422) and res["error"]["code"] in ("BAD_ADDRESS_TO",), (chain, st, res)
    st, res, _ = _http(base + "/api/company/action", "POST", {"action": "transfer", "from_bucket": "encreaze_reserves", "to_bucket": "address",
                                                               "address_to": "x", "address_chain": "nochain", "amount_usd": "1"}, cookie=oc)
    assert st == 400
    st, ov, _ = _http(base + "/api/company/overview", "GET", cookie=oc)
    assert ov["buckets"]["encreaze_reserves"]["balance_usd"] == "100" and ov["transfer_history"] == []


def test_transfer_owner_only_csrf_and_page(srv):
    base, _, _ = srv
    body = {"action": "transfer", "from_bucket": "encreaze_reserves", "to_bucket": "address", "address_to": "x", "amount_usd": "1"}
    st, _, _ = _http(base + "/api/company/action", "POST", body)
    assert st == 401
    nc = _login(base, "t288u-other@example.invalid")
    st, res, _ = _http(base + "/api/company/action", "POST", body, cookie=nc)
    assert st == 403 and res["error"]["code"] == "OWNER_ONLY"
    oc = _login(base, C.owner_email())
    st, res, _ = _http(base + "/api/company/action", "POST", body, cookie=oc, csrf=False)
    assert st == 403
    st, html, hdrs = _http(base + "/manage-company", "GET", cookie=oc)
    assert st == 200
    assert 'id="co-address-to"' in html and "Address to" in html and 'id="co-interest-rules"' in html
    csp = hdrs.get("Content-Security-Policy", "")
    assert "style-src 'self'" in csp and "script-src 'self'" in csp
    assert "<style" not in html and "style=" not in html and "onclick=" not in html


def test_no_personal_identifiers_in_source():
    for rel in ("encreaze_app/company.py", "encreaze_app/server.py", "encreaze_app/private_env.py", "web/manage-company.html", "web/static/company.js"):
        txt = (ROOT / rel).read_text(encoding="utf-8")
        assert ("cjj" + "03nes") not in txt, rel
