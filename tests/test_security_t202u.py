"""t202u: security hardening + official token logos."""
import http.client
import json
import secrets
from pathlib import Path
from urllib.parse import urlparse

from encreaze_app import config as C
from test_http import COOKIE, get, login, post  # noqa: F401  (fixtures anon / srv come from test_http via conftest import below)
from test_http import anon, srv  # noqa: F401

MANIFEST = C.WEB / "static" / "logos" / "manifest.json"


def raw(url, method, path, body=b"", headers=None):
    u = urlparse(url)
    c = http.client.HTTPConnection(u.hostname, u.port, timeout=10)
    h = {"Host": f"127.0.0.1:{u.port}"}
    h.update(headers or {})
    c.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
    for k, v in h.items():
        c.putheader(k, v)
    c.endheaders()
    if body:
        c.send(body)
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, dict(r.getheaders()), data


def test_manifest_covers_every_asset_with_sources():
    m = json.loads(MANIFEST.read_text())
    by = {a["symbol"]: a for a in m["assets"]}
    assert [a["symbol"] for a in m["assets"]] == [a["symbol"] for a in C.SUPPORTED]       # same order, every asset
    for s in ("TOKENIZED-STOCKS", "GUAPI", "byWHO"):
        assert by[s]["status"] == "fallback" and by[s]["reason"]
    # t203u: Christian supplied the $pBOT logo himself; it has no public source URL.
    assert by["pBOT"]["status"] == "official" and by["pBOT"]["file"] == "/static/logos/pBOT.png"
    assert "t203u" in by["pBOT"]["source"]
    for a in m["assets"]:
        if a["status"] == "official":
            if a["symbol"] != "pBOT":
                assert a["source_url"].startswith("https://")
            assert a["original_sha256"] and a["file"].startswith("/static/logos/")
            assert (C.WEB / a["file"].lstrip("/")).is_file()
            if a.get("coingecko_symbol"):
                assert a["coingecko_symbol"].lower() == a["symbol"].lower()
            if a.get("onchain_symbol"):
                assert a["onchain_symbol"].lstrip("$").lower() == a["symbol"].lower()
                assert a["mint"] == C.BY_SYMBOL[a["symbol"]]["mint"]


def test_logos_served_locally_and_traversal_refused(anon):
    s, h, b = raw(anon, "GET", "/static/logos/BTC.png")
    assert s == 200 and h["Content-Type"] == "image/png" and b[:8] == b"\x89PNG\r\n\x1a\n"
    s, h, b = raw(anon, "GET", "/static/logos/manifest.json")
    assert s == 200 and json.loads(b)["assets"]
    for p in ("/static/logos/..%2F..%2Fencreaze_app%2Fauth.py", "/static/logos/../../encreaze_app/auth.py", "/static/logos/../style.css",
              "/static/logos/x/BTC.png", "/static/logos/BTC.svg", "/static/../encreaze_app/auth.py", "/static/logos/.%2E/common.js"):
        assert raw(anon, "GET", p)[0] == 404, p


def test_logos_referenced_only_from_local_paths():
    js = (C.WEB / "static" / "common.js").read_text() + (C.WEB / "static" / "dashboard.js").read_text()
    assert "coingecko.com" not in js and "ipfs" not in js and "jup.ag/token-icons" not in js


def test_security_headers(anon):
    s, h, _ = raw(anon, "GET", "/")
    assert s == 200
    for k in ("Content-Security-Policy", "X-Content-Type-Options", "X-Frame-Options", "Referrer-Policy", "Permissions-Policy", "Cross-Origin-Opener-Policy"):
        assert k in h, k
    assert "frame-ancestors 'none'" in h["Content-Security-Policy"] and "script-src 'self'" in h["Content-Security-Policy"]
    assert "Access-Control-Allow-Origin" not in h
    assert "Python" not in h.get("Server", "")


def test_negative_or_bad_content_length(anon):
    hdr = {"Content-Type": "application/json", "X-Encreaze": "paper"}
    assert raw(anon, "POST", "/api/auth/login", headers={**hdr, "Content-Length": "-1"})[0] == 400
    assert raw(anon, "POST", "/api/auth/login", headers={**hdr, "Content-Length": "abc"})[0] == 400
    assert raw(anon, "POST", "/api/auth/login", headers={**hdr, "Content-Length": "999999"})[0] == 413


def test_csrf_and_host_guards(anon):
    assert raw(anon, "POST", "/api/auth/logout", b"{}", {"Content-Type": "application/json", "Content-Length": "2"})[0] == 403          # no X-Encreaze
    assert raw(anon, "POST", "/api/auth/logout", b"{}", {"Content-Type": "text/plain", "X-Encreaze": "paper", "Content-Length": "2"})[0] == 403
    assert raw(anon, "GET", "/", headers={"Host": "evil.example"})[0] == 421


def test_huge_exponent_refused(srv):
    for v in ("1e999999999", "1E+30", "1e-40"):
        s, b = post(srv + "/api/receive", {"asset": "SOL", "units": v, "dry_run": True})
        assert s == 400, (v, s)
    s, b = post(srv + "/api/interop/route", {"chain": "solana", "asset": "SOL", "units": "1e999999999", "dry_run": True})
    assert s == 400
    s, b = post(srv + "/api/interop/protection-quote", {"asset": "SOL", "units": "1e999999999"})
    assert s == 400


def test_secret_in_note_or_memo_refused_and_not_stored(srv, app):
    seed = " ".join(["abandon"] * 11 + ["about"])
    key = "ab" * 32
    for note in (seed, "my key " + key):
        s, b = post(srv + "/api/receive", {"asset": "SOL", "units": "1", "note": note})
        assert s == 400 and b["error"]["code"] == "SECRET_REFUSED"
        assert note not in json.dumps(b)
    text = Path(app.wallet.ledger.path).read_text()
    assert "abandon" not in text and key not in text
    s, b = post(srv + "/api/receive", {"asset": "SOL", "units": "1", "note": "paper receipt from the desk test"})
    assert s == 200


def test_login_revokes_previous_session(anon):
    pw = secrets.token_urlsafe(16)
    assert post(anon + "/api/auth/signup", {"email": "fix@example.com", "password": pw})[0] == 200
    login(anon, "fix@example.com", pw)
    old = COOKIE["c"]
    s, h, _ = raw(anon, "POST", "/api/auth/login", json.dumps({"email": "fix@example.com", "password": pw}).encode(),
                  {"Content-Type": "application/json", "X-Encreaze": "paper", "Cookie": old,
                   "Content-Length": str(len(json.dumps({"email": "fix@example.com", "password": pw})))})   # the login request carries the old cookie
    assert s == 200
    new = h["Set-Cookie"].split(";")[0]
    assert old != new
    COOKIE["c"] = old
    assert json.loads(get(anon + "/api/auth/me")[1])["logged_in"] is False
    COOKIE["c"] = new
    assert json.loads(get(anon + "/api/auth/me")[1])["logged_in"] is True


def test_cookie_flags_and_accounts_dir_mode(anon, tmp_path):
    pw = secrets.token_urlsafe(16)
    post(anon + "/api/auth/signup", {"email": "ck@example.com", "password": pw})
    s, ck = login(anon, "ck@example.com", pw)
    assert "HttpOnly" in ck and "SameSite=Strict" in ck and "Path=/" in ck
    acct = tmp_path / "acct"
    assert oct(acct.stat().st_mode & 0o777) == "0o700"
    assert oct((acct / "users.json").stat().st_mode & 0o777) == "0o600"
    assert pw not in (acct / "users.json").read_text()


def test_wallet_connect_refuses_secrets(srv):
    for bad in (" ".join(["abandon"] * 11 + ["about"]), "ab" * 32, "S" + "A" * 55):
        s, b = post(srv + "/api/wallets/connect", {"chain": "solana", "address": bad})
        assert s == 400 and bad not in json.dumps(b)
    s, b = get(srv + "/api/wallets")
    assert json.loads(b)["wallets"] == {}


def test_no_live_switch_endpoint(srv):
    for p in ("/api/mode", "/api/live", "/api/mode/live", "/api/settings"):
        assert post(srv + p, {"mode": "LIVE"})[0] == 404
    assert json.loads(get(srv + "/api/health")[1])["mode"] == "PAPER"
