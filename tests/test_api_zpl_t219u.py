"""t219u: zeropointLuck on the ENCREAZE API (SCORE ONLY): X-Zeropoint-Luck on every /api response, an interface score computed from the real server (dynamic + auth routes,
headers, host / CSRF / body limits, errors) and an API security-state score. Never blocks, never changes a balance, never key material. Plus the /api-docs fixes."""
import json
import urllib.error
import urllib.request
from pathlib import Path

from encreaze_app import config as C
from encreaze_app import server as SV
from encreaze_app import zeropoint as Z
from test_wallet_t208u import Client, site  # noqa: F401  (fixture)


def raw(base, method, path, cookie=None, body=None, headers=None):
    h = dict(headers or {})
    if cookie:
        h["Cookie"] = cookie
    data = None
    if body is not None:
        h.update({"Content-Type": "application/json", "X-Encreaze": "paper"})
        data = json.dumps(body).encode()
    req = urllib.request.Request(base + path, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        b = e.read()
        return e.code, {k.lower(): v for k, v in e.headers.items()}, (json.loads(b) if b else {})


def logged_in(base, email="zpl-t219u@example.com"):
    return Client(base).signup_login(email)


def report(c):
    s, z = c.call("/api/zeropoint-luck")
    assert s == 200
    return z


def test_api_docs_page_shows_the_document_file_and_the_zeropoint_card():
    js = (C.WEB / "static" / "docs.js").read_text()
    assert "esc(d.file)" in js and "d.path" not in js                      # t207u removed 'path' from /api/docs/*; the page printed "undefined"
    html = (C.WEB / "api.html").read_text()
    assert 'id="api-zpl"' in html and "X-Zeropoint-Luck" in html and "GET /api/zeropoint-luck" in html and "never blocks" in html
    assert "loadZpl()" in js and "/api/zeropoint-luck" in js


def test_docs_endpoint_returns_file_and_documents_zeropoint(site):  # noqa: F811
    base, auth, tmp = site
    s, h, b = raw(base, "GET", "/api/docs/integration")
    assert s == 200 and b["file"] == "INTEGRATION.md" and "path" not in b
    assert "zeropoint-luck" in b["markdown"] and "score only" in b["markdown"]


def test_every_api_response_carries_the_endpoints_score_header(site):  # noqa: F811
    base, auth, tmp = site
    c = logged_in(base)
    z = report(c)
    want = {x["endpoint"]: x["zeropointLuck"] for x in z["interface"]}
    cases = [("GET", "/api/health", None, "/api/health"), ("GET", "/api/overview", c.cookie, "/api/overview"), ("GET", "/api/asset/SOL", c.cookie, "/api/asset/<symbol>"),
             ("GET", "/api/receive/SOL", c.cookie, "/api/receive/<asset>"), ("GET", "/api/docs/spec", None, "/api/docs/<name>"), ("GET", "/api/overview", None, "/api/overview"),
             ("GET", "/api/zeropoint-luck", c.cookie, "/api/zeropoint-luck")]
    for method, path, cookie, ep in cases:
        s, h, b = raw(base, method, path, cookie)
        assert float(h["x-zeropoint-luck"]) == want[ep] and h["x-zeropoint-luck-mode"] == "score", (path, s, h)
    # a POST refused for a missing header still carries it; so does a POST that works
    s, h, b = raw(base, "POST", "/api/receive", c.cookie, None, {"Content-Type": "application/json"})
    assert s == 403 and float(h["x-zeropoint-luck"]) == want["/api/receive"]
    s, h, b = raw(base, "POST", "/api/receive", c.cookie, {"asset": "SOL", "units": "1"})
    assert s == 200 and float(h["x-zeropoint-luck"]) == want["/api/receive"]
    # not on static files, unknown routes or the pages
    for path in ("/static/common.js", "/api/nope", "/", "/api-docs"):
        assert "x-zeropoint-luck" not in raw_headers(base, path), path


def raw_headers(base, path):
    req = urllib.request.Request(base + path)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return {k.lower() for k in r.headers}
    except urllib.error.HTTPError as e:
        return {k.lower() for k in e.headers}


def test_security_headers_come_from_one_dict_and_other_methods_get_json_405(site):  # noqa: F811
    base, auth, tmp = site
    for method in ("PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"):
        req = urllib.request.Request(base + "/api/health", method=method)
        try:
            urllib.request.urlopen(req, timeout=10)
            raise AssertionError("expected 405")
        except urllib.error.HTTPError as e:
            h = {k.lower(): v for k, v in e.headers.items()}
            assert e.code == 405 and h["cache-control"] == "no-store" and h["x-content-type-options"] == "nosniff"
    s, h, b = raw(base, "GET", "/api/health")
    for k, v in SV.SECURITY_HEADERS.items():
        assert h[k.lower()] == v


def test_interface_covers_dynamic_auth_and_every_route_with_computed_factors(site):  # noqa: F811
    base, auth, tmp = site
    z = report(logged_in(base))
    iface = {(x["method"], x["endpoint"]): x for x in z["interface"]}
    for m, e in [("GET", "/api/asset/<symbol>"), ("GET", "/api/receive/<asset>"), ("GET", "/api/interop/aggregate/<asset>"), ("GET", "/api/interop/locations/<asset>"),
                 ("GET", "/api/docs/<name>"), ("POST", "/api/auth/signup"), ("POST", "/api/auth/login"), ("POST", "/api/auth/logout"), ("POST", "/api/auth/change-password"),
                 ("GET", "/api/zeropoint-luck"), ("POST", "/api/send"), ("POST", "/api/protection/enable")]:
        assert (m, e) in iface, (m, e)
    assert len(z["interface"]) == len(Z.ZP._spec) >= 41
    for x in z["interface"]:
        assert x["mode"] == "score" and x["blocks"] is False and 0 <= x["zeropointLuck"] <= 100 and x["checked"] == len(x["factors"])
        assert x["zeropointLuck"] == round(x["passed"] * 100 / x["checked"], 1) and all(v["evidence"] for v in x["factors"].values())
        assert x["factors"]["paper_mode"]["pass"] and x["factors"]["loopback_only"]["pass"] and x["factors"]["login_or_public_by_design"]["pass"], x
    post = iface[("POST", "/api/send")]["factors"]
    assert post["csrf_header_and_json_required"]["pass"] and post["body_limited"]["pass"] and "csrf_header_and_json_required" not in iface[("GET", "/api/overview")]["factors"]
    assert "session_cookie_hardened" in iface[("POST", "/api/auth/login")]["factors"]
    assert iface[("GET", "/api/health")]["factors"]["login_or_public_by_design"]["evidence"].startswith("public by design")
    assert iface[("GET", "/api/overview")]["factors"]["login_or_public_by_design"]["evidence"] == "session login required"


def test_interface_factors_are_computed_not_typed_in(site):  # noqa: F811
    base, auth, tmp = site
    logged_in(base)
    zp = Z.ZeroPoint()
    facts = dict(Z.ZP._facts)
    spec = list(Z.ZP._spec)
    tests = Z.ZP._tests()
    good = {x["endpoint"]: x for x in zp._interface(spec, facts, tests)}
    bad_facts = {**facts, "headers": {}, "require_login": False, "bind": "0.0.0.0"}
    bad = {x["endpoint"]: x for x in zp._interface(spec, bad_facts, tests)}
    for ep in ("/api/overview", "/api/send"):
        f = bad[ep]["factors"]
        assert not f["security_headers"]["pass"] and not f["login_or_public_by_design"]["pass"] and not f["loopback_only"]["pass"]
        assert bad[ep]["zeropointLuck"] < good[ep]["zeropointLuck"]
    assert bad["/api/health"]["factors"]["login_or_public_by_design"]["pass"] is True       # public by design stays public by design


def test_api_security_state_holds_for_a_real_server_and_reads_file_modes(site):  # noqa: F811
    base, auth, tmp = site
    c = logged_in(base)
    z = report(c)
    st = z["security_state"]
    assert len(st) == 1 and st[0]["mode"] == "score" and st[0]["blocks"] is False
    failed = [n for n, v in st[0]["factors"].items() if not v["pass"]]
    assert failed == [] and st[0]["zeropointLuck"] == 100.0, failed
    ev = " ".join(v["evidence"] for v in st[0]["factors"].values())
    assert "0o600" in ev and "0o700" in ev
    assert z["summary"]["security_state"]["count"] == 1 and z["summary"]["interface"]["count"] == len(z["interface"])
    assert st[0]["factors"]["noncustodial_no_server_wallet_keys"]["pass"] is True        # t228u: no master key / key vault on the server
    # a readable public-wallet registry would lower the score (and only the score)
    import os
    from ncclient import create_wallet
    create_wallet(c)
    os.chmod(auth.registry.path, 0o644)
    try:
        z2 = report(c)                      # same session: the server (not a new sign-up) reads the file mode
        f2 = z2["security_state"][0]["factors"]
        assert not f2["public_wallet_registry_private"]["pass"] and z2["security_state"][0]["zeropointLuck"] < 100.0
    finally:
        os.chmod(auth.registry.path, 0o600)


def test_scoring_never_changes_a_balance_or_blocks(site):  # noqa: F811
    base, auth, tmp = site
    c = logged_in(base)
    assert c.call("/api/receive", {"asset": "USDC", "units": "10"})[1]["recorded"] is True
    def stable(d):      # t227u: drop fetch timestamps (the fixture price book has ttl=0, so 'at' moved when a second boundary passed: a flaky compare)
        if isinstance(d, dict):
            return {k: stable(v) for k, v in d.items() if k not in ("at", "as_of", "fetched_at", "ts", "priced_at")}   # t230u: priced_at also moves across a second boundary
        if isinstance(d, list):
            return [stable(x) for x in d]
        return d
    before = json.dumps(stable(c.call("/api/overview")[1]), sort_keys=True)
    for _ in range(3):
        report(c)
    after = json.dumps(stable(c.call("/api/overview")[1]), sort_keys=True)
    assert before == after
    s, b = c.call("/api/health")
    assert s == 200 and "zeropoint" not in json.dumps(b).lower()           # existing bodies carry no score field
    assert c.call("/api/receive", {"asset": "SOL", "units": "1"})[1]["recorded"] is True


def test_report_is_cached_per_route_set_and_not_key_material(site):  # noqa: F811
    base, auth, tmp = site
    c = logged_in(base)
    report(c)
    first = Z.ZP._static
    z = report(c)
    assert Z.ZP._static is first                                          # the code-derived groups are not rebuilt on every call
    text = json.dumps(z)
    assert c.cookie.split("=")[1] not in text and "enc_session" not in text
    for mod in ("auth", "hdwallet", "wallet", "core", "accounts"):
        assert "zeropoint" not in (Path(C.ROOT) / "encreaze_app" / f"{mod}.py").read_text().lower(), mod
    srv = (Path(C.ROOT) / "encreaze_app" / "server.py").read_text()
    assert srv.count("ZP.score_for(") == 1 and Z.ZEROPOINT_LUCK_MODE == "score" and Z.BLOCKS is False
