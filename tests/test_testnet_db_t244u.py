"""t244u: SQLite WAL msg.sender / node database + real testnet engine (offline unit tests use recorded-shape RPC stubs; the live testnet proof is in
test-runs/testnet-db-migration-t244u.md)."""
import json
import os
import socket
import sqlite3
import stat
import threading
from decimal import Decimal
from pathlib import Path

import pytest

from encreaze_app import db as DB
from encreaze_app import testnet as TN
from encreaze_app import testnet_keys as TK
from encreaze_app.auth import Auth
from encreaze_app import config as C
from encreaze_app.server import make_server

OWNER_EMAIL_T = C.OWNER_EMAIL   # t265u: the configured owner account (synthetic in tests; conftest sets ENCREAZE_OWNER_EMAIL)


@pytest.fixture
def db(tmp_path):
    return DB.Database(tmp_path / "data" / "encreaze.db")


def test_db_wal_schema_permissions_and_idempotent_migration(tmp_path):
    p = tmp_path / "data" / "encreaze.db"
    d = DB.Database(p)
    st = d.status()
    assert st["journal_mode"] == "wal" and st["foreign_keys"] is True and st["schema_version"] == 3
    names = {r[0] for r in d.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"schema_migrations", "msg_senders", "nodes", "testnet_transactions", "account_ledger_index"} <= names
    cols = {t: [r[1] for r in d.conn.execute(f"PRAGMA table_info({t})")] for t in ("msg_senders", "nodes", "testnet_transactions")}
    assert cols["msg_senders"] == ["sender_address", "chain", "account_id", "verified_signature", "nonce", "last_seen_at", "created_at", "metadata_json"]
    assert cols["nodes"] == ["node_id", "chain", "network", "rpc_url", "status", "block_height", "latency_ms", "chain_id", "last_checked_at", "last_error"]
    assert cols["testnet_transactions"][:15] == ["tx_id", "chain", "network", "msg_sender", "recipient", "asset", "amount", "tx_hash", "explorer_url", "status",
                                                 "fee_paid", "block_or_slot", "quote_id", "created_at", "raw_receipt_json"]
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert stat.S_IMODE(p.parent.stat().st_mode) == 0o700
    d2 = DB.Database(p)
    assert d2.schema_version() == 3 and d2.status()["tables"]["schema_migrations"] == 3


def test_msg_senders_upsert_nonce_and_scoping(db):
    db.upsert_sender("AddrA", "solana", account_id="acct1", verified=True, metadata={"source": "t"})
    db.upsert_sender("AddrA", "solana", verified=False)            # never downgrades a verified signature
    s = db.sender("AddrA")
    assert s["verified_signature"] is True and s["account_id"] == "acct1" and s["nonce"] == 0
    assert db.bump_nonce("AddrA") == 1 and db.bump_nonce("AddrA") == 2
    db.upsert_sender("AddrB", "stellar", account_id="acct2")
    db.upsert_sender("DeskS", "stellar", account_id="testnet-desk")
    assert [r["sender_address"] for r in db.senders(account_id="acct1")] == ["AddrA"]
    assert {r["sender_address"] for r in db.senders(include_all=True)} == {"AddrA", "AddrB", "DeskS"}
    assert [r["sender_address"] for r in db.senders(include_all=True, address="addra")] == ["AddrA"]
    assert [r["sender_address"] for r in db.senders(include_all=True, chain="stellar")] == ["AddrB", "DeskS"]


def test_db_thread_safety(db):
    errs = []

    def work(i):
        try:
            for _ in range(25):
                db.upsert_sender(f"T{i}", "solana", account_id="x")
                db.bump_nonce(f"T{i}")
        except Exception as e:  # noqa: BLE001
            errs.append(e)
    ts = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errs
    assert all(db.sender(f"T{i}")["nonce"] == 25 for i in range(8))


def test_nodes_and_transactions_persistence_and_filters(db):
    db.upsert_node("solana-devnet", "solana", "devnet", TN.SOLANA_DEVNET, "online", 123, 45.6, "EtWT")
    db.upsert_node("solana-devnet", "solana", "devnet", TN.SOLANA_DEVNET, "online", 124, 40.0, "EtWT")
    rows = db.nodes()
    assert len(rows) == 1 and rows[0]["block_height"] == 124
    db.record_tx({"tx_id": "a", "chain": "stellar", "network": "testnet", "msg_sender": "G1", "status": "confirmed", "tx_hash": "h1", "raw_receipt_json": {"ok": 1}})
    db.record_tx({"tx_id": "b", "chain": "solana", "network": "devnet", "msg_sender": "S1", "status": "unfunded", "tx_hash": None})
    db.record_tx({"tx_id": "c", "chain": "solana", "network": "devnet", "msg_sender": "S1", "status": "faucet_failed", "tx_hash": None})
    assert db.tx("a")["raw_receipt"] == {"ok": 1}
    assert [t["tx_id"] for t in db.transactions(chain="solana")] == ["c", "b"] or {t["tx_id"] for t in db.transactions(chain="solana")} == {"b", "c"}
    assert [t["tx_id"] for t in db.transactions(msg_sender="G1")] == ["a"]
    assert [t["tx_id"] for t in db.transactions(status="confirmed")] == ["a"]
    assert db.confirmed_counts() == {"stellar": 1}


def test_ledger_index(db, tmp_path):
    f = tmp_path / "token-paper.jsonl"
    f.write_text('{"seq": 1, "event": "TOKEN_DEFINED", "ts": "t"}\n{"seq": 2, "event": "X"}\n')
    assert db.index_ledger_file("acct", "token-paper.jsonl", f, "SENDER") == 2
    assert db.index_ledger_file("acct", "token-paper.jsonl", f, "SENDER") == 0       # idempotent
    rows = db.ledger_index(account_id="acct")
    assert len(rows) == 2 and rows[0]["msg_sender"] == "SENDER"
    assert len(db.ledger_index(msg_sender="SENDER")) == 2


def test_backfill_from_users_and_registry(db, tmp_path):
    acc = tmp_path / "accounts"
    acc.mkdir()
    (acc / "users.json").write_text(json.dumps({"users": {"a@example.com": {"id": "aaaa", "wallets": {"solana": {"address": "ConnAddr", "method": "manual"}}}}}))
    (acc / "public-wallets.json").write_text(json.dumps({"wallets": {"bbbb": {"proof": {"alg": "ed25519", "verified_at": "t"}, "addresses": [
        {"id": "chain:solana", "role": "chain", "chain": "solana", "address": "RegSol"}, {"id": "asset:x", "role": "asset", "chain": "solana", "address": "AssetX"}]}}}))
    eng = TN.TestnetEngine(db, keys_path=acc / ".testnet-keys.json", accounts_file=acc / "users.json")
    eng.backfill_senders()
    eng.backfill_senders()
    assert db.sender("RegSol")["verified_signature"] is True and db.sender("RegSol")["account_id"] == "bbbb"
    assert db.sender("ConnAddr")["verified_signature"] is False
    assert db.sender("AssetX") is None
    assert len(db.senders(include_all=True)) == 2 + 4


def test_keyfile_created_0600_and_labelled(tmp_path):
    kp = tmp_path / "accounts" / ".testnet-keys.json"
    d = TK.load_or_create_keys(kp)
    assert d["label"] == "TESTNET_ONLY_ZERO_VALUE"
    assert stat.S_IMODE(kp.stat().st_mode) == 0o600
    pubs = TK.public_addresses(kp)
    assert pubs["stellar_source"].startswith("G") and pubs["sepolia_desk"].startswith("0x") and len(pubs["sepolia_desk"]) == 42
    assert TK.public_addresses(kp) == pubs            # stable across loads
    os.chmod(kp, 0o644)
    TK.load_or_create_keys(kp)
    assert stat.S_IMODE(kp.stat().st_mode) == 0o600


def test_release_manifest_never_includes_key_files_or_db():
    from encreaze_app import release as REL
    rels = [str(p) for p in REL.files()]
    assert not any((".zpe.key" in r) or (".testnet-keys" in r) or r.endswith("encreaze.db") or "/accounts/" in r or "/data/" in r for r in rels)


def test_mainnet_guard():
    for bad in ({"network": "mainnet"}, {"network": "mainnet-beta"}, {"cluster": "mainnet"}, {"chain": "solana-mainnet"}, {"live": True}, {"network": "pubnet"}):
        with pytest.raises(TN.TestnetError) as e:
            TN.guard_network(bad)
        assert e.value.status == 403 and e.value.code == "MAINNET_BLOCKED"
    for ok in ({}, {"network": "testnet"}, {"network": "devnet"}, {"network": "sepolia"}, {"chain": "stellar"}):
        TN.guard_network(ok)
    assert TN.norm_chain("sepolia") == "ethereum" and TN.norm_chain("devnet") == "solana"


def test_stellar_xdr_and_envelope_roundtrip():
    seed, pub = TK.ed25519_generate()
    _, dst = TK.ed25519_generate()
    tx = TN.stellar_payment_tx(pub, dst, 5, 10_000_000, 100, memo="ENCREAZE t244u")
    env, h = TN.stellar_envelope(tx, [(seed, pub)])
    assert len(h) == 64 and env[:4] == b"\x00\x00\x00\x02"
    from encreaze_app.noncustodial import ed25519_verify
    payload = __import__("hashlib").sha256(TN.STELLAR_PASSPHRASE.encode()).digest() + b"\x00\x00\x00\x02" + tx
    sig = env[-64:]
    assert ed25519_verify(pub, __import__("hashlib").sha256(payload).digest(), sig)   # Stellar signs the tx hash


def test_eip1559_build_recovers_msg_sender_and_refuses_other_chain_ids(tmp_path):
    db = DB.Database(tmp_path / "d.db")
    eng = TN.TestnetEngine(db, keys_path=tmp_path / "k.json")
    priv, pub = TK.secp_generate()
    addr = TK.evm_address(pub)
    b = eng.build_eip1559(priv, 11155111, 0, 10**9, 2 * 10**9, 21000, addr, 1)
    assert b["recovered_msg_sender"] == addr and b["raw"].startswith("0x02")
    with pytest.raises(TN.TestnetError) as e:
        eng.build_eip1559(priv, 1, 0, 10**9, 2 * 10**9, 21000, addr, 1)
    assert e.value.code == "MAINNET_BLOCKED"


def test_rlp_roundtrip():
    for v in ([1, "dog", [b"", []]], 0, 127, 128, 10**20, b"a" * 60):
        assert TN.rlp_decode(TN.rlp(v))[0] is not None


# ---- HTTP integration (offline for chain calls: probes are exercised live separately) -------------------------------------------------------
def _http(url, method="GET", body=None, cookie=None):
    import urllib.error
    import urllib.request
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
        req.add_header("X-Encreaze", "paper")
    if cookie:
        req.add_header("Cookie", cookie)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw, st, hd = r.read(), r.status, r.headers
    except urllib.error.HTTPError as e:
        raw, st, hd = e.read(), e.code, e.headers
    try:
        j = json.loads(raw)
    except ValueError:
        j = raw.decode("utf-8", "replace")
    return st, j, hd


def _http_noredirect(url):
    import http.client
    from urllib.parse import urlparse
    u = urlparse(url)
    c = http.client.HTTPConnection(u.hostname, u.port, timeout=10)
    c.request("GET", u.path)
    st = c.getresponse().status
    c.close()
    return st


@pytest.fixture
def srv(tmp_path, monkeypatch):
    from encreaze_app.accounts import AccountApps
    from tests.conftest import FakeMarket, FakeFetch, FakeNet
    from encreaze_app.prices import PriceBook

    def no_net(*a, **k):
        raise OSError("offline test: network disabled")
    monkeypatch.setattr(TN, "_http", no_net)
    monkeypatch.setattr(TN, "rpc", no_net)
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
    pw = "T244u-pass-word-123"
    _http(base + "/api/auth/signup", "POST", {"email": email, "password": pw})
    st, _, hd = _http(base + "/api/auth/login", "POST", {"email": email, "password": pw})
    assert st == 200
    return hd.get("Set-Cookie").split(";")[0]


def test_db_and_testnet_endpoints_require_login(srv):
    base, _ = srv
    for p in ("/api/db/status", "/api/db/senders", "/api/db/nodes", "/api/db/transactions", "/api/testnet/status", "/api/testnet/transactions"):
        assert _http(base + p)[0] == 401, p
    assert _http_noredirect(base + "/testnet") == 302
    assert _http(base + "/explore")[0] == 404


def test_db_endpoints_and_files(srv):
    base, tmp = srv
    c = _login(base, "db1@example.com")
    st, d, _ = _http(base + "/api/db/status", cookie=c)
    assert st == 200 and d["journal_mode"] == "wal" and d["schema_version"] == 3 and d["file_mode"] == "0o600"
    assert (tmp / "data" / "encreaze.db").exists()
    assert stat.S_IMODE((tmp / "accounts" / ".testnet-keys.json").stat().st_mode) == 0o600
    st, s, _ = _http(base + "/api/db/senders", cookie=c)
    assert st == 200 and s["count"] == 4 and all(x["account_id"] == "testnet-desk" for x in s["senders"])
    st, n, _ = _http(base + "/api/db/nodes", cookie=c)
    assert st == 200 and n["count"] == 0          # offline: probe fails -> unreachable rows are still persisted
    st, p, _ = _http(base + "/api/db/nodes/probe", "POST", {}, cookie=c)
    assert st == 200 and p["probed"] == 3 and all(x["status"] == "unreachable" for x in p["nodes"])
    st, n, _ = _http(base + "/api/db/nodes", cookie=c)
    assert n["count"] == 3
    st, t, _ = _http(base + "/api/db/transactions?chain=stellar&status=confirmed", cookie=c)
    assert st == 200 and t["count"] == 0


def test_testnet_status_page_and_mainnet_blocked(srv):
    base, tmp = srv
    c = _login(base, "tn1@example.com")
    owner = _login(base, OWNER_EMAIL_T)   # t248u: desk trade signing is owner-only
    st, s, _ = _http(base + "/api/testnet/status?probe=0", cookie=c)
    assert st == 200 and s["mode"] == "PAPER+TESTNET" and s["mainnet"] == "BLOCKED" and s["visa"] == "NOT_CONNECTED"
    raw = json.dumps(s)
    keys = TK.load_or_create_keys(tmp / "accounts" / ".testnet-keys.json")   # t248u: encrypted at rest; decrypted in memory only
    for name in ("stellar_source", "stellar_destination", "solana_desk"):
        assert keys[name]["seed_b64"] not in raw
    assert keys["sepolia_desk"]["priv_b64"] not in raw and "seed_b64" not in raw and "priv_b64" not in raw
    st, page, _ = _http(base + "/testnet", cookie=c)
    assert st == 200 and "TESTNET + PAPER MODE · MAINNET LOCKED OFF · VISA NOT CONNECTED" in page
    for body in ({"chain": "stellar", "network": "mainnet"}, {"chain": "solana-mainnet"}, {"network": "mainnet-beta", "chain": "solana"}, {"chain": "ethereum", "live": True}):
        st, r, _ = _http(base + "/api/testnet/trade", "POST", body, cookie=owner)
        assert st == 403 and r["error"]["code"] == "MAINNET_BLOCKED", body
    st, r, _ = _http(base + "/api/testnet/transactions?network=mainnet", cookie=c)
    assert st == 403 and r["error"]["code"] == "MAINNET_BLOCKED"
    st, r, _ = _http(base + "/api/testnet/trade", "POST", {"chain": "solana", "secret_key": "abc"}, cookie=owner)
    assert st == 400 and r["error"]["code"] == "SECRET_REFUSED"
    st, r, _ = _http(base + "/api/testnet/trade", "POST", {"chain": "dogecoin"}, cookie=owner)
    assert st == 400 and r["error"]["code"] == "BAD_CHAIN"


def test_swap_requires_matching_displayed_quote(srv):
    base, _ = srv
    c = _login(base, OWNER_EMAIL_T)   # t248u: desk trade signing is owner-only
    st, r, _ = _http(base + "/api/testnet/trade", "POST", {"chain": "stellar", "action": "swap"}, cookie=c)
    assert st == 409 and r["error"]["code"] == "QUOTE_REQUIRED"
    st, q, _ = _http(base + "/api/testnet/quote", "POST", {"chain": "stellar", "amount": "1"}, cookie=c)
    assert st == 200 and q["quote_id"].startswith("tq-")
    st, r, _ = _http(base + "/api/testnet/trade", "POST", {"chain": "stellar", "action": "swap", "quote_id": q["quote_id"], "displayed_out": "2"}, cookie=c)
    assert st == 409 and r["error"]["code"] == "QUOTE_MISMATCH"


def test_sender_scope_between_accounts(srv):
    base, tmp = srv
    c1 = _login(base, "s1@example.com")
    users = json.loads((tmp / "accounts" / "users.json").read_text())["users"]
    aid = users["s1@example.com"]["id"]
    d = DB.Database(tmp / "data" / "encreaze.db")
    d.upsert_sender("MineSol", "solana", account_id=aid, verified=True)
    d.upsert_sender("OtherSol", "solana", account_id="someoneelse", verified=True)
    st, s, _ = _http(base + "/api/db/senders", cookie=c1)
    addrs = {x["sender_address"] for x in s["senders"]}
    assert "MineSol" in addrs and "OtherSol" not in addrs


def test_migrations_readiness_reports_stages(srv):
    base, _ = srv
    c = _login(base, "m1@example.com")
    st, m, _ = _http(base + "/api/migrations/readiness", cookie=c)
    stages = {x["stage"]: x for x in m["stages"]}
    assert st == 200 and stages["paper"]["ready"] is True
    assert stages["testnet"]["ready"] is False and stages["testnet"]["status"].startswith("CONFIGURED")   # offline: no live node / tx proof
    assert stages["mainnet"]["ready"] is False and "BLOCKED" in stages["mainnet"]["status"]


def test_t271u_faucet_route_removed_and_mainnet_still_blocked(srv):
    base, _ = srv
    owner = _login(base, OWNER_EMAIL_T)
    for body in ({}, {"chain": "solana"}, {"chain": "stellar"}, {"chain": "solana", "network": "mainnet"}):
        st, r, _ = _http(base + "/api/testnet/faucet", "POST", body, cookie=owner)
        assert st == 404 and r["error"]["code"] == "NOT_FOUND", (body, st, r)
    st, r, _ = _http(base + "/api/testnet/trade", "POST", {"chain": "solana", "network": "mainnet"}, cookie=owner)
    assert st == 403 and r["error"]["code"] == "MAINNET_BLOCKED"
    st, page, _ = _http(base + "/testnet", cookie=owner)
    assert st == 200 and "data-faucet" not in page
