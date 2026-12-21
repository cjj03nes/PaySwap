"""t248u: regression tests for the ecosystem security audit fixes (H-1, M-1 .. M-4). Offline: every RPC call is stubbed."""
import json
import os
import re
import socket
import sqlite3
import stat
import threading
import time
from pathlib import Path

import pytest

from encreaze_app import db as DB
from encreaze_app import testnet as TN
from encreaze_app import testnet_keys as TK
from encreaze_app.auth import Auth
from encreaze_app.encryption import AtRestCipher
from encreaze_app import config as C
from encreaze_app.server import make_server

OWNER_EMAIL_T = C.OWNER_EMAIL   # t265u: the configured owner account (synthetic in tests; conftest sets ENCREAZE_OWNER_EMAIL)

OWNER = OWNER_EMAIL_T
ROOT = Path(__file__).resolve().parents[1]
SMOKE_RE = re.compile(r"^t\d+u-.*@example\.com$")


def _http(url, method="GET", body=None, cookie=None):
    import http.client
    from urllib.parse import urlsplit
    u = urlsplit(url)
    c = http.client.HTTPConnection(u.hostname, u.port, timeout=20)
    hd = {"X-Encreaze": "paper"}
    data = None
    if body is not None:
        data = json.dumps(body)
        hd["Content-Type"] = "application/json"
    if cookie:
        hd["Cookie"] = cookie
    c.request(method, u.path + (("?" + u.query) if u.query else ""), body=data, headers=hd)
    r = c.getresponse()
    raw = r.read().decode()
    hdrs = dict(r.getheaders())
    c.close()
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = raw
    return r.status, parsed, hdrs


@pytest.fixture
def srv(tmp_path, monkeypatch):
    from encreaze_app.accounts import AccountApps
    from tests.conftest import FakeMarket, FakeFetch, FakeNet
    from encreaze_app.prices import PriceBook

    def no_net(*a, **k):
        raise OSError("offline test: network disabled")
    monkeypatch.setattr(TN, "_http", no_net)
    monkeypatch.setattr(TN, "rpc", no_net)
    monkeypatch.setattr(TN, "sepolia_rpc", no_net)
    auth = Auth(tmp_path / "accounts" / "users.json", iterations=1000)
    mk = FakeMarket()
    pool = AccountApps(tmp_path / "ledger", market=mk, prices=PriceBook(mk, fetch=FakeFetch(), ttl=0), net=FakeNet(), venue_prices=mk.prices, chain_reader=False)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = make_server(pool, port=port, auth=auth, require_login=True, ops_dir=tmp_path / "ops")
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield base, tmp_path
    finally:
        server.shutdown()
        server.server_close()


def _login(base, email):
    pw = "T248u-pass-word-123"
    _http(base + "/api/auth/signup", "POST", {"email": email, "password": pw})
    st, _, hd = _http(base + "/api/auth/login", "POST", {"email": email, "password": pw})
    assert st == 200
    return hd.get("Set-Cookie").split(";")[0]


def _aid(tmp, email):
    return json.loads((tmp / "accounts" / "users.json").read_text())["users"][email]["id"]


# ---- M-1: owner-only desk signing ------------------------------------------------------------------------------------------------------
def test_m1_non_owner_cannot_trigger_desk_faucet_or_trade(srv):
    base, _ = srv
    user = _login(base, "t248u-nonowner@example.com")
    for path in ("/api/testnet/faucet", "/api/testnet/trade"):
        st, r, _ = _http(base + path, "POST", {"chain": "stellar"}, cookie=user)
        assert st == 403 and r["error"]["code"] == "OWNER_ONLY", (path, st, r)
        st, r, _ = _http(base + path, "POST", {"chain": "solana"})
        assert st == 401 and r["error"]["code"] == "LOGIN_REQUIRED", (path, st, r)


def test_m1_owner_passes_the_owner_gate(srv):
    base, _ = srv
    owner = _login(base, OWNER)
    # offline: the owner reaches the engine (which fails on the disabled network), never OWNER_ONLY
    st, r, _ = _http(base + "/api/testnet/trade", "POST", {"chain": "solana", "amount": "0.01"}, cookie=owner)
    assert not (st == 403 and isinstance(r, dict) and r.get("error", {}).get("code") == "OWNER_ONLY"), (st, r)
    st, r, _ = _http(base + "/api/testnet/trade", "POST", {"chain": "stellar", "network": "mainnet"}, cookie=owner)
    assert st == 403 and r["error"]["code"] == "MAINNET_BLOCKED"


def test_m1_shared_lock_not_held_across_rpc_waits(tmp_path, monkeypatch):
    db = DB.Database(tmp_path / "data" / "encreaze.db")
    eng = TN.TestnetEngine(db, keys_path=tmp_path / "accounts" / ".testnet-keys.json")
    started, release = threading.Event(), threading.Event()

    def slow_stellar(amount, quote_id):
        started.set()
        release.wait(10)          # stands in for a multi-second RPC confirmation loop
        return {"ok": True}
    monkeypatch.setattr(eng, "_stellar_payment", slow_stellar)
    t = threading.Thread(target=lambda: eng.trade({"chain": "stellar", "amount": "1"}, "owner-acct"), daemon=True)
    t.start()
    assert started.wait(5)
    t0 = time.time()
    q = eng.quote("solana", "1")           # takes self.lock only briefly
    assert q["quote_id"].startswith("tq-") and time.time() - t0 < 2
    assert eng.lock.acquire(timeout=1)
    eng.lock.release()
    # a different chain is not blocked by the Stellar wait either
    assert eng.chain_locks["solana"].acquire(timeout=1)
    eng.chain_locks["solana"].release()
    release.set()
    t.join(5)
    assert not t.is_alive()


# ---- M-2: per-account transaction scoping ----------------------------------------------------------------------------------------------
def test_m2_schema_migration_adds_account_id_and_keeps_rows(tmp_path):
    p = tmp_path / "data" / "encreaze.db"
    p.parent.mkdir(parents=True)
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)")
    for stmt in DB.SCHEMA_V1.split(";"):
        if stmt.strip():
            c.execute(stmt)
    c.execute("INSERT INTO schema_migrations VALUES (1, 'v1', 'x')")
    c.execute("INSERT INTO testnet_transactions(tx_id, chain, network, status, tx_hash, kind, created_at) VALUES ('legacy1', 'stellar', 'testnet', 'confirmed', 'h1', 'payment', 'x')")
    c.commit()
    c.close()
    d = DB.Database(p)
    assert d.schema_version() >= 2
    rows = d.transactions()
    assert [r["tx_id"] for r in rows] == ["legacy1"] and rows[0]["account_id"] == "testnet-desk" and rows[0]["status"] == "confirmed"
    d2 = DB.Database(p)                   # idempotent
    assert d2.schema_version() >= 2 and len(d2.transactions()) == 1


def test_m2_transactions_scoped_to_callers_account(srv):
    base, tmp = srv
    a = _login(base, "t248u-a@example.com")
    b = _login(base, "t248u-b@example.com")
    owner = _login(base, OWNER)
    aid_a, aid_b = _aid(tmp, "t248u-a@example.com"), _aid(tmp, "t248u-b@example.com")
    d = DB.Database(tmp / "data" / "encreaze.db")
    d.record_tx({"tx_id": "desk-legacy", "chain": "stellar", "network": "testnet", "status": "confirmed", "tx_hash": "hd", "msg_sender": "GDESK"})
    d.record_tx({"tx_id": "row-a", "chain": "solana", "network": "devnet", "status": "confirmed", "tx_hash": "ha", "msg_sender": "SA", "account_id": aid_a})
    d.record_tx({"tx_id": "row-b", "chain": "solana", "network": "devnet", "status": "unfunded", "msg_sender": "SB", "account_id": aid_b})
    for path in ("/api/db/transactions", "/api/testnet/transactions"):
        st, r, _ = _http(base + path, cookie=a)
        assert st == 200 and {x["tx_id"] for x in r["transactions"]} == {"row-a"}, (path, r)
        st, r, _ = _http(base + path + "?msg_sender=SB", cookie=a)
        assert st == 200 and r["count"] == 0, (path, r)
        st, r, _ = _http(base + path + "?msg_sender=GDESK", cookie=a)
        assert st == 200 and r["count"] == 0, (path, r)
        st, r, _ = _http(base + path, cookie=b)
        assert {x["tx_id"] for x in r["transactions"]} == {"row-b"}
        st, r, _ = _http(base + path, cookie=owner)
        assert {x["tx_id"] for x in r["transactions"]} == {"desk-legacy", "row-a", "row-b"}
        assert _http(base + path)[0] == 401


def test_m2_engine_records_caller_account(tmp_path):
    db = DB.Database(tmp_path / "data" / "encreaze.db")
    eng = TN.TestnetEngine(db, keys_path=tmp_path / "accounts" / ".testnet-keys.json")
    eng._caller.account_id = "acct-123"
    rec = eng._attempt("solana", "S", "R", "SOL", "unfunded", "n", "transfer")
    assert rec["account_id"] == "acct-123"
    eng._caller.account_id = None
    assert eng._attempt("solana", "S", "R", "SOL", "unfunded", "n", "transfer")["account_id"] == "testnet-desk"


# ---- M-3: testnet desk keys encrypted at rest ------------------------------------------------------------------------------------------
def _disk_has_plaintext_secret(kp: Path, secrets: list) -> bool:
    raw = kp.read_text()
    return "seed_b64" in raw or "priv_b64" in raw or any(s in raw for s in secrets)


def test_m3_new_keyfile_is_encrypted_envelope(tmp_path):
    kp = tmp_path / "accounts" / ".testnet-keys.json"
    d = TK.load_or_create_keys(kp)
    raw = json.loads(kp.read_text())
    assert TK.is_encrypted_envelope(raw) and raw["zpe"]["alg"] == "AES-256-GCM" and raw["zpe"]["zpe_v"] == 1
    secrets = [d[n]["seed_b64"] for n in ("stellar_source", "stellar_destination", "solana_desk")] + [d["sepolia_desk"]["priv_b64"]]
    assert not _disk_has_plaintext_secret(kp, secrets)
    assert stat.S_IMODE(kp.stat().st_mode) == 0o600
    assert TK.load_or_create_keys(kp) == d                    # round-trip decrypt
    assert (kp.parent / ".zpe.key").exists()


def test_m3_legacy_plaintext_migrates_in_place_preserving_keys(tmp_path):
    kp = tmp_path / "accounts" / ".testnet-keys.json"
    kp.parent.mkdir(parents=True)
    legacy = {"label": TK.LABEL, "purpose": "p"}
    for name in ("stellar_source", "stellar_destination"):
        seed, pub = TK.ed25519_generate()
        import base64
        legacy[name] = {"seed_b64": base64.b64encode(seed).decode(), "public": TK.stellar_address(pub)}
    import base64
    seed, pub = TK.ed25519_generate()
    legacy["solana_desk"] = {"seed_b64": base64.b64encode(seed).decode(), "public": TK.b58encode(pub)}
    prv, pub = TK.secp_generate()
    legacy["sepolia_desk"] = {"priv_b64": base64.b64encode(prv).decode(), "public": TK.evm_address(pub)}
    kp.write_text(json.dumps(legacy))
    res = TK.migrate_keys_at_rest(kp)
    assert res["migrated_from_plaintext"] and res["encrypted_at_rest"] and not res["plaintext_secret_on_disk"] and res["file_mode"] == "0o600"
    d = TK.load_or_create_keys(kp)
    for k, v in legacy.items():
        assert d[k] == v, k                                   # same keypairs, same public addresses
    secrets = [legacy[n]["seed_b64"] for n in ("stellar_source", "stellar_destination", "solana_desk")] + [legacy["sepolia_desk"]["priv_b64"]]
    assert not _disk_has_plaintext_secret(kp, secrets)
    env = json.loads(kp.read_text())
    assert AtRestCipher(kp.parent).decrypt_json(env["zpe"], aad=TK.KEYS_AAD)["solana_desk"] == legacy["solana_desk"]


def test_m3_undecryptable_keyfile_is_never_overwritten(tmp_path):
    kp = tmp_path / "accounts" / ".testnet-keys.json"
    TK.load_or_create_keys(kp)
    before = kp.read_bytes()
    (kp.parent / ".zpe.key").write_bytes(__import__("base64").urlsafe_b64encode(os.urandom(32)))
    with pytest.raises(RuntimeError):
        TK.load_or_create_keys(kp)
    assert kp.read_bytes() == before


def test_m3_live_keyfile_encrypted_and_addresses_preserved():
    kp = ROOT / "accounts" / ".testnet-keys.json"
    if not kp.exists():
        pytest.skip("no live key file")
    if not (ROOT / "accounts" / "users.json").exists():
        pytest.skip("fresh checkout without the live accounts store (live-box hygiene check)")
    raw = json.loads(kp.read_text())
    assert TK.is_encrypted_envelope(raw)
    d = TK.load_or_create_keys(kp)
    secrets = [v[f] for v in d.values() if isinstance(v, dict) for f in ("seed_b64", "priv_b64") if f in v]
    assert secrets and not _disk_has_plaintext_secret(kp, secrets)
    assert stat.S_IMODE(kp.stat().st_mode) == 0o600
    pubs = TK.public_addresses(kp)
    assert pubs["solana_desk"] == "F3umEjswLSYnkAp2TTCdFKG7wrKaC82V24n5keBV2uJ4"
    assert pubs["sepolia_desk"] == "0xc5a134Bb8F7fD50679b5F4ac18f896839c4C8a1E"


# ---- H-1 / M-4: hygiene on the live box ------------------------------------------------------------------------------------------------
def test_h1_no_cookie_jar_files_left():
    assert not (ROOT.parent / "encreaze-t244u").exists()
    hits = []
    for base in (ROOT.parent,):
        for p in base.glob("*/cj*.txt"):
            hits.append(str(p))
        for p in base.glob("*/*/cj*.txt"):
            hits.append(str(p))
    assert hits == []


def test_m4_no_smoke_accounts_in_live_users():
    if not (ROOT / "accounts" / "users.json").exists():
        pytest.skip("fresh checkout without the live accounts store (live-box hygiene check)")
    users = json.loads((ROOT / "accounts" / "users.json").read_text())
    assert not [e for e in users.get("users", {}) if SMOKE_RE.match(e)]
    assert stat.S_IMODE((ROOT / "accounts" / "users.json").stat().st_mode) == 0o600


def test_m4_no_sensitive_files_in_backups():
    names = {"users.json", "throttle.json", ".zpe.key", ".testnet-keys.json", "zerion.env", ".env", "public-wallets.json"}
    bad = []
    for proj in ("encreaze", "pbot-api", "pbot-token", "pbot-optimizer", "pdvadsm"):
        root = ROOT.parent / proj
        if not root.exists():
            continue
        for d in root.rglob("*"):
            if "node_modules" in d.parts or ".venv" in d.parts or "venv" in d.parts:
                continue
            if not any(part.startswith("backup") for part in d.parts):
                continue
            if d.is_file() and (d.name in names or d.suffix == ".key" or d.name.startswith("cj") and d.suffix == ".txt"):
                bad.append(str(d))
    assert bad == []
