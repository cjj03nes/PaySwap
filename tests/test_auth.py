"""t199u: local email + password accounts, sessions, logout, wallet connect (public addresses only)."""
import json
import os
import secrets
import stat

import pytest

from encreaze_app import config as C
from encreaze_app.auth import Auth, AuthError, check_pw
from test_http import COOKIE, get, login, post  # noqa: F401  (fixtures anon / srv come from test_http via conftest import below)
from test_http import anon, srv  # noqa: F401

PW = secrets.token_urlsafe(14)


def test_signup_login_wrong_password_duplicate_logout(anon):
    s, d = post(anon + "/api/auth/signup", {"email": "Christian@Example.com", "password": PW})
    assert s == 200 and d == {"email": "christian@example.com", "status": Auth.SIGNUP_GENERIC}
    s, d2 = post(anon + "/api/auth/signup", {"email": "christian@example.com", "password": PW + "other"})
    assert s == 200 and d2 == d          # t207u: same answer for an existing email (no enumeration); the existing account is unchanged
    s, _ = login(anon, "christian@example.com", PW + "x")
    assert s == 401
    s, ck = login(anon, "christian@example.com", PW)
    assert s == 200 and "HttpOnly" in ck and "SameSite=Strict" in ck
    s, body = get(anon + "/api/auth/me")
    assert json.loads(body)["email"] == "christian@example.com"
    s, html = get(anon + "/dashboard")
    assert s == 200 and "Live prices" in html and "Connect wallet" in html   # t229u: simple dashboard (live data first)
    s, d = post(anon + "/api/auth/logout", {})
    assert s == 200
    s, body = get(anon + "/api/overview")
    assert s == 401


def test_gating_and_public_landing(anon):
    s, html = get(anon + "/")
    assert s == 200 and "WELCOME TO ENCREAZE; A WEB3 ECOSYSTEM BUILT UPON PRINCIPAL PROTECTION" in html and "Extensive Field Noncustodial Holdings LLC" in html
    s, html = get(anon + "/login")
    assert s == 200 and 'type="password"' in html
    s, html = get(anon + "/signup")
    assert s == 200 and "Sign up" in html
    s, _ = get(anon + "/api/overview")
    assert s == 401
    import urllib.request
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    op = urllib.request.build_opener(NoRedirect)
    try:
        op.open(anon + "/dashboard")
        code = 200
    except urllib.error.HTTPError as e:
        code, loc = e.code, e.headers.get("Location")
    assert code == 302 and loc == "/login?next=/dashboard"
    s, d = post(anon + "/api/send", {"asset": "USDC", "units": "1", "to": C.RECEIVE_ADDRESS})
    assert s == 401


def test_weak_password_and_bad_email(anon):
    assert post(anon + "/api/auth/signup", {"email": "a@b.co", "password": "short"})[1]["error"]["code"] == "WEAK_PASSWORD"
    assert post(anon + "/api/auth/signup", {"email": "not-an-email", "password": PW})[1]["error"]["code"] == "BAD_EMAIL"


def test_password_stored_hashed_only(tmp_path):
    a = Auth(tmp_path / "u.json", iterations=1000)
    a.signup("x@example.com", PW)
    raw = (tmp_path / "u.json").read_text()
    assert PW not in raw and "pbkdf2_sha256$1000$" in raw
    assert stat.S_IMODE(os.stat(tmp_path / "u.json").st_mode) == 0o600
    u = json.loads(raw)["users"]["x@example.com"]
    assert check_pw(PW, u["pw"]) and not check_pw(PW + "!", u["pw"])


def test_login_throttle(tmp_path):
    a = Auth(tmp_path / "u.json", iterations=1000)
    a.signup("t@example.com", PW)
    for _ in range(5):
        with pytest.raises(AuthError):
            a.login("t@example.com", "wrong-password")
    with pytest.raises(AuthError) as e:
        a.login("t@example.com", PW)
    assert e.value.status == 429


def test_wallet_connect_rejects_seed_phrase_and_keys(srv, tmp_path):
    phrase = " ".join(["abandon"] * 11 + ["about"])
    s, d = post(srv + "/api/wallets/connect", {"chain": "solana", "address": phrase})
    assert s == 400 and d["error"]["code"] == "SECRET_REFUSED" and "abandon" not in json.dumps(d)
    s, d = post(srv + "/api/wallets/connect", {"chain": "ethereum", "address": secrets.token_hex(32)})
    assert s == 400 and d["error"]["code"] == "SECRET_REFUSED"
    s, d = post(srv + "/api/wallets/connect", {"chain": "stellar", "address": "S" + "B" * 55})
    assert s == 400 and d["error"]["code"] == "SECRET_REFUSED"
    s, d = post(srv + "/api/wallets/connect", {"chain": "ethereum", "address": "0x123"})
    assert s == 400 and d["error"]["code"] == "BAD_ADDRESS"
    s, d = post(srv + "/api/wallets/connect", {"chain": "chainlink-cre", "address": "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"})
    assert s == 400 and d["error"]["code"] == "BAD_CHAIN"


def test_wallet_connect_public_addresses_and_receive_display(srv):
    s, d = post(srv + "/api/wallets/connect", {"chain": "bitcoin", "address": "1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa", "method": "manual"})
    assert s == 200 and d["stored"] == "public address only"
    s, d = post(srv + "/api/wallets/connect", {"chain": "stellar", "address": "GA5ZSEJYB37JRC5AVCIA5MOP4RHTM335X2KGX3IHOJAPP5RE34K4KZVN"})
    assert s == 200
    s, body = get(srv + "/api/receive/XLM")
    r = json.loads(body)
    assert r["address"] == "GA5ZSEJYB37JRC5AVCIA5MOP4RHTM335X2KGX3IHOJAPP5RE34K4KZVN" and "connected" in r["note"]
    s, body = get(srv + "/api/receive/BTC")
    r = json.loads(body)
    assert r["address"] == C.RECEIVE_ADDRESS and r["native"]["address"] == "1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa"
    s, body = get(srv + "/api/receive/SOL")
    assert json.loads(body)["address"] == C.RECEIVE_ADDRESS                    # site Solana receive address stays
    s, body = get(srv + "/api/wallets")
    w = json.loads(body)["wallets"]
    assert set(w) == {"bitcoin", "stellar"}
    s, d = post(srv + "/api/wallets/disconnect", {"chain": "bitcoin"})
    assert d["disconnected"]
    s, body = get(srv + "/api/receive/BCH")
    assert json.loads(body)["address"] is None


def test_interop_endpoints(srv):
    s, body = get(srv + "/api/interop")
    d = json.loads(body)
    assert s == 200 and d["chainlink_cre"]["live_cre"] is False and {c["id"] for c in d["chains"]} >= {"bitcoin", "ethereum", "bnb", "cronos", "pi", "stellar", "arbitrum", "robinhood", "solana", "chainlink-cre"}
    names = {m["name"]: m["status"] for m in d["integrations"]["markets"]}
    assert names["Polymarket"] == "research only" and names["Kalshi"] == "paper only"
    s, d = post(srv + "/api/interop/route", {"chain": "solana", "asset": "USDC", "units": "5", "dry_run": True})
    assert s == 200 and d["decision"] == "ROUTED" and d["recorded"] is False
