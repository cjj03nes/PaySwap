"""t254u: Regression tests for Low security audit remediations (L-1..L-6, I-1),
zeropointLuck & zeropointIntelligence re-audit invariants, deployment artifacts, and local MAINNET_BLOCKED guard."""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import socket
import threading
from pathlib import Path

import pytest

from encreaze_app import auth as AU
from encreaze_app import config as C
from encreaze_app import migrations as MIG
from encreaze_app import server as SV
from encreaze_app import testnet as TN
from encreaze_app import testnet_keys as TK
from encreaze_app import zeropoint as ZP_MOD
from encreaze_app.accounts import AccountApps
from encreaze_app.db import Database
from encreaze_app.zeropoint import (
    zeropointEncryption,
    zeropointIntelligence,
    zeropointLuck,
    zeropointShield,
    zeropoint_suite_status,
)


def _start(tmp_path: Path, secure_cookies: bool = False, env_override: dict | None = None):
    old = {}
    if env_override:
        for k, v in env_override.items():
            old[k] = os.environ.get(k)
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    try:
        auth = AU.Auth(tmp_path / "accounts" / "users.json", iterations=1000)
        pool = AccountApps(tmp_path / "ledger")
        with socket.socket() as _s:
            _s.bind(('127.0.0.1', 0))
            _port = _s.getsockname()[1]
        srv = SV.make_server(
            pool,
            port=_port,
            auth=auth,
            require_login=True,
            secure_cookies=secure_cookies,
            ops_dir=tmp_path / "ops",
        )
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, auth


def _req(port: int, method: str, path: str, body: dict | None = None, headers: dict | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    h = {"Host": f"127.0.0.1:{port}"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
        h["X-Encreaze"] = "paper"
    if headers:
        h.update(headers)
    conn.request(method, path, body=data, headers=h)
    resp = conn.getresponse()
    raw = resp.read()
    hdrs = {k.lower(): v for k, v in resp.getheaders()}
    conn.close()
    return resp.status, hdrs, raw


# --- L-1: Bounded in-memory session store + expiry sweep ---
def test_l1_bounded_sessions_and_expiry_sweep(tmp_path: Path):
    now = [1000.0]
    auth = AU.Auth(tmp_path / "accounts" / "users.json", clock=lambda: now[0], iterations=1000, max_sessions=3)
    auth.signup("a@example.com", "StrongPass!2026a")
    auth.signup("b@example.com", "StrongPass!2026b")

    t1, _ = auth.login("a@example.com", "StrongPass!2026a")
    now[0] += 10
    t2, _ = auth.login("a@example.com", "StrongPass!2026a")
    now[0] += 10
    t3, _ = auth.login("b@example.com", "StrongPass!2026b")
    assert len(auth.sessions) == 3

    # 4th login must evict the oldest session (t1) so cap of 3 is never exceeded
    now[0] += 10
    t4, _ = auth.login("b@example.com", "StrongPass!2026b")
    assert len(auth.sessions) == 3
    assert auth.user_for(t1) is None
    assert auth.user_for(t4) == "b@example.com"

    # Advance past TTL: sweep purges all expired entries before inserting new session
    now[0] += AU.SESSION_TTL + 5
    t5, _ = auth.login("a@example.com", "StrongPass!2026a")
    assert len(auth.sessions) == 1
    assert auth.user_for(t5) == "a@example.com"


# --- L-2: GET /api/db/status and GET /api/db/ledger-index are read-only ---
def test_l2_get_db_routes_do_not_call_index_ledgers(tmp_path: Path, monkeypatch):
    srv, auth = _start(tmp_path)
    try:
        port = srv.server_address[1]
        auth.signup("reader@example.com", "StrongPass!2026r")
        st, hdrs, _ = _req(port, "POST", "/api/auth/login", {"email": "reader@example.com", "password": "StrongPass!2026r"})
        assert st == 200
        cookie = hdrs["set-cookie"].split(";", 1)[0]

        calls = []
        orig = TN.TestnetEngine.index_ledgers
        def spy(self):
            calls.append("called")
            return orig(self)
        monkeypatch.setattr(TN.TestnetEngine, "index_ledgers", spy)

        s1, _, _ = _req(port, "GET", "/api/db/status", headers={"Cookie": cookie})
        s2, _, _ = _req(port, "GET", "/api/db/ledger-index", headers={"Cookie": cookie})
        assert s1 == 200 and s2 == 200
        assert calls == [], "GET /api/db/* must not synchronously call index_ledgers()"

        # Explicit POST triggers indexing
        s3, _, body3 = _req(port, "POST", "/api/db/ledger-index", {}, headers={"Cookie": cookie})
        assert s3 == 200
        assert len(calls) == 1
        assert "indexed" in json.loads(body3)
    finally:
        srv.shutdown()
        srv.server_close()


# --- L-3: Malformed displayed_out returns 400 BAD_AMOUNT (not 500) ---
def test_l3_malformed_displayed_out_returns_400(tmp_path: Path):
    db = Database(tmp_path / "test.db")
    eng = TN.TestnetEngine(db=db, keys_path=tmp_path / ".testnet-keys.json")
    q = eng.quote("stellar", "1")
    for bad in ("not-a-number", "NaN", "Infinity", "-Infinity"):
        with pytest.raises(TN.TestnetError) as exc:
            eng.trade({"chain": "stellar", "action": "swap", "quote_id": q["quote_id"], "displayed_out": bad, "amount": "1"})
        assert exc.value.status == 400
        assert exc.value.code == "BAD_AMOUNT"


# --- L-4: OpenSSL native handle cleanup in testnet_keys.py ---
def test_l4_openssl_sign_and_free_handles():
    src = (C.ROOT / "encreaze_app" / "testnet_keys.py").read_text()
    for sym in ("EVP_PKEY_free", "EVP_PKEY_CTX_free", "EVP_MD_CTX_free", "OSSL_PARAM_BLD_free", "OSSL_PARAM_free", "BN_free"):
        assert sym in src, f"missing OpenSSL free call {sym}"
    # Smoke-test repeated keygen & signing to ensure no crash / double-free
    digest = hashlib.sha256(b"encreaze-t254u").digest()
    for _ in range(5):
        ed_priv, ed_pub = TK.ed25519_generate()
        assert TK.ed25519_public(ed_priv) == ed_pub
        assert len(TK.ed25519_sign(ed_priv, b"hello")) == 64
        ec_priv, ec_pub = TK.secp_generate()
        assert TK.secp_public(ec_priv) == ec_pub
        r, s, rec = TK.secp_sign_digest(ec_priv, digest)
        assert r > 0 and s > 0 and rec in (0, 1)


# --- L-5: Strict CSP (no style-src unsafe-inline) + ENCREAZE_COOKIE_SECURE & X-Forwarded-Proto ---
def test_l5_strict_csp_and_no_inline_styles():
    csp = SV.SECURITY_HEADERS["Content-Security-Policy"]
    assert "style-src 'self'" in csp
    assert "unsafe-inline" not in csp
    web_dir = C.ROOT / "web"
    for p in list(web_dir.glob("*.html")) + list((web_dir / "static").glob("*.js")):
        txt = p.read_text()
        assert "<style" not in txt.lower(), f"inline <style> found in {p}"
        assert not re.search(r"\bstyle\s*=", txt, re.IGNORECASE), f"inline style= found in {p}"


def test_l5_cookie_secure_env_and_forwarded_proto(tmp_path: Path):
    # 1. Default local HTTP: no ; Secure and no HSTS
    srv, auth = _start(tmp_path / "local")
    try:
        port = srv.server_address[1]
        auth.signup("u@example.com", "StrongPass!2026u")
        st, hdrs, _ = _req(port, "POST", "/api/auth/login", {"email": "u@example.com", "password": "StrongPass!2026u"})
        assert st == 200
        assert "; Secure" not in hdrs["set-cookie"]
        assert "strict-transport-security" not in hdrs

        # Behind HTTPS reverse proxy via X-Forwarded-Proto: https -> Secure cookie + HSTS
        st2, hdrs2, _ = _req(
            port,
            "POST",
            "/api/auth/login",
            {"email": "u@example.com", "password": "StrongPass!2026u"},
            headers={"X-Forwarded-Proto": "https"},
        )
        assert st2 == 200
        assert "; Secure" in hdrs2["set-cookie"]
        assert "max-age=" in hdrs2.get("strict-transport-security", "")
    finally:
        srv.shutdown()
        srv.server_close()

    # 2. Explicit ENCREAZE_COOKIE_SECURE=1 -> always Secure cookie + HSTS
    srv2, auth2 = _start(tmp_path / "prod", env_override={"ENCREAZE_COOKIE_SECURE": "1"})
    try:
        port2 = srv2.server_address[1]
        auth2.signup("p@example.com", "StrongPass!2026p")
        st3, hdrs3, _ = _req(port2, "POST", "/api/auth/login", {"email": "p@example.com", "password": "StrongPass!2026p"})
        assert st3 == 200
        assert "; Secure" in hdrs3["set-cookie"]
        assert "max-age=" in hdrs3.get("strict-transport-security", "")
    finally:
        srv2.shutdown()
        srv2.server_close()


# --- L-6: Sensitive directory permissions (0700) ---
def test_l6_sensitive_directory_permissions():
    for rel in ("accounts", "data", "ledger"):
        p = C.ROOT / rel
        if p.exists():
            assert (p.stat().st_mode & 0o777) == 0o700, f"{p} should be 0700"


# --- I-1: /testnet redirects to /login?next=/testnet ---
def test_i1_testnet_redirect_preserves_next(tmp_path: Path):
    srv, _ = _start(tmp_path)
    try:
        port = srv.server_address[1]
        s_tn, h_tn, _ = _req(port, "GET", "/testnet")
        s_db, h_db, _ = _req(port, "GET", "/dashboard")
        assert s_tn == 302 and h_tn["location"] == "/login?next=/testnet"
        assert s_db == 302 and h_db["location"] == "/login?next=/dashboard"
    finally:
        srv.shutdown()
        srv.server_close()


# --- zeropointLuck & zeropointIntelligence invariants ---
def test_zeropoint_suite_invariants():
    suite = zeropoint_suite_status()
    assert suite["zeropointLuck"]["mode"] == "score"
    assert suite["zeropointLuck"]["blocks"] is False
    assert suite["zeropointIntelligence"]["fabricated_data_allowed"] is False
    assert suite["zeropointEncryption"]["cipher"] == "AES-256-GCM"
    assert suite["zeropointShield"]["self_backing_forbidden"] is True
    assert ZP_MOD.ZEROPOINT_LUCK_MODE == "score"
    assert ZP_MOD.BLOCKS is False
    assert all(x is not None for x in (zeropointLuck, zeropointIntelligence, zeropointEncryption, zeropointShield))


# --- Deployment artifacts exist & contain zero real secrets ---
def test_deployment_artifacts_exist_and_clean():
    files = [
        C.ROOT / "netlify.toml",
        C.ROOT / "deploy" / "Dockerfile",
        C.ROOT / "deploy" / "render.yaml",
        C.ROOT / "deploy" / ".env.production.example",
        C.ROOT / "deploy" / "MAINNET-PREFLIGHT.md",
    ]
    secret_re = re.compile(r"(AKIA[0-9A-Z]{16}|sk_live_[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|S[A-Z2-7]{55})")
    for f in files:
        assert f.is_file(), f"missing deployment artifact {f}"
        txt = f.read_text()
        assert not secret_re.search(txt), f"secret-like pattern found in {f}"

    nt = (C.ROOT / "netlify.toml").read_text()
    assert 'publish = "web"' in nt
    csp_line = [l for l in nt.splitlines() if "Content-Security-Policy" in l][0]
    assert "style-src 'self'" in csp_line and "unsafe-inline" not in csp_line
    assert "Strict-Transport-Security" in nt
    assert 'from = "/explore"' in nt and "status = 404" in nt
    assert "https://api.encreaze.example/api/:splat" in nt

    df = (C.ROOT / "deploy" / "Dockerfile").read_text()
    assert "USER encreaze" in df

    ry = (C.ROOT / "deploy" / "render.yaml").read_text()
    assert "encreaze-postgres" in ry and "encreaze-redis" in ry and "ENCREAZE_COOKIE_SECURE" in ry


# --- Mainnet remains hard-blocked locally ---
def test_mainnet_remains_blocked_locally():
    with pytest.raises(TN.TestnetError) as exc:
        TN.guard_network({"network": "mainnet"})
    assert exc.value.status == 403
    assert exc.value.code == "MAINNET_BLOCKED"

    r = MIG.readiness()
    main = next(s for s in r["stages"] if s["stage"] == "mainnet")
    assert main["ready"] is False
    assert "BLOCKED" in main["status"]
    assert any("t254u" in str(c.get("note", "")) for c in main["checks"])
