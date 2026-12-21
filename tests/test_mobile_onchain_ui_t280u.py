"""t280u / t281u / t282u: Mobile responsiveness, strict CSP, onchain wallet compatibility,
and automatic cryptographic multi-chain wallet & asset address generation upon account creation."""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import stat
import subprocess
from pathlib import Path

from encreaze_app import config as C
from encreaze_app import noncustodial as NC
from encreaze_app.account_addresses import (
    RIPPLE_ALPHABET,
    base58check_verify,
    bech32_verify,
    eip55_checksum,
    stellar_strkey_verify,
)
from encreaze_app.auth import Auth
from test_http import anon, get, login, post  # noqa: F401

HTML_PAGES = (
    "index.html",
    "login.html",
    "signup.html",
    "api.html",
    "dashboard.html",
    "manage-company.html",
    "testnet.html",
)


def test_all_html_pages_have_viewport_cover_and_strict_csp():
    for name in HTML_PAGES:
        html = (C.WEB / name).read_text(encoding="utf-8")
        assert '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">' in html, name
        # Strict CSP: zero inline <script> (script without src=), zero inline <style>, zero style=, zero inline on*=
        for m in re.finditer(r"<script\b([^>]*)>", html, flags=re.I):
            assert re.search(r'\bsrc\s*=', m.group(1), flags=re.I), f"inline <script> in {name}"
        assert not re.search(r"<style\b", html, flags=re.I), f"inline <style> in {name}"
        assert not re.search(r'\bstyle\s*=', html, flags=re.I), f"inline style= attribute in {name}"
        assert not re.search(r'\bon[a-z]+\s*=', html, flags=re.I), f"inline event handler in {name}"


def test_mobile_responsive_css_rules_present_and_served(anon):
    css = (C.WEB / "static" / "style.css").read_text(encoding="utf-8")
    for token in (
        "@media (max-width:900px)",
        "@media (max-width:768px)",
        "@media (max-width:640px)",
        "min-height:44px",
        "font-size:16px",
        "overflow-x:auto",
        "safe-area-inset",
        "overflow-wrap:anywhere",
    ):
        assert token in css, f"missing mobile CSS rule: {token}"

    st, body = get(anon + "/static/style.css")
    assert st == 200 and "@media (max-width:640px)" in body


def test_onchain_js_served_valid_syntax_and_noncustodial(anon):
    js_path = C.WEB / "static" / "onchain.js"
    js = js_path.read_text(encoding="utf-8")
    for token in (
        "window.unisat",
        "XverseProviders",
        "LeatherProvider",
        "phantom",
        "solflare",
        "window.solana",
        "window.ethereum",
        "eip6963:announceProvider",
        "eth_requestAccounts",
        "eth_chainId",
        "window.freighterApi",
        "/api/mainnet/readiness?probe=1",
        "/api/account/addresses",
    ):
        assert token in js, f"missing onchain support: {token}"

    # Noncustodial & real-data-only invariants
    assert "Math.random" not in js
    assert "privateKey" not in js and "mnemonic" not in js

    if shutil.which("node"):
        proc = subprocess.run(["node", "--check", str(js_path)], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr

    st, body = get(anon + "/static/onchain.js")
    assert st == 200 and "EncreazeOnchain" in body

    for page in ("dashboard.html", "manage-company.html", "testnet.html"):
        html = (C.WEB / page).read_text(encoding="utf-8")
        assert "/static/onchain.js" in html and 'id="onchain-mainnet-card"' in html, page


def test_account_creation_generates_valid_multichain_addresses_and_encrypts_keys(tmp_path):
    users_file = tmp_path / "users.json"
    auth = Auth(users_file, iterations=10_000)

    pw = secrets.token_urlsafe(14)
    auth.signup("alice-t282u@example.com", pw)
    auth.signup("bob-t282u@example.com", pw)

    a = auth.account_addresses("alice-t282u@example.com")
    b = auth.account_addresses("bob-t282u@example.com")
    assert a is not None and b is not None
    assert a["keys_encrypted_at_rest"] is True and a["cipher"] == "AES-256-GCM"

    ch_a, ch_b = a["chains"], b["chains"]
    expected_chains = (
        "bitcoin", "solana", "ethereum", "base", "arbitrum", "polygon", "bnb",
        "avalanche", "optimism", "cronos", "ethereum-classic", "hyperliquid",
        "robinhood", "stellar", "pi", "xrpl", "litecoin", "dogecoin", "tron",
        "bitcoin-cash", "zcash",
    )
    for c in expected_chains:
        assert c in ch_a and c in ch_b, f"missing chain {c}"
        assert ch_a[c] != ch_b[c], f"distinct accounts must get distinct {c} addresses"

    # Cryptographic format & checksum verification
    assert ch_a["bitcoin"].startswith("bc1q") and bech32_verify(ch_a["bitcoin"])
    assert len(NC.solana_pub(ch_a["solana"]) or b"") == 32
    assert ch_a["ethereum"].startswith("0x") and len(ch_a["ethereum"]) == 42
    assert ch_a["ethereum"] == eip55_checksum(ch_a["ethereum"])
    assert stellar_strkey_verify(ch_a["stellar"])
    assert stellar_strkey_verify(ch_a["pi"])
    assert ch_a["xrpl"].startswith("r") and base58check_verify(ch_a["xrpl"], RIPPLE_ALPHABET) is not None
    assert ch_a["litecoin"].startswith("ltc1q") and bech32_verify(ch_a["litecoin"])
    doge_payload = base58check_verify(ch_a["dogecoin"])
    assert ch_a["dogecoin"].startswith("D") and doge_payload is not None and doge_payload[:1] == b"\x1e"
    trx_payload = base58check_verify(ch_a["tron"])
    assert ch_a["tron"].startswith("T") and trx_payload is not None and trx_payload[:1] == b"\x41"
    bch_payload = base58check_verify(ch_a["bitcoin-cash"])
    assert ch_a["bitcoin-cash"].startswith("1") and bch_payload is not None and bch_payload[:1] == b"\x00"
    zec_payload = base58check_verify(ch_a["zcash"])
    assert ch_a["zcash"].startswith("t1") and zec_payload is not None and zec_payload[:2] == b"\x1c\xb8"

    # Major assets + catalog coverage
    for sym in ("BTC", "SOL", "USDC-SPL", "USDT-SPL", "ETH", "USDC-ERC20", "USDT-ERC20", "WBTC",
                "BASE", "ARB", "POL", "BNB", "AVAX", "OP", "XLM", "USDC-Stellar", "XRP", "LTC",
                "DOGE", "TRX", "USDT-TRC20", "BCH", "ZEC", "PI", "GBZS", "pBOT", "BONK", "TSLAx"):
        assert sym in a["assets"], f"missing asset {sym}"

    # Encryption-at-rest & zero plaintext leak verification
    mode = stat.S_IMODE(os.stat(users_file).st_mode)
    assert mode == 0o600
    raw = users_file.read_text(encoding="utf-8")
    assert "account_keys_zpe" in raw
    for forbidden in (
        "bitcoin_priv_hex", "solana_seed_hex", "ethereum_priv_hex", "stellar_seed_hex",
        "pi_seed_hex", "xrpl_priv_hex", "litecoin_priv_hex", "dogecoin_priv_hex",
        "tron_priv_hex", "bch_priv_hex", "zcash_priv_hex",
    ):
        assert forbidden not in raw
        assert forbidden not in json.dumps(a)


def test_http_account_addresses_endpoint_and_auth_me(anon):
    # Unauthenticated must be 401
    st0, _ = get(anon + "/api/account/addresses")
    assert st0 == 401

    pw = secrets.token_urlsafe(14)
    st_s, d_s = post(anon + "/api/auth/signup", {"email": "http-t282u@example.com", "password": pw})
    assert st_s == 200 and "account_keys_zpe" not in json.dumps(d_s)

    st_l, _ = login(anon, "http-t282u@example.com", pw)
    assert st_l == 200

    st_me, body_me = get(anon + "/api/auth/me")
    assert st_me == 200
    me = json.loads(body_me)
    assert me["logged_in"] is True
    assert me["account_addresses"]["chains"]["bitcoin"].startswith("bc1q")
    assert "account_keys_zpe" not in body_me and "priv_hex" not in body_me and "seed_hex" not in body_me

    st_a, body_a = get(anon + "/api/account/addresses")
    assert st_a == 200
    data = json.loads(body_a)
    assert bech32_verify(data["chains"]["bitcoin"])
    assert data["chains"]["ethereum"] == eip55_checksum(data["chains"]["ethereum"])
    assert stellar_strkey_verify(data["chains"]["stellar"])
    assert "account_keys_zpe" not in body_a and "priv_hex" not in body_a and "seed_hex" not in body_a
