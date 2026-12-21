import json
import secrets
import threading
import urllib.error
import urllib.request

import pytest

from encreaze_app import config as C
from encreaze_app.auth import Auth
from encreaze_app.server import make_server


COOKIE = {}


def start(app, auth):
    s = make_server(app, 0, auth=auth)
    port = s.server_address[1]
    # rebuild with the real port so the Host check knows it
    s.server_close()
    s = make_server(app, port, auth=auth)
    t = threading.Thread(target=s.serve_forever, daemon=True)
    t.start()
    return s, f"http://127.0.0.1:{port}"


@pytest.fixture
def anon(app, tmp_path):
    COOKIE.clear()
    s, url = start(app, Auth(tmp_path / "acct" / "users.json", iterations=1000))
    yield url
    s.shutdown()
    s.server_close()


@pytest.fixture
def srv(anon):
    """a logged-in session (local test account, random password)"""
    pw = secrets.token_urlsafe(16)
    assert post(anon + "/api/auth/signup", {"email": "tester@example.com", "password": pw})[0] == 200
    login(anon, "tester@example.com", pw)
    return anon


def login(url, email, pw):
    h = {"Content-Type": "application/json", "X-Encreaze": "paper"}
    req = urllib.request.Request(url + "/api/auth/login", data=json.dumps({"email": email, "password": pw}).encode(), headers=h, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            ck = r.headers.get("Set-Cookie")
            COOKIE["c"] = ck.split(";")[0]
            return r.status, ck
    except urllib.error.HTTPError as e:
        return e.code, None


def get(url, headers=None):
    h = {"Cookie": COOKIE["c"]} if COOKIE.get("c") else {}
    h.update(headers or {})
    req = urllib.request.Request(url, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def post(url, body, headers=None):
    h = {"Content-Type": "application/json", "X-Encreaze": "paper"}
    if COOKIE.get("c"):
        h["Cookie"] = COOKIE["c"]
    h.update(headers or {})
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=h, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_landing_exact_text_footer_and_links(srv):
    s, html = get(srv + "/")
    assert s == 200
    assert "WELCOME TO ENCREAZE; A WEB3 ECOSYSTEM BUILT UPON PRINCIPAL PROTECTION" in html
    assert "Extensive Field Noncustodial Holdings LLC" in html
    assert 'id="api-button" href="/api-docs">ENCREAZE API<' in html
    assert 'href="/login"' in html and 'href="/signup"' in html   # t229u: the landing goes straight to sign-in (dashboard needs a login)


def test_dashboard_sections(srv):
    s, html = get(srv + "/dashboard")
    assert s == 200
    for t in ("Total (live)", "Receive", "Send", "Swap", "Farm", "Stake", "Live prices", "Name", "Symbol", "Amount", "Balance", "Price",   # t229u simple labels
              "ENCREAZE API", "Extensive Field Noncustodial Holdings LLC"):
        assert t in html


def test_api_docs_page_and_integration_doc(srv):
    s, html = get(srv + "/api-docs")
    assert s == 200 and "Prediction Market Optimizer API" in html
    s, body = get(srv + "/api/docs/integration")
    d = json.loads(body)
    assert s == 200 and d["file"] == "INTEGRATION.md" and "path" not in d and len(d["markdown"]) > 100
    s, body = get(srv + "/api/endpoints")
    paths = {e["path"] for e in json.loads(body)["endpoints"]}
    assert {"/v1/token/buy", "/v1/token/sell", "/v1/token/swap", "/v1/optimizer/deposit", "/v1/optimizer/use", "/v1/optimizer/allocate-winnings", "/v1/protection/backings"} <= paths


def test_overview_and_asset(srv):
    s, body = get(srv + "/api/overview")
    d = json.loads(body)
    assert s == 200 and d["balance"]["total_usd"] == "0" and d["receive_address"] == C.RECEIVE_ADDRESS and d["mode"] == "PAPER"
    s, body = get(srv + "/api/asset/SOL")
    d = json.loads(body)
    assert s == 200 and d["graph"]["status"] == "ok" and d["receive"]["address"] == C.RECEIVE_ADDRESS


def test_post_flow_and_errors(srv):
    s, d = post(srv + "/api/receive", {"asset": "USDC", "units": "25"})
    assert s == 200 and d["recorded"]
    s, d = post(srv + "/api/send", {"asset": "USDC", "units": "5", "to": C.DESK_USDC_ADDRESS})
    assert s == 200 and d["sent"] is False
    s, d = post(srv + "/api/send", {"asset": "USDC", "units": "500", "to": C.DESK_USDC_ADDRESS})
    assert s == 422 and d["error"]["code"] == "INSUFFICIENT_PAPER_BALANCE"


def test_post_requires_header(srv):
    s, d = post(srv + "/api/receive", {"asset": "USDC", "units": "1"}, {"X-Encreaze": "nope"})
    assert s == 403


def test_bad_host_rejected(srv):
    s, _ = get(srv + "/api/health", {"Host": "evil.example"})
    assert s == 421


def test_static_traversal_blocked(srv):
    s, _ = get(srv + "/static/..%2Fdashboard.html")
    assert s == 404


def test_refuses_non_loopback_bind(app):
    with pytest.raises(SystemExit):
        make_server(app, 0, host="0.0.0.0")
