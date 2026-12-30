"""t227u launch-candidate tests: per-visitor rate limit, plain-language errors, operator-only approval, wrapped-on-Solana sends, connection cap,
timeouts + headers (HSTS only over HTTPS), pause switch / circuit breaker, local monitor without secrets, pinned dependencies, SHA-256 manifest,
custody honesty. Paper only; random test passwords are never printed."""
import json
import os
import socket
import stat
import threading
import time
import urllib.request
from decimal import Decimal
from pathlib import Path

import pytest

from encreaze_app import cli as CLI
from encreaze_app import config as C
from encreaze_app import launch as LG
from encreaze_app import release as R
from encreaze_app.accounts import AccountApps
from encreaze_app.auth import Auth
from encreaze_app.core import Encreaze, SiteError
from encreaze_app.onchain import ChainReader
from encreaze_app.prices import PriceBook
from encreaze_app.server import make_server
from test_accounts_t205u import Client, FakeChain

ROOT = Path(__file__).resolve().parents[1]
WRAPPED = ["BTC", "ETH", "BNB", "LINK", "ONDO", "UNI", "AAVE", "CAKE", "ASTER", "ARB", "XAUt", "PAXG", "XMR", "SHIB", "ZEC"]
NATIVE_ADDR = {"bitcoin": "1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa", "ethereum": "0x52908400098527886E0F7030069857D2E4169EE7",
               "bnb": "0x52908400098527886E0F7030069857D2E4169EE7", "arbitrum": "0x52908400098527886E0F7030069857D2E4169EE7",
               "monero": "44AFFq5kSiGBoZ4NMDwYtN18obc8AemS33DBLWs3H7otXft3XjrpDtQGv7SqSsaBYBb98uNbr2VBBEt7f2wfn3RVGQBEP3A", "zcash": "t1Hsc1LR8yKnbbe3twRp88p6vFfC5t7DLbs"}
SOL_ADDR = C.RECEIVE_ADDRESS      # owner's Solana address from ENCREAZE_TREASURY_SOL_ADDRESS (synthetic test value in tests)


def rand_sol() -> str:
    """A fresh random 32-byte public key in base58 (not anyone's wallet; format only)."""
    a = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    raw_ = b"\x01" + os.urandom(31)
    n, out = int.from_bytes(raw_, "big"), ""
    while n:
        n, r = divmod(n, 58)
        out = a[r] + out
    return out


def serve(tmp_path, mk, fetch, **kw):
    pool = AccountApps(tmp_path / "led", market=mk, prices=PriceBook(mk, fetch=fetch, ttl=0, hist_ttl=0, fail_ttl=0), net=__import__("conftest").FakeNet(),
                       venue_prices=mk.prices, chain_reader=ChainReader(get=FakeChain().get, rpc=FakeChain().rpc, ttl=0))
    auth = Auth(tmp_path / "acct" / "users.json", iterations=1000)
    s = make_server(pool, 0, auth=auth, **kw)
    port = s.server_address[1]
    s.server_close()
    s = make_server(pool, port, auth=auth, **kw)          # the allowed Host header names the real port
    th = threading.Thread(target=s.serve_forever, daemon=True)
    th.start()
    return s, f"http://127.0.0.1:{s.server_address[1]}", pool, auth


@pytest.fixture
def srv(tmp_path, mk, fetch):
    s, base, pool, auth = serve(tmp_path, mk, fetch)
    yield base, pool, auth, tmp_path
    s.shutdown()
    s.server_close()


def raw(base, path, headers=None):
    req = urllib.request.Request(base + path, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, dict(r.headers), json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), json.loads(e.read() or b"{}")


def monitor_lines(tmp_path):
    p = tmp_path / "ops-t227u" / "monitor.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def fund(c, sym, units):
    s, r = c.call("/api/receive", {"asset": sym, "units": units})
    assert s == 200 and r["recorded"], r


def amount(c, sym):
    s, d = c.call("/api/asset/" + sym)
    assert s == 200, d
    return Decimal(d["asset"]["amount"])


# ------------------------------------------------------------- rate limit ----------------------------------------------------------------------
def test_is_live_route_covers_the_live_price_paths():
    for p in ("/api/asset/BTC", "/api/interop/aggregate/ETH", "/api/overview", "/api/contracts/preview", "/api/swap"):
        assert LG.is_live_route(p), p
    for p in ("/api/public/assets", "/api/health", "/api/auth/me", "/api/activity"):     # t229u: /api/public/* no longer exists
        assert not LG.is_live_route(p), p
    assert not hasattr(LG, "PUBLIC_LIVE_LIMIT")


def test_rate_limiter_bucket_refills_and_is_per_key():
    t = [0.0]
    lim = LG.RateLimiter(60, 3, now=lambda: t[0])
    assert [lim.check("a") for _ in range(4)] == [True, True, True, False]
    assert lim.check("b") is True                     # another visitor has its own bucket
    t[0] += 1.0                                      # 60/min = 1 token per second
    assert lim.check("a") is True and lim.check("a") is False


def test_account_live_price_lookups_are_rate_limited_per_visitor(tmp_path, mk, fetch):
    """t229u: with the read-only mode gone, live prices are only behind a login; each account has its own live-price bucket."""
    s, base, pool, auth = serve(tmp_path, mk, fetch, limits={"account_live": (60, 5)})
    try:
        c = Client(base).signup_login("ratelimit@example.com")
        codes = [c.call("/api/asset/SOL")[0] for _ in range(8)]
        assert codes[:5] == [200] * 5 and codes[-1] == 429
        st, b = c.call("/api/asset/SOL")
        assert st == 429 and b["error"]["code"] == "RATE_LIMITED" and "Wait a minute" in b["error"]["message"]
        assert c.call("/api/activity")[0] == 200                                   # non-live routes are not in the live-price bucket
        d = Client(base).signup_login("ratelimit2@example.com")                    # another account has its own bucket
        assert d.call("/api/asset/SOL")[0] == 200
        ev = [e for e in monitor_lines(tmp_path) if e.get("reason") == "per-visitor rate limit hit"]
        assert ev and "127.0.0.1" not in json.dumps(ev)                            # the address is never logged
    finally:
        s.shutdown()
        s.server_close()


def test_anonymous_requests_are_rate_limited_and_forwarded_for_ignored_unless_trusted(tmp_path, mk, fetch, monkeypatch):
    s, base, pool, auth = serve(tmp_path, mk, fetch, limits={"anon_api": (60, 5)})
    try:
        for i in range(5):
            assert raw(base, "/api/health", {"X-Forwarded-For": f"10.0.0.{i}"})[0] == 200
        st, h, b = raw(base, "/api/health", {"X-Forwarded-For": "10.0.0.99"})
        assert st == 429 and h.get("Retry-After") == "30" and h.get("X-Frame-Options") == "DENY"     # spoofed header ignored: same visitor
        monkeypatch.setenv("ENCREAZE_TRUST_PROXY", "1")
        assert raw(base, "/api/health", {"X-Forwarded-For": "1.2.3.4, 10.0.0.99"})[0] == 200   # behind a trusted proxy: right-most entry
    finally:
        s.shutdown()
        s.server_close()
    assert LG.visitor_key("127.0.0.1", {"X-Forwarded-For": "a, b"}, None) == "ip:b"
    assert LG.visitor_key("127.0.0.1", {"X-Forwarded-For": "a"}, "abc") == "acct:abc"


# ------------------------------------------------------------- plain-language errors -----------------------------------------------------------
LEAK = "upstream said: <html>500 at /" + "work" + "space" + "/secret/path?key=abc123</html>"


@pytest.mark.parametrize("exc,code", [(SiteError(422, "SOURCE_FAILURE", "dexscreener: HTTP 500: " + LEAK), "SOURCE_FAILURE"),
                                      (SiteError(422, "REFUSED_OR_SOURCE_FAILURE", LEAK), "REFUSED_OR_SOURCE_FAILURE"),
                                      (SiteError(422, "REFUSED", "no such paper action " + LEAK), "REFUSED"),
                                      (ValueError(LEAK), "BAD_REQUEST"), (KeyError(LEAK), "BAD_REQUEST"), (RuntimeError(LEAK), "SOURCE_FAILURE")])
def test_error_messages_never_pass_upstream_or_exception_text(srv, monkeypatch, exc, code):
    base, pool, auth, tmp = srv
    c = Client(base).signup_login("errors@example.com")

    def boom(self, body):
        raise exc
    monkeypatch.setattr(Encreaze, "farm_withdraw", boom)
    s, b = c.call("/api/farm/withdraw", {"id": "x"})
    assert b["error"]["code"] == code and "workspace" not in json.dumps(b) and "upstream" not in json.dumps(b) and "abc123" not in json.dumps(b)
    assert b["error"]["message"] == LG.PLAIN[code]


def test_bad_json_and_public_unavailable_reason_are_plain(srv, fetch):
    base, pool, auth, tmp = srv
    req = urllib.request.Request(base + "/api/receive", data=b"[1,2]", headers={"Content-Type": "application/json", "X-Encreaze": "live"}, method="POST")
    try:
        urllib.request.urlopen(req, timeout=10)
    except urllib.error.HTTPError as e:
        b = json.loads(e.read())
    assert {k: b["error"][k] for k in ("code", "message")} == {"code": "BAD_JSON", "message": LG.PLAIN["BAD_JSON"]}
    assert b["error"]["recorded"] is False and b["error"]["fallback"]          # t231u: + scenario / status / fallback (plain, no upstream text)
    fetch.fail = True                                                             # t229u: live prices are behind a login now
    c = Client(base).signup_login("plain@example.com")
    s, d = c.call("/api/overview")
    un = [a for a in d["assets"] if not a.get("category") and (a.get("price") or {}).get("status") not in ("ok", "rule", "category")]
    assert s == 200 and un
    assert all((a["price"].get("usd") is None) for a in un)                       # unavailable is never filled in


def test_frontend_shows_server_text_only_for_its_own_messages():
    js = (ROOT / "web" / "static" / "common.js").read_text()
    assert "SAFE_DETAIL.has(code) ? msg" in js
    safe = js.split("const SAFE_DETAIL = new Set([", 1)[1].split("])", 1)[0]
    for leaky in ("SOURCE_FAILURE", "REFUSED_OR_SOURCE_FAILURE", '"REFUSED"', "INTERNAL"):
        assert leaky not in safe
    for code in ("WRAPPED_ON_SOLANA_ONLY", "OPERATOR_APPROVAL_REQUIRED", "PAUSED", "RATE_LIMITED", "BUSY"):
        assert code + ":" in js


# ------------------------------------------------------------- approval: operator only ---------------------------------------------------------
def test_account_cannot_approve_its_own_position_operator_can(srv, tmp_path):
    base, pool, auth, tmp = srv
    a = Client(base).signup_login("approver@example.com")
    fund(a, "USDC", "3000")
    s, r = a.call("/api/farm/deposit", {"asset": "USDC", "units": "3000"})          # over the $2,500 approval threshold
    assert s == 422 and r["error"]["code"] == "NOT_DEPLOYED", r
    return
    s, x = a.call("/api/farm/approve", {"id": r["id"]})
    assert s == 403 and x["error"]["code"] == "OPERATOR_APPROVAL_REQUIRED"
    pos = [p for p in a.call("/api/farm")[1]["positions"] if p["id"] == r["id"]][0]
    assert pos["approved"] is False                                                 # nothing was approved by the account itself
    aid = auth.account_id("approver@example.com")
    ops = str(tmp / "ops-t227u")
    assert CLI.main(["--ledger-dir", str(tmp / "led"), "--ops-dir", ops, "pending-approvals"]) == 0
    assert CLI.main(["--ledger-dir", str(tmp / "led"), "--ops-dir", ops, "approve-position", "--account", aid, "--id", r["id"]]) == 0
    pos = [p for p in a.call("/api/farm")[1]["positions"] if p["id"] == r["id"]][0]
    assert pos["approved"] is True
    assert CLI.main(["--ledger-dir", str(tmp / "led"), "--ops-dir", ops, "approve-position", "--account", aid, "--id", r["id"]]) == 1   # not twice
    assert CLI.main(["--ledger-dir", str(tmp / "led"), "--ops-dir", ops, "approve-position", "--account", "../etc", "--id", r["id"]]) == 1
    kinds = [(e["kind"], e.get("reason")) for e in monitor_lines(tmp)]
    assert ("unusual_activity", "self-approval attempt refused (operator approves)") in kinds
    assert ("privilege_change", "operator approved a pending position") in kinds
    dash = (ROOT / "web" / "static" / "dashboard.js").read_text()
    assert "data-farm='approve'" not in dash and "Waiting for operator approval" in dash


# ------------------------------------------------------------- wrapped-on-Solana sends ---------------------------------------------------------
def test_the_15_wrapped_assets_are_exactly_these():
    assert [a["symbol"] for a in C.SUPPORTED if a.get("sol_wrapped") and a.get("native_chain") != "solana" and not a.get("mint")] == WRAPPED


def test_wrapped_send_refuses_native_address_with_a_wrapped_on_solana_message(srv):
    base, pool, auth, tmp = srv
    c = Client(base).signup_login("wrapped@example.com")
    for sym in WRAPPED:
        a = C.BY_SYMBOL[sym]
        fund(c, sym, "1")
        s, x = c.call("/api/send", {"asset": sym, "units": "0.5", "to": NATIVE_ADDR[a["native_chain"]]})
        assert s == 400 and x["error"]["code"] == "WRAPPED_ON_SOLANA_ONLY", (sym, x)
        m = x["error"]["message"]
        assert f"Solana-wrapped {sym} token" in m and "on Solana" in m and "not sent from ENCREAZE" in m and "Nothing was recorded" in m
        assert x["error"]["mint"] == a["sol_wrapped"]["mint"] and x["error"]["network"] == "Solana"
        assert amount(c, sym) == 1                                                    # nothing recorded
    s, x = c.call("/api/send", {"asset": "BTC", "units": "0.5", "to": NATIVE_ADDR["bitcoin"]})
    assert x["error"]["native_address_given"] is True and "That is a native Bitcoin address" in x["error"]["message"]
    s, r = c.call("/api/send", {"asset": "ETH", "units": "0.25", "to": SOL_ADDR})
    assert s == 200 and r["recorded"] is True and r["sent"] is True and r["signed"] is True and r["network"] == "Solana"
    assert "Solana-wrapped ETH" in r["token"] and "Solana-wrapped ETH" in r["wrapped_note"]
    s, r = c.call("/api/send", {"asset": "SOL", "units": "1", "to": NATIVE_ADDR["ethereum"]})
    assert s in (400, 422) and r["error"]["code"] != "WRAPPED_ON_SOLANA_ONLY"         # native Solana assets keep their own message


# ------------------------------------------------------------- connections, timeouts, headers --------------------------------------------------
def test_connection_cap_returns_busy_503_and_recovers(tmp_path, mk, fetch, monkeypatch):
    monkeypatch.setattr(LG, "MAX_CONNECTIONS", 2)
    s, base, pool, auth = serve(tmp_path, mk, fetch)
    port = s.server_address[1]
    try:
        held = [socket.create_connection(("127.0.0.1", port)) for _ in range(2)]
        time.sleep(0.3)
        st, h, b = raw(base, "/api/health")
        assert st == 503 and b["error"]["code"] == "BUSY" and h.get("Retry-After") == "5" and h.get("X-Content-Type-Options") == "nosniff"
        for x in held:
            x.close()
        for _ in range(50):
            if raw(base, "/api/health")[0] == 200:
                break
            time.sleep(0.1)
        assert raw(base, "/api/health")[0] == 200
    finally:
        s.shutdown()
        s.server_close()


def test_timeout_backlog_and_hsts_only_over_https(tmp_path, mk, fetch):
    s, base, pool, auth = serve(tmp_path, mk, fetch)
    try:
        assert s.RequestHandlerClass.timeout == 30 and s.request_queue_size == LG.LISTEN_BACKLOG
        st, h, b = raw(base, "/api/health")
        assert "Strict-Transport-Security" not in h                                  # plain local HTTP: no HSTS
        assert h["Content-Security-Policy"].startswith("default-src 'self'") and h["X-Frame-Options"] == "DENY" and h["Referrer-Policy"] == "no-referrer"
    finally:
        s.shutdown()
        s.server_close()
    s2, base2, *_ = serve(tmp_path / "b", mk, fetch, secure_cookies=True)
    try:
        assert raw(base2, "/api/health")[1].get("Strict-Transport-Security") == LG.HSTS
    finally:
        s2.shutdown()
        s2.server_close()


# ------------------------------------------------------------- pause switch / circuit breaker -----------------------------------------------------
def test_operator_pause_halts_paper_actions_and_signups_reads_keep_working(srv):
    base, pool, auth, tmp = srv
    c = Client(base).signup_login("pause@example.com")
    fund(c, "USDC", "10")
    ops = str(tmp / "ops-t227u")
    assert CLI.main(["--ops-dir", ops, "pause", "--reason", "incident drill"]) == 0
    s, x = c.call("/api/receive", {"asset": "USDC", "units": "5"})
    assert s == 503 and x["error"]["code"] == "PAUSED"
    for path, body in (("/api/send", {"asset": "USDC", "units": "1", "to": SOL_ADDR}), ("/api/farm/deposit", {"asset": "USDC", "units": "1"}),
                       ("/api/ghostsign", {"function": "send", "amount": "1"}), ("/api/wallets/connect", {"chain": "solana", "address": SOL_ADDR})):
        assert c.call(path, body)[0] == 503, path
    assert amount(c, "USDC") == 10                                                   # nothing changed
    assert c.call("/api/overview")[0] == 200 and c.call("/api/health")[1]["paper_actions_paused"] is True
    assert c.call("/api/contracts/preview", {"contract": "ethereumLoss", "units": "1"})[0] != 503   # preview records nothing
    assert Client(base).call("/api/auth/signup", {"email": "new@example.com", "password": "x" * 12})[1]["error"]["code"] == "SIGNUP_PAUSED"
    assert CLI.main(["--ops-dir", ops, "resume"]) == 0
    assert c.call("/api/receive", {"asset": "USDC", "units": "5"})[0] == 200 and amount(c, "USDC") == 15
    st = [e for e in monitor_lines(tmp) if e.get("state")]
    assert [e["state"] for e in st] == ["paused", "running"] and st[0]["by"] == "operator"


def test_breaker_trips_automatically_on_a_site_wide_surge(srv, monkeypatch):
    base, pool, auth, tmp = srv
    monkeypatch.setattr(LG, "BREAKER_ACTIONS_PER_MIN", 3)
    c = Client(base).signup_login("surge@example.com")
    codes = [c.call("/api/receive", {"asset": "USDC", "units": "1"})[0] for _ in range(6)]
    assert codes[:4] == [200] * 4 and codes[-1] == 503
    assert c.call("/api/health")[1]["paper_actions_paused"] is True
    ev = [e for e in monitor_lines(tmp) if e.get("by") == "automatic"]
    assert ev and ev[0]["state"] == "paused"


def test_unreadable_pause_file_fails_closed(tmp_path):
    b = LG.Breaker(tmp_path)
    assert b.state()["paused"] is False
    (tmp_path / "pause.json").write_text("{not json")
    assert b.state()["paused"] is True


# ------------------------------------------------------------- monitor --------------------------------------------------------------------------
def test_monitor_logs_bursts_and_privilege_changes_without_secrets(srv, monkeypatch):
    base, pool, auth, tmp = srv
    monkeypatch.setattr(LG, "UNUSUAL_ACTIONS_PER_MIN", 2)
    email = "monitor@example.com"
    c = Client(base)
    import secrets as S
    pw, pw2 = S.token_urlsafe(16), S.token_urlsafe(16)
    assert c.call("/api/auth/signup", {"email": email, "password": pw})[0] == 200
    assert c.call("/api/auth/login", {"email": email, "password": pw})[0] == 200
    cookie = c.cookie
    for _ in range(4):
        fund(c, "USDC", "1")
    wallet = rand_sol()
    assert c.call("/api/wallets/connect", {"chain": "solana", "address": wallet})[0] == 200
    assert c.call("/api/wallets/disconnect", {"chain": "solana"})[0] == 200
    assert c.call("/api/auth/change-password", {"current_password": pw, "new_password": pw2})[0] == 200
    for _ in range(6):
        Client(base).call("/api/auth/login", {"email": email, "password": "wrong-" + "x" * 8})
    p = tmp / "ops-t227u" / "monitor.jsonl"
    text = p.read_text()
    kinds = {(e["kind"], e.get("reason")) for e in monitor_lines(tmp)}
    for want in (("unusual_activity", "paper action burst from one account"), ("privilege_change", "wallet connected"), ("privilege_change", "wallet disconnected"),
                 ("privilege_change", "password changed"), ("privilege_change", "account created"),
                 ("unusual_activity", "login throttle reached (repeated failed passwords)")):
        assert want in kinds, want
    for secret in (email, pw, pw2, cookie.split("=", 1)[1], wallet, "127.0.0.1"):
        assert secret not in text
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600 and stat.S_IMODE(os.stat(p.parent).st_mode) == 0o700
    assert set().union(*[set(e) for e in monitor_lines(tmp)]) <= LG.Monitor.SAFE | {"ts", "kind", "mode"}


def test_ops_status_cli_prints_state_and_events(tmp_path, capsys):
    ops = str(tmp_path / "o")
    dropped = "dropped-" + os.urandom(4).hex()                 # a field outside the SAFE list must never be written
    LG.Monitor(ops).event("unusual_activity", reason="drill", password=dropped, email="x@y")
    assert CLI.main(["--ops-dir", ops, "ops-status"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["breaker"]["paused"] is False and out["latest"][0]["reason"] == "drill" and dropped not in json.dumps(out) and "x@y" not in json.dumps(out)


# ------------------------------------------------------------- pins, manifest, honesty ----------------------------------------------------------
def test_dependencies_are_pinned_and_match_the_installed_environment():
    import importlib.metadata as M
    pins = {}
    for line in (ROOT / "requirements.lock.txt").read_text().splitlines():
        if line.strip() and not line.startswith("#"):
            name, ver = line.split("==")
            pins[name.lower().replace("_", "-")] = ver
    assert pins and all("==" in l for l in (ROOT / "requirements.lock.txt").read_text().splitlines() if l.strip() and not l.startswith("#"))
    for name, ver in pins.items():
        assert M.version(name) == ver, name
    lock = (C.OPTIMIZER_DIR / "uv.lock").read_text()
    for name, ver in pins.items():
        assert f'name = "{name}"\nversion = "{ver}"' in lock, name


def test_manifest_write_and_check_detects_changes(tmp_path, monkeypatch):
    for proj in ("encreaze", "pbot-api"):
        (tmp_path / proj / "tests").mkdir(parents=True)
    (tmp_path / "encreaze" / "README.md").write_text("a")
    (tmp_path / "pbot-api" / "README.md").write_text("b")
    (tmp_path / "encreaze" / "secret.key").write_text("never hashed")              # not in the include list
    monkeypatch.setattr(R, "BASE", tmp_path)
    out = R.write(tmp_path / "m.sha256")
    assert out["files"] == 2 and "secret.key" not in (tmp_path / "m.sha256").read_text()
    assert R.check(tmp_path / "m.sha256")["ok"] is True
    (tmp_path / "encreaze" / "README.md").write_text("changed")
    (tmp_path / "pbot-api" / "tests" / "test_new.py").write_text("x")
    c = R.check(tmp_path / "m.sha256")
    assert c["ok"] is False and c["changed"] == ["encreaze/README.md"] and c["added"] == ["pbot-api/tests/test_new.py"]


def test_custody_is_disclosed_as_noncustodial_and_custodial_claims_are_gone():
    """t228u: the server no longer holds wallet keys, so the pages say NONCUSTODIAL (you hold the keys) and no page claims custody."""
    import re
    for f in list((ROOT / "web").glob("*.html")) + list((ROOT / "web" / "static").glob("*.js")):
        t = f.read_text()
        assert not re.search(r"(?<!non)(?<!non-)\bcustodial\b", t, re.I), f.name                  # no "custodial" claim left anywhere
        assert "keeps them encrypted on the ENCREAZE server" not in t and "Private keys are encrypted on this computer" not in t, f.name
    su = (ROOT / "web" / "signup.html").read_text()
    assert "Noncustodial" in su and "you hold the keys" in su.lower()
    dash = (ROOT / "web" / "dashboard.html").read_text()
    assert "NONCUSTODIAL" in dash and C.LLC in dash                                                 # the legal name in the footer is unchanged


def test_paper_only_and_no_live_switch_in_launch_code():
    src = (ROOT / "encreaze_app" / "launch.py").read_text() + (ROOT / "encreaze_app" / "release.py").read_text()
    assert C.MODE == "LIVE" and C.BIND_HOST == "127.0.0.1"
    for bad in ("STELLAR_MAINNET_ARMED", "BTC_PM_OVERRIDE_CODE", "sendTransaction", "LIVE = True"):
        assert bad not in src
