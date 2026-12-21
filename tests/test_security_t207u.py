"""t207u launch-readiness security checks (offline; random passwords, never printed)."""
import json
import secrets

import pytest

from encreaze_app.auth import Auth, AuthError
from test_accounts_t205u import Client, pool_srv  # noqa: F401
from test_http import start


def test_signup_does_not_reveal_existing_email_and_is_rate_limited(tmp_path):
    a = Auth(tmp_path / "u.json", iterations=1000)
    pw = secrets.token_urlsafe(14)
    r1 = a.signup("x@example.com", pw, client="1.2.3.4")
    r2 = a.signup("x@example.com", secrets.token_urlsafe(14), client="1.2.3.4")
    assert r1 == r2 and "created" not in r1
    a.login("x@example.com", pw)                       # the existing account was not changed by the second signup
    for i in range(3):
        a.signup(f"n{i}@example.com", pw, client="1.2.3.4")
    with pytest.raises(AuthError) as e:
        a.signup("n9@example.com", pw, client="1.2.3.4")
    assert e.value.status == 429
    a.signup("other@example.com", pw, client="5.6.7.8")   # another client is not blocked


def test_login_lockout_survives_restart_and_file_has_no_email(tmp_path):
    a = Auth(tmp_path / "u.json", iterations=1000)
    pw = secrets.token_urlsafe(14)
    a.signup("t@example.com", pw)
    for _ in range(5):
        with pytest.raises(AuthError):
            a.login("t@example.com", "wrong-password-x")
    b = Auth(tmp_path / "u.json", iterations=1000)         # "restart"
    with pytest.raises(AuthError) as e:
        b.login("t@example.com", pw)
    assert e.value.status == 429
    raw = (tmp_path / "throttle.json").read_text()
    assert "t@example.com" not in raw and pw not in raw


def test_change_password_ends_all_sessions(tmp_path):
    a = Auth(tmp_path / "u.json", iterations=1000)
    pw, pw2 = secrets.token_urlsafe(14), secrets.token_urlsafe(14)
    a.signup("c@example.com", pw)
    t1, _ = a.login("c@example.com", pw)
    t2, _ = a.login("c@example.com", pw)
    with pytest.raises(AuthError):
        a.change_password("c@example.com", "wrong-current-pw", pw2)
    assert a.change_password("c@example.com", pw, pw2)["changed"]
    assert a.user_for(t1) is None and a.user_for(t2) is None
    with pytest.raises(AuthError):
        a.login("c@example.com", pw)
    a.login("c@example.com", pw2)
    assert pw2 not in (tmp_path / "u.json").read_text()


def test_change_password_over_http_and_isolation(pool_srv):  # noqa: F811
    base, *_ = pool_srv
    c = Client(base)
    pw, pw2 = secrets.token_urlsafe(16), secrets.token_urlsafe(16)
    assert c.call("/api/auth/signup", {"email": "p@example.com", "password": pw})[0] == 200
    assert c.call("/api/auth/login", {"email": "p@example.com", "password": pw})[0] == 200
    s, r = c.call("/api/auth/change-password", {"current_password": pw, "new_password": pw2})
    assert s == 200 and r["changed"]
    assert c.call("/api/overview")[0] == 401           # session ended
    anon = Client(base)
    assert anon.call("/api/auth/change-password", {"current_password": pw2, "new_password": pw})[0] == 401


def test_no_local_paths_in_api_responses(pool_srv):  # noqa: F811
    base, *_ = pool_srv
    c = Client(base).signup_login("paths@example.com")
    for p in ("/api/docs/integration", "/api/ecosystem", "/api/endpoints", "/api/overview"):
        s, d = c.call(p)
        assert s == 200 and (" /" + "work" + "space") not in " " + json.dumps(d) and "/tmp/" not in json.dumps(d), p


def test_secure_cookie_flag_option(app, tmp_path):
    from encreaze_app.server import make_server
    import threading
    import urllib.request
    auth = Auth(tmp_path / "s" / "u.json", iterations=1000)
    pw = secrets.token_urlsafe(14)
    auth.signup("s@example.com", pw)
    s = make_server(app, 0, auth=auth, secure_cookies=True)
    port = s.server_address[1]
    s.server_close()
    s = make_server(app, port, auth=auth, secure_cookies=True)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/auth/login", data=json.dumps({"email": "s@example.com", "password": pw}).encode(),
                                 headers={"Content-Type": "application/json", "X-Encreaze": "paper"}, method="POST")
    with urllib.request.urlopen(req, timeout=10) as r:
        ck = r.headers["Set-Cookie"]
    s.shutdown()
    s.server_close()
    assert "; Secure" in ck and "HttpOnly" in ck and "SameSite=Strict" in ck


def test_bad_account_id_refused(pool_srv):  # noqa: F811
    _, pool, *_ = pool_srv
    for bad in ("../x", "ABCDEF0123456789", "", "0" * 15):
        with pytest.raises(ValueError):
            pool.for_account(bad)


def test_no_live_switch_anywhere(pool_srv):  # noqa: F811
    base, *_ = pool_srv
    c = Client(base).signup_login("live@example.com")
    for p in ("/api/live", "/api/mode", "/api/live/enable", "/api/settings"):
        assert c.call(p, {"mode": "LIVE"})[0] == 404
    assert c.call("/api/health")[1]["mode"] == "PAPER"
