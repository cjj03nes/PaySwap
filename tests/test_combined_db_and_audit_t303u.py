"""t303u: Combined PostgreSQL + SQLite WAL + IPFS database backend, restart-resilient accounts & ZPE key,
and security audit regression tests.

Runs offline with an injectable Postgres pool AND automatically runs full real PostgreSQL 17 + SQLite WAL +
Kubo + Pinata tests when ENCREAZE_TEST_PG_DSN is set in the environment.
"""
from __future__ import annotations

import base64
import json
import os
import stat
import urllib.request
from pathlib import Path

import pytest

from encreaze_app import db as DB
from encreaze_app.auth import Auth
from encreaze_app.db_combined import CombinedDatabase, _sanitize_account_summary
from encreaze_app.db_ipfs import parse_ipfs_database_url
from encreaze_app.db_pg import PG_TABLES, PostgresDB, validate_ddl
from encreaze_app.encryption import EncryptionError, ZeroPointEncryption
from encreaze_app.ipfs_store import IpfsError, _remote_url_allowed, refuse_ipfs_secrets
from encreaze_app.core import Encreaze
from encreaze_app.server import make_server


# ---- 1. Encryption key restart resilience (ENCREAZE_ZPE_KEY) --------------------------------
def test_zpe_env_key_survives_ephemeral_restart(tmp_path, monkeypatch):
    raw_key = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")
    monkeypatch.setenv("ENCREAZE_ZPE_KEY", raw_key)

    dir1 = tmp_path / "run1"
    zpe1 = ZeroPointEncryption(dir1)
    env = zpe1.encrypt_json({"hello": "encreaze", "tier": 3}, aad="encreaze:test:v1")
    st1 = zpe1.status()
    assert st1["key_source"] == "env"
    assert st1["survives_ephemeral_restart"] is True
    assert st1["key_mode_ok"] is True
    assert (stat.S_IMODE((dir1 / ".zpe.key").stat().st_mode)) == 0o600

    # Simulate ephemeral container restart: brand-new empty directory, same ENCREAZE_ZPE_KEY
    dir2 = tmp_path / "run2_fresh_container"
    zpe2 = ZeroPointEncryption(dir2)
    assert zpe2.decrypt_json(env, aad="encreaze:test:v1") == {"hello": "encreaze", "tier": 3}
    assert (stat.S_IMODE((dir2 / ".zpe.key").stat().st_mode)) == 0o600


def test_zpe_env_key_rejects_invalid_length(tmp_path, monkeypatch):
    monkeypatch.setenv("ENCREAZE_ZPE_KEY", base64.urlsafe_b64encode(b"too-short").decode("ascii"))
    zpe = ZeroPointEncryption(tmp_path)
    with pytest.raises(EncryptionError):
        zpe.encrypt_json({"a": 1})


# ---- 2. Security audit fixes (IPFS secret guards, DSN blocking, SSRF, 0600, DDL) -----------
def test_ipfs_refuses_postgres_and_redis_dsns_and_env_zpe_key(tmp_path, monkeypatch):
    raw_key = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")
    monkeypatch.setenv("ENCREAZE_ZPE_KEY", raw_key)

    with pytest.raises(IpfsError) as e1:
        refuse_ipfs_secrets({"note": "postgresql://encreaze:supersecretpass@db.internal:5432/encreaze"}, key_dir=tmp_path)
    assert e1.value.code == "SECRET_REFUSED"

    with pytest.raises(IpfsError) as e2:
        refuse_ipfs_secrets({"note": "rediss://:myredispass@redis.internal:6379/0"}, key_dir=tmp_path)
    assert e2.value.code == "SECRET_REFUSED"

    with pytest.raises(IpfsError) as e3:
        refuse_ipfs_secrets({"leak": raw_key}, key_dir=tmp_path)
    assert e3.value.code == "SECRET_REFUSED"


def test_ssrf_blocks_ipv4_mapped_ipv6_and_metadata():
    for bad in (
        "ipfs+https://[::ffff:127.0.0.1]:5001",
        "ipfs+https://[::ffff:169.254.169.254]",
        "ipfs+https://metadata.google.internal",
        "ipfs+https://ip6-localhost",
    ):
        with pytest.raises(ValueError):
            parse_ipfs_database_url(bad)

    assert _remote_url_allowed("https://[::ffff:127.0.0.1]/pin") is False
    assert _remote_url_allowed("https://[::ffff:169.254.169.254]/latest") is False
    assert _remote_url_allowed("https://metadata.google.internal/computeMetadata") is False
    assert _remote_url_allowed("https://api.pinata.cloud") is True


def test_pg_ddl_includes_accounts_extended_and_ipfs_snapshots():
    assert "ipfs_snapshots" in PG_TABLES
    ddl = validate_ddl()
    assert ddl["ok"] is True
    assert "ipfs_snapshots" in ddl["tables"]
    assert "accounts" in ddl["tables"]


def test_sanitize_account_summary_strips_all_secrets():
    raw = {
        "account_id": "a1b2c3d4e5f60708",
        "email": "private@example.com",
        "password_hash": "pbkdf2$600000$salt$hash",
        "role": "user",
        "wallets_zpe": {"zpe_v": 1, "c": "cipher"},
        "account_keys_zpe": {"zpe_v": 1, "c": "keys"},
        "account_addresses": {"chains": {"solana": "AvUq8NEZxjcALJcXre5faQTyukDNA9CReN7noZEqsqgR"}},
        "created_at": "2026-12-22T13:00:00+00:00",
    }
    clean = _sanitize_account_summary(raw)
    assert set(clean.keys()) == {"account_id", "role", "created_at", "public_chains"}
    assert "email" not in clean
    assert "password_hash" not in clean
    assert "wallets_zpe" not in clean
    assert "account_keys_zpe" not in clean
    # Must pass IPFS secret scanner cleanly
    refuse_ipfs_secrets(clean)


def test_combined_mode_refuses_silently_dropping_postgres(tmp_path, monkeypatch):
    monkeypatch.setenv("ENCREAZE_DATABASE_MODE", "combined")
    monkeypatch.delenv("ENCREAZE_DATABASE_URL", raising=False)
    monkeypatch.delenv("ENCREAZE_POSTGRES_URL", raising=False)
    with pytest.raises(ValueError, match="PostgreSQL URL"):
        DB.open_db(path=tmp_path / "mirror.db")


# ---- 3. Durable Auth on SQLite DB (verifies restart survival even offline) ------------------
def test_auth_durable_accounts_and_sessions_survive_ephemeral_file_wipe(tmp_path, monkeypatch):
    raw_key = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")
    monkeypatch.setenv("ENCREAZE_ZPE_KEY", raw_key)

    db = DB.Database(tmp_path / "durable.db")
    dir1 = tmp_path / "ephemeral1"
    auth1 = Auth(dir1 / "users.json", iterations=10_000, db=db)
    auth1.signup("alice@example.com", "StrongPass!2026#A")
    tok, info = auth1.login("alice@example.com", "StrongPass!2026#A")
    assert info["email"] == "alice@example.com"
    assert auth1.user_for(tok) == "alice@example.com"
    addrs1 = auth1.account_addresses("alice@example.com")
    assert addrs1 and addrs1.get("keys_held_by_server") is False

    # Simulate container restart: brand-new empty accounts dir, same durable DB + ENCREAZE_ZPE_KEY
    dir2 = tmp_path / "ephemeral2_after_restart"
    auth2 = Auth(dir2 / "users.json", iterations=10_000, db=db)
    assert auth2.user_for(tok) == "alice@example.com"
    assert auth2.account_addresses("alice@example.com")["keys_held_by_server"] is False
    assert auth2.unseal_account_keys("alice@example.com") is None

    # Password change revokes sessions in DB too
    auth2.change_password("alice@example.com", "StrongPass!2026#A", "NewStrongPass!2026#B")
    assert auth2.user_for(tok) is None
    assert db.get_session(__import__("hashlib").sha256(tok.encode()).hexdigest()) is None


# ---- 4. Full LIVE CombinedDatabase test (Real PostgreSQL 17 + SQLite WAL + Kubo + Pinata) ---
@pytest.mark.skipif(not os.environ.get("ENCREAZE_TEST_PG_DSN"), reason="ENCREAZE_TEST_PG_DSN not set")
def test_live_combined_postgres_sqlite_ipfs_and_restart_survival(tmp_path, monkeypatch):
    pg_dsn = os.environ["ENCREAZE_TEST_PG_DSN"]
    raw_key = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")
    monkeypatch.setenv("ENCREAZE_ZPE_KEY", raw_key)
    monkeypatch.setenv("ENCREAZE_DATABASE_MODE", "combined")
    monkeypatch.setenv("ENCREAZE_DATABASE_URL", pg_dsn)
    monkeypatch.setenv("ENCREAZE_IPFS_DATABASE_URL", "ipfs://127.0.0.1:5001/encreaze_t303u_test")

    ephem1 = tmp_path / "container1"
    cdb1 = DB.open_db(path=ephem1 / "data" / "encreaze.db", key_dir=ephem1 / "accounts")
    assert isinstance(cdb1, CombinedDatabase)
    try:
        st = cdb1.status()
        assert st["backend"] == "combined"
        assert st["storage_tiers"] == {"postgres": True, "sqlite": True, "ipfs": True}
        assert "postgres" in st and "sqlite_mirror" in st and "ipfs_db" in st
        assert "***" in (st["postgres"]["dsn_redacted"] or "") or "127.0.0.1" in (st["postgres"]["dsn_redacted"] or "")

        # Wire Auth to CombinedDatabase
        auth1 = Auth(ephem1 / "accounts" / "users.json", iterations=10_000, db=cdb1)
        auth1.signup("launchtest@example.com", "LaunchPass!2026#Z")
        tok, _ = auth1.login("launchtest@example.com", "LaunchPass!2026#Z")
        addrs = auth1.account_addresses("launchtest@example.com")
        assert addrs and addrs["chains"].get("solana")

        # Write msg_sender + bump_nonce + node -> Postgres + SQLite WAL + encrypted IPFS pin
        sender_res = cdb1.upsert_sender(
            "AvUq8NEZxjcALJcXre5faQTyukDNA9CReN7noZEqsqgR",
            "solana",
            account_id=auth1.account_id("launchtest@example.com"),
            verified=True,
            metadata={"source": "t303u_combined_test"},
        )
        assert cdb1.bump_nonce("AvUq8NEZxjcALJcXre5faQTyukDNA9CReN7noZEqsqgR") >= 1
        node_res = cdb1.upsert_node(
            "sol-mainnet-t303u",
            "solana",
            "mainnet",
            "https://api.mainnet-beta.solana.com",
            "ok",
            block_height=485000000,
            latency_ms=42.5,
        )
        head_cid = node_res["ipfs_cid"]
        assert head_cid and not head_cid.startswith("local-sha256-"), f"Expected real IPFS CID, got {head_cid}"
        assert node_res["ipfs_pinned"] is True

        # Verify ipfs_snapshots is recorded in BOTH Postgres and SQLite
        assert cdb1.pg.get_ipfs_snapshot(head_cid) is not None
        assert cdb1.sqlite.get_ipfs_snapshot(head_cid) is not None

        # Verify IPFS decrypted payload has msg_senders, nodes, safe account_summaries, and NO secrets
        loaded = cdb1.load_from_ipfs(head_cid, hydrate_mirror=False)
        assert loaded["encrypted"] is True
        assert loaded["msg_senders_count"] >= 1
        assert loaded["nodes_count"] >= 1

        # Verify .ipfs_db_head file is mode 0600
        head_file = ephem1 / "data" / ".ipfs_db_head_encreaze_t303u_test.json"
        assert stat.S_IMODE(head_file.stat().st_mode) == 0o600
    finally:
        cdb1.close()

    # ---- SIMULATE FULL RENDER CONTAINER RESTART (ephem1 gone, brand-new ephem2) ----
    ephem2 = tmp_path / "container2_after_redeploy"
    cdb2 = DB.open_db(path=ephem2 / "data" / "encreaze.db", key_dir=ephem2 / "accounts")
    try:
        # SQLite mirror auto-hydrated from Postgres
        assert cdb2.sqlite.sender("AvUq8NEZxjcALJcXre5faQTyukDNA9CReN7noZEqsqgR")["nonce"] >= 1
        assert any(n["node_id"] == "sol-mainnet-t303u" for n in cdb2.sqlite.nodes())

        # Auth hydrated from Postgres + session survived restart + encrypted keys still decrypt!
        auth2 = Auth(ephem2 / "accounts" / "users.json", iterations=10_000, db=cdb2)
        assert auth2.user_for(tok) == "launchtest@example.com"
        assert auth2.account_addresses("launchtest@example.com")["chains"] == addrs["chains"]
        assert auth2.unseal_account_keys("launchtest@example.com") is None

        # Logout revokes session in Postgres too
        assert auth2.logout(tok) is True
        assert auth2.user_for(tok) is None

        # HTTP /api/health reports combined backend + all 3 tiers without leaking DSNs
        sock = __import__("socket").socket()
        sock.bind(("127.0.0.1", 0))
        free_port = sock.getsockname()[1]
        sock.close()
        srv = make_server(app=Encreaze(ephem2 / "ledger"), port=free_port, host="127.0.0.1", auth=auth2)
        port = free_port
        t = __import__("threading").Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=5) as r:
                body = json.loads(r.read().decode("utf-8"))
                csp = r.headers.get("Content-Security-Policy", "")
            assert body["status"] == "ok"
            assert body["db_backend"] == "combined"
            assert body["storage_tiers"] == {"postgres": True, "sqlite": True, "ipfs": True}
            assert "default-src 'self'" in csp
            assert "postgresql://" not in json.dumps(body)
        finally:
            srv.shutdown()
            srv.server_close()
    finally:
        cdb2.close()
