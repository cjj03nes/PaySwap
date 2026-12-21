"""t217u: no tracking (keyboards, searches, private keys, seed phrases, passwords, PIN codes, confidential data) + zeropointLuck polish scores
(score only, never blocks, never key material). Passwords used here are random and never printed."""
import json
import re
import secrets
from pathlib import Path

from encreaze_app import config as C
from encreaze_app import zeropoint as Z
from test_wallet_t208u import Client, site  # noqa: F401  (fixture)

FRONT = {p.name: p.read_text() for p in list(C.WEB.glob("*.html")) + list((C.WEB / "static").glob("*.js"))}


def test_frontend_has_no_keyboard_clipboard_or_storage_tracking():
    for name, src in FRONT.items():
        assert not Z.KEY_TRACK.search(src), name                   # no keydown/keyup/keypress, paste listeners, clipboard reads, beacons, storage, cookie reads
        assert "console.log" not in src, name
        assert not re.search(r"<input[^>]+type=[\"']search", src), name
    js = "".join(v for k, v in FRONT.items() if k.endswith(".js"))
    assert js.count("clipboard.writeText") >= 2 and "clipboard.read" not in js     # copy-address buttons write a PUBLIC address only


def test_frontend_has_no_analytics_or_third_party_requests():
    for name, src in FRONT.items():
        assert not Z.ANALYTICS.search(src), name
        assert not re.search(r"<script[^>]+src=[\"'](https?:)?//", src), name
        assert not re.search(r"fetch\(\s*[\"'\x60]https?:", src), name
        assert "XMLHttpRequest" not in src and "WebSocket" not in src, name
    calls = re.findall(r"\bapi\(\s*([\"'])(.*?)\1", "".join(FRONT.values()))
    assert calls and all(u.startswith(("/api/", "/static/")) for _, u in calls)   # the only network calls are same-origin (this site's /api and /static)


def test_server_logs_and_files_hold_no_passwords_or_secrets(site, capfd):  # noqa: F811
    base, auth, tmp = site
    pw = secrets.token_urlsafe(18)
    pin = "".join(secrets.choice("0123456789") for _ in range(6))
    phrase = " ".join(["abandon"] * 11 + ["about"])                               # public BIP39 test words, posted to prove refusal
    c = Client(base)
    assert c.call("/api/auth/signup", {"email": "priv-t217u@example.com", "password": pw})[0] == 200
    assert c.call("/api/auth/login", {"email": "priv-t217u@example.com", "password": pw + "x"})[0] in (400, 401, 403)
    assert c.call("/api/auth/login", {"email": "priv-t217u@example.com", "password": pw})[0] == 200
    s, r = c.call("/api/wallets/connect", {"chain": "solana", "address": phrase})
    assert s == 400 and phrase not in json.dumps(r)
    c.call("/api/wallets/connect", {"chain": "solana", "address": pin})
    c.call("/api/receive", {"asset": "SOL", "units": "1", "note": "ok"})
    out, err = capfd.readouterr()
    logs = out + err
    for secret in (pw, pw + "x", phrase, pin):
        assert secret not in logs                                                  # nothing sensitive printed by the server process
        assert not any(secret in t for t in c.seen)                                # nor echoed in any API response
    files = [p for p in Path(tmp).rglob("*") if p.is_file() and p.suffix in (".json", ".jsonl", ".log", ".txt", "")]
    blob = "\n".join(p.read_text(errors="ignore") for p in files if p.name != "wallet-master.key")
    assert pw not in blob and phrase not in blob and pin not in blob
    users = json.loads(auth.path.read_text())["users"]
    assert users["priv-t217u@example.com"]["pw"].startswith("pbkdf2_sha256$")     # salted hash only (login verification, not tracking)


def test_zeropointluck_scores_everything_and_never_blocks(site):  # noqa: F811
    base, auth, tmp = site
    c = Client(base).signup_login("zpl-t217u@example.com")
    s, z = c.call("/api/zeropoint-luck")
    assert s == 200 and z["mode"] == "score" and z["blocks"] is False
    assert {x["id"] for x in z["components"]} == {cid for cid, *_ in Z.COMPONENTS}
    assert {x["module"] for x in z["modules"]} == set(Z.MODULES)
    names = {x["function"] for x in z["functions"]}
    assert {"noncustodial.PublicWalletRegistry.register", "auth.Auth.signup", "core.Encreaze.receive_info", "hdwallet.specs"} <= names and len(names) >= 100
    assert any("InstilledInteroperability" in x["contract"] for x in z["contracts"]) and len(z["contracts"]) >= 40
    assert "/api/zeropoint-luck" in {x["endpoint"] for x in z["interface"]}
    for g in ("components", "modules", "functions", "contracts", "interface"):
        for x in z[g]:
            assert 0 <= x["zeropointLuck"] <= 100 and x["blocks"] is False and x["mode"] == "score"
    assert z["frontend_privacy"] == {"keyboard_or_clipboard_tracking": False, "analytics_or_third_party_scripts": False}
    # a low score changes nothing: wallet issued, paper deposit still recorded, balances untouched by scoring
    from ncclient import create_wallet
    assert create_wallet(c)["chain_addresses"]
    assert c.call("/api/receive", {"asset": "SOL", "units": "1"})[1]["recorded"] is True


def test_zeropointluck_is_not_key_material_and_optimizer_mode_unchanged():
    src = (C.WEB / "static" / "ncwallet.js").read_text()          # t228u: the only key code is the browser wallet module
    code = "\n".join(l for l in src.splitlines() if not l.strip().startswith("//"))
    assert "zeropoint" not in code.lower() and "never key material" in src
    nc = (C.ROOT / "encreaze_app" / "noncustodial.py").read_text()
    assert "zeropointLuck is never key material" in nc
    cfg = C.OPTIMIZER_DIR / "src" / "pbot" / "config.py"
    if cfg.exists():
        assert 'zeropoint_luck_mode: str = "score"' in cfg.read_text()
    assert C.MODE == "PAPER"
