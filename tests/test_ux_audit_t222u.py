"""t222u: frictionless onboarding (read-only browse, first-time sign-in, wallet states, plain-language states), PAPER ghostSign approvals, the two paper
contracts (cheesepizzacheesecake 25 %, ethereumLoss 100 %) and the zeropointLuck security audit. Negative, edge-case and fuzz-style tests.
Offline fixtures only; random passwords never printed; nothing is signed or sent. No credential values appear in this file."""
import json
import random
import re
import urllib.request
from decimal import Decimal

import pytest

from encreaze_app import config as C
from encreaze_app import paper_contracts as PC
from encreaze_app import ux as UX
from encreaze_app import zeropoint as Z
from test_accounts_t205u import Client, pool_srv  # noqa: F401

PUBLIC = ("/api/public/overview", "/api/public/assets", "/api/public/endpoints", "/api/public/contracts")


def anon(base):
    return Client(base)


def page(base, path):
    with urllib.request.urlopen(base + path, timeout=20) as r:
        return r.status, r.read().decode()


def ledger_text(tmp):
    return "\n".join(p.read_text() for p in (tmp / "led").rglob("*.jsonl"))


# ------------------------------------------------------------ t229u: read-only browse REMOVED ----------------------------------------------------------
def test_read_only_mode_is_removed(pool_srv):
    base = pool_srv[0]
    import urllib.error
    for p in ("/explore", "/static/explore.js", "/explore.html"):
        with pytest.raises(urllib.error.HTTPError) as e:
            page(base, p)
        assert e.value.code == 404, p
    assert not (C.WEB / "explore.html").exists() and not (C.WEB / "static" / "explore.js").exists()
    for p in PUBLIC:
        s, d = anon(base).call(p)
        assert s == 401 and "assets" not in d, p                       # no anonymous data at all
    a = Client(base).signup_login("ro-gone@example.com")
    for p in PUBLIC:
        assert a.call(p)[0] == 404, p                                  # the routes do not exist even when logged in
    s, h = page(base, "/")
    assert s == 200 and C.HEADLINE in h and "/explore" not in h and 'href="/login"' in h and 'href="/signup"' in h and 'id="api-button"' in h and C.LLC in h
    for f in list(C.WEB.glob("*.html")) + list((C.WEB / "static").glob("*.js")):
        t = f.read_text()
        assert 'href="/explore"' not in t and "/api/public/" not in t and "read-only" not in t.lower(), f.name


def test_only_health_and_login_state_are_public(pool_srv):
    base = pool_srv[0]
    assert anon(base).call("/api/health")[0] == 200 and anon(base).call("/api/auth/me")[0] == 200
    for p in ("/api/overview", "/api/asset/SOL", "/api/account-wallet", "/api/wallet/specs", "/api/endpoints", "/api/zeropoint-luck"):
        assert anon(base).call(p)[0] == 401, p


def test_sign_in_options_protection_explainer_and_wallet_states_direct():
    so = UX.sign_in_options()
    assert [x["method"] for x in so if x["available"]] == ["email_password"]
    pe = UX.protection_explainer()
    assert pe["fee_usd"] == "20" and set(pe["backings"]) == {"USYC", "USDY", "OUSG", "USDC"}
    assert [w["state"] for w in UX.wallet_states()] == ["disconnected", "connecting", "connected", "wrong_network"]
    assert any(e["path"] == "/v1/token/buy" for e in UX.public_endpoints())
    assert not hasattr(UX, "public_assets") and not hasattr(UX, "public_overview")


def test_logged_in_live_prices_and_unavailable_never_filled(pool_srv, fetch):
    base = pool_srv[0]
    a = Client(base).signup_login("live@example.com")
    s, d = a.call("/api/overview")
    assert s == 200
    by = {x["symbol"]: x for x in d["assets"]}
    assert by["SOL"]["price"]["status"] == "ok" and Decimal(str(by["SOL"]["price"]["usd"])) == 100
    fetch.fail = True
    s, d = a.call("/api/overview")
    assert s == 200
    for x in d["assets"]:
        if not x.get("category") and x["price"].get("status") not in ("ok", "rule", "category"):
            assert "usd" not in x["price"] or x["price"]["usd"] is None


def test_private_new_routes_need_login(pool_srv):
    base = pool_srv[0]
    assert anon(base).call("/api/ghostsign")[0] == 401
    assert anon(base).call("/api/ghostsign", {"function": "send", "amount": "1"})[0] == 401
    assert anon(base).call("/api/contracts/preview", {"contract": "ethereumLoss", "units": "1"})[0] == 401
    assert anon(base).call("/api/overview")[0] == 401


# ------------------------------------------------------------ ghostSign (paper) ------------------------------------------------------------------
def test_ghostsign_records_paper_approval_and_moves_nothing(pool_srv):
    base, pool, auth, tmp = pool_srv
    a = Client(base).signup_login("alice@example.com")
    a.call("/api/receive", {"asset": "USDC", "units": "50"})
    before = a.call("/api/overview")[1]["balance"]["total_usd"]
    wallet_before = ledger_text(tmp).count("WALLET_")
    s, r = a.call("/api/ghostsign", {"function": "send", "amount": "12.5", "asset": "USDC"})
    assert s == 200 and r["recorded"] is True and r["status"].startswith("confirmed")
    assert re.fullmatch(r"ghostsign-paper-v1:[0-9a-f]{64}", r["signature"])
    assert r["moves_funds"] is False and r["sent"] is False and r["signed"] is False and r["gas"]["sponsored"] is False
    assert "not a cryptographic signature" in r["signature_kind"]
    assert a.call("/api/overview")[1]["balance"]["total_usd"] == before
    assert ledger_text(tmp).count("WALLET_") == wallet_before
    s, lst = a.call("/api/ghostsign")
    assert s == 200 and lst["count"] == 1 and lst["chain_ok"] and lst["approvals"][0]["amount"] == "12.5"


def test_ghostsign_dry_run_records_nothing(pool_srv):
    base, _, _, tmp = pool_srv
    a = Client(base).signup_login("alice@example.com")
    s, r = a.call("/api/ghostsign", {"function": "swap", "amount": "1", "dry_run": True})
    assert s == 200 and r["recorded"] is False
    assert "GHOSTSIGN_APPROVAL" not in ledger_text(tmp)


@pytest.mark.parametrize("body,code", [
    ({"function": "send", "amount": "1", "signature": "user-supplied-value-123"}, "SIGNATURE_NOT_ACCEPTED"),
    ({"function": "rm_rf", "amount": "1"}, "UNKNOWN_FUNCTION"),
    ({"function": "", "amount": "1"}, "UNKNOWN_FUNCTION"),
    ({"function": "send", "amount": "0"}, "BAD_REQUEST"),
    ({"function": "send", "amount": "-3"}, "BAD_REQUEST"),
    ({"function": "send", "amount": "abc"}, "BAD_REQUEST"),
    ({"function": "send", "amount": "1e999999999"}, "BAD_REQUEST"),
    ({"function": "send", "amount": True}, "BAD_REQUEST"),
    ({"function": "send"}, "BAD_REQUEST"),
    ({"function": "send", "amount": "NaN"}, "BAD_REQUEST"),
    ({"function": "send", "amount": "1", "asset": "NOPE"}, "UNKNOWN_ASSET"),
    ({"function": "send", "amount": "1", "note": "abandon ability able about above absent absorb abstract absurd abuse access accident"}, "SECRET_REFUSED"),
])
def test_ghostsign_refusals_store_nothing(pool_srv, body, code):
    base, _, _, tmp = pool_srv
    a = Client(base).signup_login("alice@example.com")
    s, r = a.call("/api/ghostsign", body)
    assert s in (400, 422) and r["error"]["code"] in ((code, "BAD_REQUEST") if code == "UNKNOWN_ASSET" else (code,)), r
    txt = ledger_text(tmp)
    assert "GHOSTSIGN_APPROVAL" not in txt and "user-supplied-value-123" not in txt and "abandon ability" not in txt


def test_ghostsign_is_per_account(pool_srv):
    base = pool_srv[0]
    a = Client(base).signup_login("alice@example.com")
    b = Client(base).signup_login("bob@example.com")
    assert a.call("/api/ghostsign", {"function": "receive", "amount": "3"})[0] == 200
    assert b.call("/api/ghostsign")[1]["count"] == 0
    assert a.call("/api/ghostsign")[1]["count"] == 1


def test_ghostsign_has_no_key_material_or_signing_calls():
    import inspect
    src = inspect.getsource(UX)
    assert not Z.SIGNING.search(src)
    assert "private_key" not in src.lower().replace("private-key", "") and "nacl" not in src and "ed25519" not in src


# ------------------------------------------------------------ paper contracts ------------------------------------------------------------------
def test_contract_rules_25_and_100_percent():
    assert PC.CONTRACTS["cheesepizzacheesecake"]["share_pct"] == 25
    assert PC.CONTRACTS["ethereumLoss"]["share_pct"] == 100
    for c in PC.CONTRACTS.values():
        assert c["transfer_to"] == "principal protection reserves" and c["settle_as"] == "USDC"
    assert "5%" in PC.CONTRACTS["cheesepizzacheesecake"]["earlier_rule"]
    assert PC.ZEROPOINT_LUCK_MODE == "score" and PC.MODE == "PAPER"


def test_contract_preview_math_at_given_live_price():
    r = PC.preview("cheesepizzacheesecake", "2", {"status": "ok", "usd": "100000", "source": "fixture"})
    assert r["units_to_reserves"] == "0.5" and r["usdc_to_reserves"] == "50000" and r["recorded"] is False and r["sent"] is False
    r = PC.preview("ethereumLoss", "1.5", {"status": "ok", "usd": "3000", "source": "fixture"})
    assert r["units_to_reserves"] == "1.5" and r["usdc_to_reserves"] == "4500"


def test_contract_preview_price_unavailable_is_not_filled():
    r = PC.preview("ethereumLoss", "1", {"status": "SOURCE FAILED", "reason": "down"})
    assert r["usdc_to_reserves"] is None and r["price"]["status"] == "unavailable"


def test_contract_preview_http_and_refusals(pool_srv):
    base, pool, _, tmp = pool_srv
    a = Client(base).signup_login("alice@example.com")
    s, r = a.call("/api/contracts/preview", {"contract": "ethereumLoss", "units": "1"})
    assert s == 200 and r["share_pct"] == "100" and r["recorded"] is False
    before = ledger_text(tmp)                      # after the account's first request (its token ledger is defined on first use)
    assert a.call("/api/contracts/preview", {"contract": "cheesepizzacheesecake", "units": "3"})[0] == 200
    assert a.call("/api/contracts/preview", {"contract": "nope", "units": "1"})[1]["error"]["code"] == "UNKNOWN_CONTRACT"
    assert a.call("/api/contracts/preview", {"contract": "cheesepizzacheesecake", "units": "-1"})[0] == 400
    assert a.call("/api/contracts/preview", {"contract": "cheesepizzacheesecake"})[0] == 400
    assert ledger_text(tmp) == before


def test_contracts_hold_no_credentials():
    import inspect
    src = inspect.getsource(PC)
    assert not re.search(r"(user(name)?|pass(word)?|pin(_?code)?|override(_?code)?)\s*[:=]\s*[\"'][^\"']+", src, re.I)
    for c in PC.CONTRACTS.values():
        assert not any(Z.SECRET_NAME.search(k) for k in c)
    assert "BTC_PM_OVERRIDE_CODE" in src            # referenced by name only (env-only gate stays in pdvadsm)


# ------------------------------------------------------------ zeropointLuck (score only) ---------------------------------------------------------
def test_zeropoint_scores_new_areas_and_stays_score_only(pool_srv):
    base = pool_srv[0]
    a = Client(base).signup_login("alice@example.com")
    s, z = a.call("/api/zeropoint-luck")
    assert s == 200 and z["mode"] == "score" and z["blocks"] is False
    names = {c["contract"]: c for c in z["contracts"]}
    for n in ("cheesepizzacheesecake", "ethereumLoss"):
        c = names[f"{n} (paper contract model, t222u/t223u)"]
        assert c["factors"]["no_credentials_in_code"]["pass"] and c["factors"]["share_specified"]["pass"] and c["zeropointLuck"] == 100.0
    ids = {c["id"] for c in z["components"]}
    assert {"ghostsign-card", "contracts-card", "live-status", "prices-card"} <= ids and not any(i.startswith("explore") for i in ids)
    eps = {(x["method"], x["endpoint"]): x for x in z["interface"]}
    for p in ("/api/health", "/api/auth/me"):
        assert eps[("GET", p)]["factors"]["login_or_public_by_design"]["pass"], p
    assert not any(e.startswith("/api/public/") for _, e in eps)
    assert eps[("POST", "/api/ghostsign")]["factors"]["login_or_public_by_design"]["pass"]


def test_zeropoint_header_on_public_routes(pool_srv):
    with urllib.request.urlopen(pool_srv[0] + "/api/health", timeout=20) as r:
        assert r.headers.get("X-Zeropoint-Luck-Mode") == "score" and r.headers.get("X-Zeropoint-Luck")


# ------------------------------------------------------------ front end: privacy / states / mobile -----------------------------------------------
def _front():
    return {p.name: p.read_text() for p in list(C.WEB.glob("*.html")) + list((C.WEB / "static").glob("*.js")) + [C.WEB / "static" / "style.css"]}


def test_front_end_has_no_tracking_analytics_or_storage():
    for name, txt in _front().items():
        assert not Z.KEY_TRACK.search(txt), name
        assert not Z.ANALYTICS.search(txt), name
        if name.endswith(".js"):
            assert "console.log" not in txt, name


def test_no_inline_scripts_csp_safe():
    for p in C.WEB.glob("*.html"):
        for tag in re.findall(r"<script[^>]*>", p.read_text()):
            assert 'src="/static/' in tag, (p.name, tag)


def test_social_placeholders_and_onboarding_clutter_removed():
    """t229u: the sign-in pages carry only the form (no 'not available' placeholder buttons, no step lists, no browse links)."""
    for n in ("login.html", "signup.html"):
        h = (C.WEB / n).read_text()
        assert 'class="social"' not in h and "not available" not in h and '<ol class="steps' not in h and "/explore" not in h


def test_plain_language_states_and_numbers_in_front_end():
    common = (C.WEB / "static" / "common.js").read_text()
    for st in ("loading", "preview", "pending", "confirmed", "refused", "unavailable"):
        assert st + ":" in common
    for code in ("INSUFFICIENT_PAPER_BALANCE", "SOURCE_FAILURE", "INTERNAL", "NETWORK", "SIGNATURE_NOT_ACCEPTED"):
        assert code in common
    dash = (C.WEB / "static" / "dashboard.js").read_text()
    assert "JSON.stringify(o, null, 1)" not in dash and "Refused / failed: " not in dash
    assert "fmtBps" in common and "fmtPct" in common and "Network fee" in dash
    wl = (C.WEB / "static" / "interop.js").read_text()
    assert "Wrong network" in wl and "Connecting " in wl and "wst-connected" in wl and "wst-disconnected" in wl
    auth = (C.WEB / "static" / "auth.js").read_text()
    assert "Step 1 of 2" in auth and "btn.disabled" in auth


def test_mobile_breakpoint_present():
    css = (C.WEB / "static" / "style.css").read_text()
    assert "@media (max-width:640px)" in css and ".row2{grid-template-columns:1fr}" in css
    assert ".result.st{display:block" in css and ".grid2>*,.grid4>*{min-width:0}" in css     # status boxes visible; grid columns can shrink on phones


def test_html_script_tags_close_properly():
    for p in C.WEB.glob("*.html"):
        h = p.read_text()
        assert "<" + chr(92) + "/" not in h, p.name
        assert h.count("<script") == h.count("<" + "/script>"), p.name


def test_unexpected_error_is_generic(pool_srv, monkeypatch):
    base = pool_srv[0]
    a = Client(base).signup_login("alice@example.com")

    def boom(app, body):
        raise Exception("internal detail " + "/" + "work" + "space" + "/secret-path")
    monkeypatch.setattr(UX.GHOST, "approve", boom)
    s, r = a.call("/api/ghostsign", {"function": "send", "amount": "1"})
    assert s == 500 and "workspace" not in json.dumps(r) and r["error"]["code"] == "INTERNAL"


# ------------------------------------------------------------ fuzz-style random invalid inputs -------------------------------------------------
def _junk(rng):
    pick = rng.randrange(9)
    return [None, True, -1, 0, "", "x" * rng.randrange(1, 400), [1, 2], {"a": {"b": 1}}, "1e" + str(rng.randrange(10, 99999))][pick]


def test_fuzz_new_and_core_routes_never_500_or_leak(pool_srv):
    base, _, _, tmp = pool_srv
    a = Client(base).signup_login("alice@example.com")
    rng = random.Random(222)
    routes = ["/api/ghostsign", "/api/contracts/preview", "/api/send", "/api/swap", "/api/receive", "/api/farm/deposit", "/api/wallets/connect"]
    keys = ["function", "amount", "asset", "signature", "note", "contract", "units", "to", "source", "chain", "address", "dry_run"]
    seen = set()
    for _ in range(240):
        body = {k: _junk(rng) for k in rng.sample(keys, rng.randrange(0, 6))}
        p = rng.choice(routes)
        s, r = a.call(p, body)
        seen.add(s)
        txt = json.dumps(r)
        assert s != 500, (p, body, r)
        assert "Traceback" not in txt and (" /" + "work" + "space") not in " " + txt and "File \"" not in txt, (p, r)
    assert seen <= {200, 400, 401, 403, 404, 409, 413, 422, 429}, seen
