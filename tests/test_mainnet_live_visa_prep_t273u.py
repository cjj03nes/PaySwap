"""t273u: Mainnet 5-factor arming gate, live trading kill-switch & pre-trade gate,
Visa Developer mTLS + SSRF/live guard, owner-only RBAC/CSRF endpoints, and read-only live mainnet RPC probes."""
from __future__ import annotations

import json
import os
import socket
import stat
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from encreaze_app import config as C
from encreaze_app import live_trading as LT
from encreaze_app import mainnet as MN
from encreaze_app import private_env as PE
from encreaze_app import visa_adapter as VISA
from encreaze_app.accounts import AccountApps
from encreaze_app.auth import Auth
from encreaze_app.prices import PriceBook
from encreaze_app.server import make_server
from tests.conftest import FakeFetch, FakeMarket, FakeNet

ENV_KEYS = (
    "ENCREAZE_MODE",
    "ENCREAZE_MAINNET_ARMED",
    "ENCREAZE_SOLANA_MAINNET_ARMED",
    "ENCREAZE_ETH_MAINNET_ARMED",
    "STELLAR_MAINNET_ARMED",
    "ENCREAZE_LIVE_MAX_TX_USD",
    "ENCREAZE_LIVE_MAX_DAILY_USD",
    "ENCREAZE_LIVE_MAX_SLIPPAGE_BPS",
    "ENCREAZE_VISA_API_USER_ID",
    "ENCREAZE_VISA_API_PASSWORD",
    "ENCREAZE_VISA_CERT_PEM",
    "ENCREAZE_VISA_KEY_PEM",
    "ENCREAZE_VISA_CA_BUNDLE_PEM",
    "ENCREAZE_VISA_API_BASE_URL",
    "ENCREAZE_VISA_LIVE_ARMED",
    "ENCREAZE_PRIVATE_ENV_ENC",
    "ENCREAZE_ENV_MASTER_KEY",
    "SOLANA_RPC_URL",
    "ETHEREUM_RPC_URL",
    "STELLAR_HORIZON_URL",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ENV_KEYS:
        monkeypatch.delenv(k, raising=False)


def _arm_all(monkeypatch, chain="solana"):
    monkeypatch.setenv("ENCREAZE_MODE", "LIVE")
    monkeypatch.setenv("ENCREAZE_MAINNET_ARMED", "1")
    monkeypatch.setenv(MN.CHAIN_ARM_FLAGS[chain], "1")
    monkeypatch.setenv("ENCREAZE_LIVE_MAX_TX_USD", "100")
    monkeypatch.setenv("ENCREAZE_LIVE_MAX_DAILY_USD", "500")
    monkeypatch.setenv("ENCREAZE_LIVE_MAX_SLIPPAGE_BPS", "50")


# ---------------------------------------------------------------------------
# 1. Default-closed & 5-factor Mainnet Arming Gate
# ---------------------------------------------------------------------------

def test_default_closed_mainnet_live_and_visa(tmp_path):
    ms = MN.mainnet_arm_status(data_dir=tmp_path)
    assert ms["armed"] is False and ms["mainnet_writes_blocked"] is True
    assert ms["mode"] == "PAPER" and ms["testnet_guard_intact"] is True
    for ch in MN.SUPPORTED_CHAINS:
        with pytest.raises(MN.MainnetError) as e:
            MN.require_mainnet_armed(ch, data_dir=tmp_path)
        assert e.value.status == 403 and e.value.code == "MAINNET_BLOCKED"

    ls = LT.live_trading_status(data_dir=tmp_path)
    assert ls["armed"] is False and ls["kill_switch_active"] is False and ls["max_slippage_bps"] == 50
    with pytest.raises(LT.LiveTradingError) as e2:
        LT.evaluate_live_order({"chain": "solana", "asset": "SOL", "backing_asset": "USDC", "notional_usd": 10, "simulated": True}, data_dir=tmp_path)
    assert e2.value.status == 403 and e2.value.code == "LIVE_TRADING_DISARMED"

    vs = VISA.status(data_dir=tmp_path)
    assert vs["status"] == "NOT_CONNECTED" and vs["connected"] is False and vs["guard"] == "SANDBOX_ONLY"
    vp = VISA.probe_helloworld(data_dir=tmp_path)
    assert vp["status"] == "NOT_CONNECTED" and vp["connected"] is False and vp["probed"] is False


@pytest.mark.parametrize("drop_var", [
    "ENCREAZE_MODE",
    "ENCREAZE_MAINNET_ARMED",
    "ENCREAZE_SOLANA_MAINNET_ARMED",
    "ENCREAZE_LIVE_MAX_TX_USD",
    "ENCREAZE_LIVE_MAX_DAILY_USD",
])
def test_mainnet_gate_blocks_if_any_single_factor_missing(monkeypatch, tmp_path, drop_var):
    _arm_all(monkeypatch, "solana")
    # Sanity: when all 5 factors present, solana is armed (still never broadcasts)
    assert MN.require_mainnet_armed("solana", data_dir=tmp_path)["armed"] is True
    # Drop one factor -> must immediately raise 403 MAINNET_BLOCKED
    monkeypatch.delenv(drop_var, raising=False)
    with pytest.raises(MN.MainnetError) as e:
        MN.require_mainnet_armed("solana", data_dir=tmp_path)
    assert e.value.status == 403 and e.value.code == "MAINNET_BLOCKED"


def test_mainnet_gate_rejects_tx_cap_exceeding_daily_cap_and_bad_chain(monkeypatch, tmp_path):
    _arm_all(monkeypatch, "ethereum")
    monkeypatch.setenv("ENCREAZE_LIVE_MAX_TX_USD", "600")
    monkeypatch.setenv("ENCREAZE_LIVE_MAX_DAILY_USD", "500")
    with pytest.raises(MN.MainnetError) as e:
        MN.require_mainnet_armed("ethereum", data_dir=tmp_path)
    assert e.value.status == 403 and e.value.code == "MAINNET_BLOCKED"

    with pytest.raises(MN.MainnetError) as e2:
        MN.require_mainnet_armed("dogecoin", data_dir=tmp_path)
    assert e2.value.status == 400 and e2.value.code == "UNSUPPORTED_CHAIN"


# ---------------------------------------------------------------------------
# 2. Persistent Kill-Switch & 7-Gate Live Trading Pre-Trade Controller
# ---------------------------------------------------------------------------

def test_kill_switch_overrides_armed_env_and_persists_0600(monkeypatch, tmp_path):
    _arm_all(monkeypatch, "solana")
    assert LT.live_trading_status(data_dir=tmp_path)["armed"] is True

    ks = LT.engage_kill_switch("anomaly detected", actor="owner-1", data_dir=tmp_path)
    assert ks["active"] is True and ks["reason"] == "anomaly detected"
    ks_file = tmp_path / LT.KILL_SWITCH_FILE
    assert stat.S_IMODE(ks_file.stat().st_mode) == 0o600
    assert LT.live_trading_status(data_dir=tmp_path)["armed"] is False

    with pytest.raises(MN.MainnetError) as e:
        MN.require_mainnet_armed("solana", data_dir=tmp_path)
    assert e.value.status == 403 and e.value.code == "MAINNET_BLOCKED"

    with pytest.raises(LT.LiveTradingError) as e2:
        LT.evaluate_live_order({"chain": "solana", "asset": "SOL", "backing_asset": "USDC", "notional_usd": 10, "simulated": True}, data_dir=tmp_path)
    assert e2.value.status == 403 and e2.value.code == "KILL_SWITCH_ACTIVE"

    # Disengage restores preflight evaluation
    ks2 = LT.disengage_kill_switch(actor="owner-1", data_dir=tmp_path)
    assert ks2["active"] is False
    res = LT.evaluate_live_order({"chain": "solana", "asset": "SOL", "backing_asset": "USDC", "notional_usd": 25, "slippage_bps": 20, "simulated": True}, data_dir=tmp_path)
    assert res["allowed"] is True and res["broadcast"] is False and res["zeropoint_shield"] == "VERIFIED"

    # Corrupted kill-switch file must fail closed
    ks_file.write_text("{corrupt json", encoding="utf-8")
    assert LT.is_kill_switch_active(data_dir=tmp_path) is True


def test_live_order_enforces_shield_caps_slippage_simulation_and_audit(monkeypatch, tmp_path):
    _arm_all(monkeypatch, "solana")
    # Self-backing forbidden
    with pytest.raises(LT.LiveTradingError) as e:
        LT.evaluate_live_order({"chain": "solana", "asset": "SOL", "backing_asset": "SOL", "notional_usd": 10, "simulated": True}, data_dir=tmp_path)
    assert e.value.status == 422 and e.value.code == "SELF_BACKING_FORBIDDEN"

    # Principal protection required
    with pytest.raises(LT.LiveTradingError) as e:
        LT.evaluate_live_order({"chain": "solana", "asset": "SOL", "backing_asset": "USDC", "notional_usd": 10, "simulated": True, "principal_protected": False}, data_dir=tmp_path)
    assert e.value.status == 422 and e.value.code == "PRINCIPAL_PROTECTION_REQUIRED"

    # Per-tx cap exceeded
    with pytest.raises(LT.LiveTradingError) as e:
        LT.evaluate_live_order({"chain": "solana", "asset": "SOL", "backing_asset": "USDC", "notional_usd": 150, "simulated": True}, data_dir=tmp_path)
    assert e.value.status == 422 and e.value.code == "MAX_TX_CAP_EXCEEDED"

    # Daily cap exceeded (seed daily usage to 480, cap is 500)
    (tmp_path / LT.DAILY_NOTIONAL_FILE).write_text(json.dumps({"date": LT._today_utc(), "used_usd": 480.0}), encoding="utf-8")
    with pytest.raises(LT.LiveTradingError) as e:
        LT.evaluate_live_order({"chain": "solana", "asset": "SOL", "backing_asset": "USDC", "notional_usd": 30, "simulated": True}, data_dir=tmp_path)
    assert e.value.status == 422 and e.value.code == "MAX_DAILY_CAP_EXCEEDED"

    # Slippage cap exceeded
    with pytest.raises(LT.LiveTradingError) as e:
        LT.evaluate_live_order({"chain": "solana", "asset": "SOL", "backing_asset": "USDC", "notional_usd": 10, "slippage_bps": 75, "simulated": True}, data_dir=tmp_path)
    assert e.value.status == 422 and e.value.code == "MAX_SLIPPAGE_EXCEEDED"

    # Simulation required
    with pytest.raises(LT.LiveTradingError) as e:
        LT.evaluate_live_order({"chain": "solana", "asset": "SOL", "backing_asset": "USDC", "notional_usd": 10, "slippage_bps": 10, "simulated": False}, data_dir=tmp_path)
    assert e.value.status == 422 and e.value.code == "SIMULATION_REQUIRED"

    # Immutable hash-chained audit log verified
    entries = LT.audit_entries(limit=20, data_dir=tmp_path)
    assert len(entries) >= 6
    for prev, cur in zip(entries, entries[1:]):
        assert cur["prev_hash"] == prev["entry_hash"]


# ---------------------------------------------------------------------------
# 3. Visa Developer mTLS Client, SSRF Protection, Live Gate & PEM Shredding
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad_url", [
    "http://sandbox.api.visa.com",
    "https://169.254.169.254/latest/meta-data",
    "https://127.0.0.1:8443",
    "https://evil.example",
    "https://user:pass@sandbox.api.visa.com",
    "https://sandbox.api.visa.com:8443",
])
def test_visa_ssrf_allowlist_blocks_arbitrary_and_http_urls(monkeypatch, tmp_path, bad_url):
    monkeypatch.setenv("ENCREAZE_VISA_API_BASE_URL", bad_url)
    with pytest.raises(VISA.VisaAdapterError) as e:
        VISA.probe_helloworld(data_dir=tmp_path)
    assert e.value.status == 403 and e.value.code == "VISA_SSRF_BLOCKED"


def test_visa_live_host_requires_both_flags_and_kill_switch_off(monkeypatch, tmp_path):
    monkeypatch.setenv("ENCREAZE_VISA_API_BASE_URL", "https://api.visa.com")
    # Neither flag -> 403 VISA_LIVE_BLOCKED
    with pytest.raises(VISA.VisaAdapterError) as e:
        VISA.probe_helloworld(data_dir=tmp_path)
    assert e.value.status == 403 and e.value.code == "VISA_LIVE_BLOCKED"

    # Only ENCREAZE_VISA_LIVE_ARMED -> still blocked
    monkeypatch.setenv("ENCREAZE_VISA_LIVE_ARMED", "1")
    with pytest.raises(VISA.VisaAdapterError) as e:
        VISA.probe_helloworld(data_dir=tmp_path)
    assert e.value.status == 403 and e.value.code == "VISA_LIVE_BLOCKED"

    # Both flags + kill-switch ENGAGED -> still blocked
    monkeypatch.setenv("ENCREAZE_MAINNET_ARMED", "1")
    LT.engage_kill_switch("halt", actor="owner", data_dir=tmp_path)
    with pytest.raises(VISA.VisaAdapterError) as e:
        VISA.probe_helloworld(data_dir=tmp_path)
    assert e.value.status == 403 and e.value.code == "VISA_LIVE_BLOCKED"

    # Disengage kill-switch -> host allowed, still returns NOT_CONNECTED because credentials unset
    LT.disengage_kill_switch(actor="owner", data_dir=tmp_path)
    res = VISA.probe_helloworld(data_dir=tmp_path)
    assert res["status"] == "NOT_CONNECTED" and res["host"] == "api.visa.com" and res["probed"] is False


def test_visa_mtls_temp_pem_shredded_and_secrets_redacted(monkeypatch, tmp_path):
    monkeypatch.setenv("ENCREAZE_VISA_API_USER_ID", "visa-user-SECRET-999")
    monkeypatch.setenv("ENCREAZE_VISA_API_PASSWORD", "visa-pass-SUPERSECRET-888")
    monkeypatch.setenv("ENCREAZE_VISA_CERT_PEM", "-----BEGIN CERTIFICATE-----\nINVALIDCERTSECRET\n-----END CERTIFICATE-----")
    monkeypatch.setenv("ENCREAZE_VISA_KEY_PEM", "-----BEGIN KEY-----\nINVALIDKEYSECRET\n-----END KEY-----")
    before = set(Path(tempfile.gettempdir()).glob("encreaze-visa-*"))
    with pytest.raises(VISA.VisaAdapterError) as e:
        VISA.probe_helloworld(data_dir=tmp_path)
    after = set(Path(tempfile.gettempdir()).glob("encreaze-visa-*"))
    assert after == before, "temp PEM directory was not cleaned up"
    assert e.value.code == "VISA_MTLS_CONFIG_ERROR"
    for secret in ("visa-user-SECRET-999", "visa-pass-SUPERSECRET-888", "INVALIDCERTSECRET", "INVALIDKEYSECRET"):
        assert secret not in e.value.message


def test_private_env_cannot_arm_mainnet_or_visa_live():
    key = "00" * 32
    for forbidden in ("ENCREAZE_MAINNET_ARMED", "ENCREAZE_VISA_LIVE_ARMED", "ENCREAZE_VISA_ARMED", "STELLAR_MAINNET_ARMED", "ENCREAZE_MODE"):
        with pytest.raises(PE.PrivateEnvError):
            PE.encrypt_private_env({forbidden: "1"}, key)


# ---------------------------------------------------------------------------
# 4. Owner-Only RBAC + CSRF on the 4 New Endpoints
# ---------------------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http(url: str, method: str = "GET", body=None, cookie: str | None = None, csrf: bool = True):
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
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=15) as r:
            return r.status, json.loads(r.read().decode("utf-8")), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8")), dict(e.headers)


def _login(base: str, email: str, pw: str = "ValidPassword123!") -> str:
    _http(base + "/api/auth/signup", "POST", {"email": email, "password": pw})
    st, _, hdrs = _http(base + "/api/auth/login", "POST", {"email": email, "password": pw})
    assert st == 200
    return (hdrs.get("Set-Cookie") or hdrs.get("set-cookie") or "").split(";", 1)[0]


@pytest.fixture()
def srv(tmp_path):
    auth = Auth(tmp_path / "accounts" / "users.json", iterations=1000)
    mk = FakeMarket()
    pr = PriceBook(mk, fetch=FakeFetch(), ttl=0)
    pool = AccountApps(tmp_path / "ledger", market=mk, prices=pr, net=FakeNet(), venue_prices=mk.prices, chain_reader=False)
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    httpd = make_server(pool, host="127.0.0.1", port=port, auth=auth, require_login=True, ops_dir=tmp_path / "ops")
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{port}"
    httpd.shutdown()
    httpd.server_close()


def test_new_endpoints_rbac_csrf_and_default_closed_behavior(srv):
    # Unauthenticated -> 401 LOGIN_REQUIRED (GETs) and 403 without CSRF or 401 with CSRF (POSTs)
    for ep in ("/api/mainnet/readiness", "/api/company/visa/probe"):
        st, body, _ = _http(srv + ep)
        assert st == 401 and body["error"]["code"] == "LOGIN_REQUIRED"
    for ep in ("/api/live/kill-switch", "/api/live/preflight"):
        st, body, _ = _http(srv + ep, "POST", {"action": "status"}, csrf=False)
        assert st == 403 and body["error"]["code"] == "FORBIDDEN"
        st2, body2, _ = _http(srv + ep, "POST", {"action": "status"}, csrf=True)
        assert st2 == 401 and body2["error"]["code"] == "LOGIN_REQUIRED"

    # Non-owner user -> 403 OWNER_ONLY on all 4 endpoints
    user_cookie = _login(srv, "regular-user@encreaze.example")
    for ep in ("/api/mainnet/readiness", "/api/company/visa/probe"):
        st, body, _ = _http(srv + ep, cookie=user_cookie)
        assert st == 403 and body["error"]["code"] == "OWNER_ONLY"
    for ep in ("/api/live/kill-switch", "/api/live/preflight"):
        st, body, _ = _http(srv + ep, "POST", {"action": "status"}, cookie=user_cookie)
        assert st == 403 and body["error"]["code"] == "OWNER_ONLY"

    # Owner user -> allowed; everything starts DISARMED / NOT_CONNECTED
    owner_cookie = _login(srv, C.owner_email())
    st, r, _ = _http(srv + "/api/mainnet/readiness", cookie=owner_cookie)
    assert st == 200 and r["mainnet"]["armed"] is False and r["live_trading"]["armed"] is False and r["visa"]["status"] == "NOT_CONNECTED"

    st, vp, _ = _http(srv + "/api/company/visa/probe", cookie=owner_cookie)
    assert st == 200 and vp["status"] == "NOT_CONNECTED" and vp["probed"] is False

    st, pf, _ = _http(srv + "/api/live/preflight", "POST", {"chain": "solana", "asset": "SOL", "backing_asset": "USDC", "notional_usd": 10, "simulated": True}, cookie=owner_cookie)
    assert st == 403 and pf["error"]["code"] == "LIVE_TRADING_DISARMED"

    # Engage and disengage kill-switch via owner endpoint
    st, ks1, _ = _http(srv + "/api/live/kill-switch", "POST", {"action": "engage", "reason": "drill"}, cookie=owner_cookie)
    assert st == 200 and ks1["kill_switch"]["active"] is True and ks1["live_trading_armed"] is False
    st, pf2, _ = _http(srv + "/api/live/preflight", "POST", {"chain": "solana", "asset": "SOL", "notional_usd": 10, "simulated": True}, cookie=owner_cookie)
    assert st == 403 and pf2["error"]["code"] == "KILL_SWITCH_ACTIVE"
    st, ks2, _ = _http(srv + "/api/live/kill-switch", "POST", {"action": "disengage"}, cookie=owner_cookie)
    assert st == 200 and ks2["kill_switch"]["active"] is False


# ---------------------------------------------------------------------------
# 5. Live Read-Only Mainnet RPC Probes + SSRF Rejection
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad_rpc", [
    "http://api.mainnet-beta.solana.com",
    "https://127.0.0.1:8899",
    "https://169.254.169.254/latest/meta-data",
    "https://localhost:8545",
])
def test_mainnet_rpc_probe_ssrf_blocked(bad_rpc):
    with pytest.raises(MN.MainnetError) as e:
        MN.validate_https_rpc_url(bad_rpc)
    assert e.value.status == 403 and e.value.code == "RPC_SSRF_BLOCKED"


def test_live_readonly_mainnet_rpc_probes():
    res = MN.probe_mainnet_rpcs(timeout=8.0)
    assert res["read_only"] is True and res["signing_performed"] is False
    assert res["solana"]["ok"] is True and isinstance(res["solana"]["slot"], int) and res["solana"]["slot"] > 0
    assert res["ethereum"]["ok"] is True and res["ethereum"]["chain_id"] == 1 and res["ethereum"]["block_number"] > 0
    assert res["stellar"]["ok"] is True and isinstance(res["stellar"]["latest_ledger"], int) and res["stellar"]["latest_ledger"] > 0
