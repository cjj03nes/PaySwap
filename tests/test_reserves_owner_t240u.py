"""t240u tests: backing assets + no-self-backing, encreazeReserves, owner-only Manage Company,
zeropointEncryption (AES-256-GCM), wide-range Decimal math, read-only DEX aggregators,
migration dry-run readiness, and async background simulationReport."""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from decimal import Decimal

import pytest

from encreaze_app import config as C
from encreaze_app import paper_contracts as PC
from encreaze_app.aggregators import ReadOnlyAggregators
from encreaze_app.auth import Auth
from encreaze_app.company import CompanyLedger, OWNER_EMAIL, OWNER_BTC_ADDRESS, OWNER_USDC_ADDRESS
from encreaze_app.core import Encreaze, SiteError, validate_backing
from encreaze_app.encryption import EncryptionError, ZeroPointEncryption, aes_gcm_decrypt, aes_gcm_encrypt
from encreaze_app.math_util import fmt_wide, parse_wide, wide_calc
from encreaze_app.server import make_server
from encreaze_app.prices import PriceBook
from tests.conftest import FakeFetch, FakeMarket, FakeNet


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http(url: str, method: str = "GET", body=None, cookie: str | None = None):
    headers = {"Accept": "application/json"}
    data = None
    if cookie:
        headers["Cookie"] = cookie
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
        headers["X-Encreaze"] = "paper"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=15) as r:
            raw = r.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = raw
            return r.status, parsed, dict(r.headers)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = raw
        return e.code, parsed, dict(e.headers)


def _login(base: str, email: str, pw: str = "ValidPassword123!") -> str:
    _http(base + "/api/auth/signup", "POST", {"email": email, "password": pw})
    st, _, hdrs = _http(base + "/api/auth/login", "POST", {"email": email, "password": pw})
    assert st == 200
    sc = hdrs.get("Set-Cookie") or hdrs.get("set-cookie") or ""
    return sc.split(";", 1)[0]


@pytest.fixture()
def live_srv(tmp_path):
    from encreaze_app.accounts import AccountApps
    auth = Auth(tmp_path / "accounts" / "users.json", iterations=1000)
    mk = FakeMarket()
    pr = PriceBook(mk, fetch=FakeFetch(), ttl=0)
    pool = AccountApps(tmp_path / "ledger", market=mk, prices=pr, net=FakeNet(), venue_prices=mk.prices, chain_reader=False)
    import socket
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    srv = make_server(pool, port=port, auth=auth, require_login=True, ops_dir=tmp_path / "ops")
    import threading
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        yield base, tmp_path, auth
    finally:
        srv.shutdown()
        srv.server_close()


def test_backing_assets_and_no_self_backing(live_srv):
    base, _, _ = live_srv
    syms = [a["symbol"] for a in C.SUPPORTED]
    for b in ("USYC", "USDY", "OUSG", "SUSD", "SUDS", "yUSDC"):
        assert syms.count(b) == 1, f"{b} must appear exactly once in SUPPORTED"
    assert C.BY_SYMBOL["yUSDC"]["llama_key"] == "ethereum:0xd6aD7a6750A7593E092a9B218d66C0A814a3436e"
    assert C.BY_SYMBOL["SUDS"]["cg"] is None and C.BY_SYMBOL["SUDS"]["ethereum"] is None

    for b in C.BACKING_ASSETS:
        assert C.is_self_backing(b, b) is True
        chosen = C.choose_non_self_backing(b)
        assert chosen.upper() != b.upper()
        with pytest.raises(SiteError) as exc:
            validate_backing(b, b)
        assert exc.value.status == 422 and exc.value.code == "SELF_BACKING_FORBIDDEN"

    cookie = _login(base, "alice@example.com")
    # Self-backing rejected via API (422)
    st, body, _ = _http(base + "/api/interop/protection-quote", "POST", {"asset": "USYC", "units": "10", "backing": "USYC"}, cookie=cookie)
    assert st == 422 and body["error"]["code"] == "SELF_BACKING_FORBIDDEN"
    st2, body2, _ = _http(base + "/api/interop/protection-quote", "POST", {"asset": "yUSDC", "units": "10", "backing": "yUSDC"}, cookie=cookie)
    assert st2 == 422 and body2["error"]["code"] == "SELF_BACKING_FORBIDDEN"
    # Non-self backing succeeds
    st3, body3, _ = _http(base + "/api/interop/protection-quote", "POST", {"asset": "USYC", "units": "10", "backing": "USDY"}, cookie=cookie)
    assert st3 == 200 and body3["backing_asset"] == "USDY" and body3["self_backing_forbidden"] is True


def test_encreaze_reserves_contract_model(live_srv):
    base, _, _ = live_srv
    cookie = _login(base, "alice@example.com")
    st, body, _ = _http(base + "/api/contracts", "GET", cookie=cookie)
    assert st == 200
    names = {c["name"]: c for c in body["contracts"]}
    assert "encreazeReserves" in names
    er = names["encreazeReserves"]
    assert er["principal_protection"] is True
    assert er["zeropoint_luck_mode"] == "score"
    assert er["zeropoint_encryption"] == "AES-256-GCM"
    slots = [s["slot"] for s in er["portfolio"]]
    assert slots == ["pr_$ANT", "pr_$NVDA", "pr_$BBY", "pr_$DELL", "pr_$pBOT", "pr_$USDC", "pr_$yBTC", "pr_$yUSDC"]
    for s in er["portfolio"]:
        assert not C.is_self_backing(s["asset"], s["backing_asset"])
        assert s["denomination"] == "USDDenomination"

    st2, prev, _ = _http(base + "/api/contracts/preview", "POST", {"contract": "encreazeReserves", "units": "1000"}, cookie=cookie)
    assert st2 == 200 and prev["dry_run"] is True and prev["recorded"] is False
    alloc = prev["allocation_preview"]
    assert alloc["principal_protection_reserves_usd"] == "500"
    assert alloc["owner_usdc_usd"] == "250" and alloc["owner_usdc_address"] == OWNER_USDC_ADDRESS
    assert alloc["owner_btc_usd"] == "250" and alloc["owner_btc_address"] == OWNER_BTC_ADDRESS


def test_manage_company_owner_only_access_control_and_ledger(live_srv):
    base, _, _ = live_srv
    # 1. Logged out -> 401 on API, 302 redirect on HTML page
    st_api, _, _ = _http(base + "/api/company/overview", "GET")
    assert st_api == 401
    st_page, _, hdrs = _http(base + "/manage-company", "GET")
    assert st_page == 302 and "/login" in (hdrs.get("Location") or hdrs.get("location") or "")

    # 2. Non-owner logged in -> 403 OWNER_ONLY on every Manage Company endpoint & page
    non_owner_cookie = _login(base, "not-owner@example.com")
    st_me, me_non, _ = _http(base + "/api/auth/me", "GET", cookie=non_owner_cookie)
    assert st_me == 200 and me_non["is_owner"] is False

    for path in ("/manage-company", "/api/company/overview", "/api/company/ledger"):
        st, body, _ = _http(base + path, "GET", cookie=non_owner_cookie)
        assert st == 403 and body["error"]["code"] == "OWNER_ONLY", f"expected 403 on {path}"
    st_act, body_act, _ = _http(base + "/api/company/action", "POST", {"action": "deposit", "bucket": "encreaze_reserves", "amount_usd": "10"}, cookie=non_owner_cookie)
    assert st_act == 403 and body_act["error"]["code"] == "OWNER_ONLY"
    st_y, body_y, _ = _http(base + "/api/company/distribute-yield", "POST", {"amount_usd": "10"}, cookie=non_owner_cookie)
    assert st_y == 403 and body_y["error"]["code"] == "OWNER_ONLY"

    # 3. Owner account (configured ENCREAZE_OWNER_EMAIL) -> full access, starts at $0, hash-chained paper mutations
    owner_cookie = _login(base, OWNER_EMAIL)
    st_me2, me_own, _ = _http(base + "/api/auth/me", "GET", cookie=owner_cookie)
    assert st_me2 == 200 and me_own["is_owner"] is True

    st_pg, html, _ = _http(base + "/manage-company", "GET", cookie=owner_cookie)
    assert st_pg == 200 and "Manage Company" in html and "NOT CONNECTED" in html

    st_ov, ov, _ = _http(base + "/api/company/overview", "GET", cookie=owner_cookie)
    assert st_ov == 200 and ov["total_company_paper_usd"] == "0"
    assert ov["owner_and_founder"] == OWNER_EMAIL
    assert "NOT CONNECTED" in ov["visa_and_banking_status"]

    # Paper deposit, transfer, withdraw, insufficient withdraw, and 50/25/25 yield split
    st_d, d_res, _ = _http(base + "/api/company/action", "POST", {"action": "deposit", "bucket": "encreaze_reserves", "slot": "pr_$USDC", "amount_usd": "1000"}, cookie=owner_cookie)
    assert st_d == 200 and d_res["overview"]["buckets"]["encreaze_reserves"]["balance_usd"] == "1000"

    st_t, t_res, _ = _http(base + "/api/company/action", "POST", {"action": "transfer", "from_bucket": "encreaze_reserves", "to_bucket": "pbot_marketcap", "amount_usd": "250"}, cookie=owner_cookie)
    assert st_t == 200 and t_res["overview"]["buckets"]["encreaze_reserves"]["balance_usd"] == "750"
    assert t_res["overview"]["buckets"]["pbot_marketcap"]["balance_usd"] == "250"

    st_w_bad, _, _ = _http(base + "/api/company/action", "POST", {"action": "withdraw", "bucket": "pbot_marketcap", "amount_usd": "999"}, cookie=owner_cookie)
    assert st_w_bad == 422

    st_yd, yd_res, _ = _http(base + "/api/company/distribute-yield", "POST", {"amount_usd": "100"}, cookie=owner_cookie)
    assert st_yd == 200
    assert yd_res["entry"]["to_reserves_usd"] == "50"
    assert yd_res["entry"]["to_owner_usdc_usd"] == "25"
    assert yd_res["entry"]["to_owner_btc_usd"] == "25"
    assert yd_res["overview"]["ledger"]["ok"] is True and yd_res["overview"]["ledger"]["count"] == 3


def test_zeropoint_encryption_at_rest(live_srv):
    base, tmp_path, auth = live_srv
    zpe = ZeroPointEncryption(tmp_path / "zpe_unit")
    env = zpe.encrypt_json({"hello": "world", "n": 42}, aad="test:aad")
    assert env["alg"] == "AES-256-GCM" and env["zpe_v"] == 1
    assert zpe.decrypt_json(env, aad="test:aad") == {"hello": "world", "n": 42}
    # Tamper detection
    bad = dict(env, c="AAAA" + env["c"][4:])
    with pytest.raises(EncryptionError):
        zpe.decrypt_json(bad, aad="test:aad")
    with pytest.raises(EncryptionError):
        zpe.decrypt_json(env, aad="wrong:aad")

    # Verify auth uses AES-256-GCM with 0600 key and encrypts wallet metadata at rest
    cookie = _login(base, "enc-user@example.com")
    st, enc_st, _ = _http(base + "/api/encryption/status", "GET", cookie=cookie)
    assert st == 200 and enc_st["enabled"] is True and enc_st["algorithm"].startswith("AES-256-GCM")
    assert enc_st["key_mode"] == "0o600" and enc_st["noncustodial"] is True and enc_st["stores_wallet_keys"] is False

    raw_users = (tmp_path / "accounts" / "users.json").read_text()
    assert "wallets_zpe" in raw_users
    assert oct((tmp_path / "accounts" / ".zpe.key").stat().st_mode & 0o777) == "0o600"


def test_wide_range_decimal_math(live_srv):
    base, _, _ = live_srv
    # Tiny + huge finite values without float precision loss
    tiny = wide_calc("add", "0.000000000000000001", "0.000000000000000002")
    assert tiny["result"] == "0.000000000000000003"
    huge = wide_calc("mul", "1000000000000000000000000", "1000000000000")
    assert Decimal(huge["result"]) == Decimal("1e36")
    neg = wide_calc("sub", "-1000000000000000000000000", "5")
    assert Decimal(neg["result"]) == Decimal("-1000000000000000000000005")

    for bad in ("NaN", "Infinity", "-Infinity", "inf", "1e999999"):
        with pytest.raises(ValueError):
            parse_wide(bad, "x", allow_zero=True, allow_negative=True)

    cookie = _login(base, "math@example.com")
    st, r, _ = _http(base + "/api/math/calc", "POST", {"op": "add", "a": "1e-18", "b": "2e-18"}, cookie=cookie)
    assert st == 200 and r["result"] == "0.000000000000000003"
    st_bad, _, _ = _http(base + "/api/math/calc", "POST", {"op": "add", "a": "Infinity", "b": "1"}, cookie=cookie)
    assert st_bad == 400


def test_read_only_aggregators_offline_fixture():
    def fake_fetch(url: str):
        if "farms-api.pancakeswap.com" in url:
            return 200, {"price": "1.42", "updatedAt": "2026-12-20T00:00:00Z"}
        if "api.vvs.finance" in url:
            return 200, {"data": {"0x5C7F8A570d578ED84E63fdFA7b1eE72dEae1AE23": {"symbol": "WCRO", "price": "0.033"}}}
        if "lite-api.jup.ag/price/v3" in url:
            return 200, {"FZa5SU5piBXKsjiwfpMemsjM1ipekXrVwjnYJtxjpump": {"usdPrice": 0.00000155, "liquidity": 1667.95, "launchpad": "pump.fun"}}
        if "api.moonpay.com/v3/currencies/sol/buy_quote" in url:
            return 401, {"message": "Not authorized"}
        if "api.moonpay.com/v3/currencies" in url:
            return 200, [{"code": "sol"}]
        return 404, {}

    agg = ReadOnlyAggregators(fetch=fake_fetch, ttl=0)
    s = agg.summary()
    assert s["read_only"] is True and s["live_execution"] is False
    assert "PancakeSwap" in s["public_ok"]
    assert "VVS Finance" in s["public_ok"]
    assert any("pump.fun" in x for x in s["public_ok"])
    assert any("MoonPay" in x for x in s["auth_or_unavailable"])
    assert any("PayBox" in x for x in s["auth_or_unavailable"])


def test_migrations_dry_run_and_async_simulation_report(live_srv):
    base, _, _ = live_srv
    c1 = _login(base, "sim1@example.com")
    c2 = _login(base, "sim2@example.com")

    # Migrations dry-run checklist
    st_m, mig, _ = _http(base + "/api/migrations/readiness", "GET", cookie=c1)
    assert st_m == 200 and mig["dry_run"] is True and mig["live_trading"] is False and mig["broadcasts_transactions"] is False
    stages = {x["stage"]: x for x in mig["stages"]}
    assert stages["paper"]["ready"] is True
    assert stages["testnet"]["ready"] is False
    assert stages["mainnet"]["ready"] is False

    # Start async background simulationReport
    st_s, started, _ = _http(base + "/api/simulation/report", "POST", {"sample_principal_usd": "5000", "stress_drop_pct": "50"}, cookie=c1)
    assert st_s == 200 and started["id"].startswith("sim-")
    rid = started["id"]

    # Poll until completed
    final = None
    for _ in range(40):
        st_p, job, _ = _http(base + f"/api/simulation/report/{rid}", "GET", cookie=c1)
        assert st_p == 200
        if job["status"] == "completed":
            final = job
            break
        time.sleep(0.05)
    assert final is not None and final["report"]["principal_protection"]["no_self_backing_rule"] == "ENFORCED"
    assert final["report"]["principal_protection"]["stress_test"]["projected_principal_shortfall_usd"] == "0"

    # Cross-account isolation: c2 cannot read c1's report
    st_other, _, _ = _http(base + f"/api/simulation/report/{rid}", "GET", cookie=c2)
    assert st_other == 404

    # Feature coverage check on /api/zeropoint-luck
    st_z, zpl, _ = _http(base + "/api/zeropoint-luck", "GET", cookie=c1)
    assert st_z == 200 and zpl["principal_protection"] is True and zpl["zeropoint_luck_mode"] == "score" and zpl["zeropoint_encryption"] == "AES-256-GCM"
