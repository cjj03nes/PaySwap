"""t250u: PostgreSQL database scaling layer, partitioned DDL, adapter, migration CLI & API tests."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from encreaze_app import db as DB
from encreaze_app import db_pg as PG
from encreaze_app import migrate_db as MIGCLI
from encreaze_app import migrations as MIG
from encreaze_app import server as SRV


class _FakeCursor:
    def __init__(self, log: list):
        self.log = log
        self.description = None
        self._rows: list = []
        self.rowcount = 1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql: str, params=None):
        self.log.append((sql, params))
        low = sql.strip().lower()
        if low.startswith("select coalesce(max(version), 0)"):
            self.description = [("version",)]
            self._rows = [(1,)]
        elif low.startswith("select version()"):
            self.description = [("version",)]
            self._rows = [("PostgreSQL 17.0 (test)",)]
        elif low.startswith("select count(*) from "):
            self.description = [("count",)]
            self._rows = [(0,)]
        elif low.startswith("select version, name, applied_at, checksum"):
            self.description = [("version",), ("name",), ("applied_at",), ("checksum",)]
            self._rows = [(1, "001_init.sql", "2026-12-20T00:00:00+00:00", "abc")]
        elif low.startswith("select encreaze_ensure_monthly_partition"):
            t, y, m = params
            self.description = [("part",)]
            self._rows = [(f"{t}_y{y:04d}m{m:02d}",)]
        elif "returning *" in low and "into msg_senders" in low:
            self.description = [
                ("sender_address",), ("chain",), ("account_id",), ("verified_signature",),
                ("nonce",), ("last_seen_at",), ("created_at",), ("metadata_json",),
            ]
            self._rows = [(params[0], params[1], params[2], params[3], 0, params[4], params[5], params[6])]
        elif "returning *" in low and "into nodes" in low:
            self.description = [
                ("node_id",), ("chain",), ("network",), ("rpc_url",), ("status",),
                ("block_height",), ("latency_ms",), ("chain_id",), ("last_checked_at",), ("last_error",),
            ]
            self._rows = [tuple(params)]
        elif "returning *" in low and "into testnet_transactions" in low:
            self.description = [
                ("tx_id",), ("account_id",), ("chain",), ("network",), ("msg_sender",),
                ("recipient",), ("asset",), ("amount",), ("tx_hash",), ("explorer_url",),
                ("status",), ("fee_paid",), ("block_or_slot",), ("quote_id",), ("kind",),
                ("note",), ("created_at",), ("raw_receipt_json",),
            ]
            self._rows = [tuple(params)]
        elif "returning *" in low and "into sessions" in low:
            self.description = [
                ("session_id_hash",), ("account_id",), ("email",), ("expires_at",), ("created_at",), ("last_seen_at",),
            ]
            self._rows = [tuple(params)]
        elif low.startswith("select session_id_hash"):
            self.description = [
                ("session_id_hash",), ("account_id",), ("email",), ("expires_at",), ("created_at",), ("last_seen_at",),
            ]
            self._rows = [(params[0], "acct-1", "u@example.com", "2099-01-01T00:00:00+00:00", "2026-12-20T00:00:00+00:00", "2026-12-20T00:00:00+00:00")]
        elif low.startswith("select * from testnet_transactions"):
            self.description = [("tx_id",), ("account_id",), ("chain",), ("status",), ("raw_receipt_json",)]
            self._rows = [("tx1", "acct-1", "stellar", "confirmed", '{"ok":true}')]
        else:
            self.description = []
            self._rows = []

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakeConn:
    def __init__(self, log: list):
        self.log = log
        self.commits = 0

    def cursor(self):
        return _FakeCursor(self.log)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass


class _FakePool:
    def __init__(self):
        self.log: list = []
        self.conn = _FakeConn(self.log)

    @contextmanager
    def connection(self):
        yield self.conn

    def close(self):
        pass


def test_postgres_ddl_structure_and_partitions():
    assert PG.INIT_SQL_PATH.exists()
    sql = PG.INIT_SQL_PATH.read_text(encoding="utf-8")
    v = PG.validate_ddl(sql)
    assert v["ok"] is True
    assert set(v["tables"]) == {
        "schema_migrations", "accounts", "msg_senders", "nodes",
        "testnet_transactions", "ledger_events", "sessions", "ipfs_snapshots",
    }
    assert v["partitioned_tables"] == ["testnet_transactions", "ledger_events"]
    assert v["default_partitions"] == ["testnet_transactions", "ledger_events"]
    assert v["monthly_partition_helper"] is True
    # Composite PKs for range-partitioned tables and account_id scoping index
    assert re.search(r"PRIMARY KEY\s*\(\s*tx_id\s*,\s*created_at\s*\)", sql)
    assert re.search(r"PRIMARY KEY\s*\(\s*event_id\s*,\s*created_at\s*\)", sql)
    assert "ix_ttx_account" in sql
    assert "wallets_zpe" in sql


def test_postgres_adapter_parameterized_and_account_scoped():
    pool = _FakePool()
    pg = PG.PostgresDB("postgresql://enc:supersecret@127.0.0.1:5432/encreaze", pool=pool, auto_migrate=True)
    assert "supersecret" not in pg.dsn_redacted
    assert "***" in pg.dsn_redacted

    # Upsert sender + strict scoping
    hostile = "'; DROP TABLE accounts; --"
    row = pg.upsert_sender(hostile, "ethereum", account_id="acct-1", verified=True, metadata={"k": "v"})
    assert row["sender_address"] == hostile
    assert row["verified_signature"] is True

    # Ensure hostile input was passed as parameter, never interpolated into SQL
    sender_calls = [c for c in pool.log if "INSERT INTO msg_senders" in c[0]]
    assert len(sender_calls) == 1
    assert hostile not in sender_calls[0][0]
    assert hostile in sender_calls[0][1]

    # Non-owner transactions query MUST bind account_id as parameter
    txs = pg.transactions(chain="stellar", account_id="acct-1", limit=50)
    assert len(txs) == 1 and txs[0]["raw_receipt"] == {"ok": True}
    tx_q = [c for c in pool.log if c[0].startswith("SELECT * FROM testnet_transactions")][-1]
    assert "account_id = %s" in tx_q[0]
    assert "acct-1" in tx_q[1]

    # Owner transactions query (account_id=None) does not add account_id filter
    pg.transactions(chain="stellar", account_id=None, limit=50)
    tx_q_owner = [c for c in pool.log if c[0].startswith("SELECT * FROM testnet_transactions")][-1]
    assert "account_id = %s" not in tx_q_owner[0]

    # Partition helper validation
    part = pg.ensure_monthly_partition("testnet_transactions", 2026, 12)
    assert part["partition"] == "testnet_transactions_y2026m12"
    with pytest.raises(ValueError):
        pg.ensure_monthly_partition("accounts", 2026, 12)
    with pytest.raises(ValueError):
        pg.ensure_monthly_partition("ledger_events", 2026, 13)

    # Sessions
    s = pg.put_session("hash123", "acct-1", "u@example.com", "2099-01-01T00:00:00+00:00")
    assert s["session_id_hash"] == "hash123"
    got = pg.get_session("hash123")
    assert got is not None and got["account_id"] == "acct-1"
    assert pg.delete_session("hash123") is True

    # Status
    st = pg.status()
    assert st["backend"] == "postgresql"
    assert st["postgres_ready"] is True
    assert st["partitioning_supported"] is True
    assert st["external_sessions_supported"] is True
    assert st["migration_cli"] == "encreaze_app.migrate_db"


def test_postgres_missing_driver_error(monkeypatch):
    monkeypatch.setattr(PG, "_detect_driver", lambda: (None, None, None))
    with pytest.raises(PG.PostgresDriverMissingError) as ei:
        PG.PostgresDB("postgresql://user:pass@127.0.0.1:5432/encreaze")
    assert "psycopg" in str(ei.value)
    assert "ENCREAZE_DATABASE_URL" in str(ei.value)


def test_backend_selector_fallback_sqlite_and_pg_routing(tmp_path, monkeypatch):
    monkeypatch.delenv("ENCREAZE_DATABASE_URL", raising=False)
    p = tmp_path / "local.db"
    d = DB.open_db(p)
    assert isinstance(d, DB.Database)
    st = d.status()
    assert st["backend"] == "sqlite"
    assert st["journal_mode"] == "wal"
    assert st["schema_version"] == 3
    assert st["postgres_ready"] is True
    assert st["partitioning_supported"] is True
    assert st["external_sessions_supported"] is True
    assert st["migration_cli"] == "encreaze_app.migrate_db"
    assert st["file_mode"] == "0o600"

    # sqlite:/// URL
    p2 = tmp_path / "via_url.db"
    d2 = DB.open_db(database_url=f"sqlite:///{p2}")
    assert isinstance(d2, DB.Database) and d2.path == p2

    # SQLite unified session + partition helpers
    future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(timespec="seconds")
    d.put_session("sh1", "acct-1", "u@example.com", future)
    assert d.get_session("sh1")["email"] == "u@example.com"
    assert d.delete_session("sh1") is True
    assert d.get_session("sh1") is None
    part_info = d.ensure_monthly_partition("ledger_events", 2026, 12)
    assert part_info["native_partition"] is False

    # postgresql:// routes to PostgresDB
    monkeypatch.setattr(PG, "_detect_driver", lambda: (None, None, None))
    with pytest.raises(PG.PostgresDriverMissingError):
        DB.open_db(database_url="postgresql://u:p@127.0.0.1:5432/encreaze")


def test_migrate_cli_dry_run_target_and_benchmark(tmp_path):
    # Fixture workspace
    (tmp_path / "accounts").mkdir()
    (tmp_path / "data").mkdir()
    (tmp_path / "ledger").mkdir()
    (tmp_path / "accounts" / "users.json").write_text(json.dumps({
        "zpe": "v1",
        "users": {
            "alice@example.com": {"id": "acct-alice", "pw_hash": "pbkdf2_sha256$600000$00$11", "created_at": "2026-12-20T00:00:00+00:00"}
        }
    }))
    db = DB.Database(tmp_path / "data" / "encreaze.db")
    db.upsert_sender("0x1111111111111111111111111111111111111111", "ethereum", account_id="acct-alice", verified=True)
    db.upsert_node("eth-sepolia", "ethereum", "sepolia", "https://rpc.example", "online", block_height=100, latency_ms=25.0)
    db.record_tx({"tx_id": "t1", "account_id": "acct-alice", "chain": "ethereum", "network": "sepolia", "status": "confirmed", "tx_hash": "0xabc"})
    (tmp_path / "ledger" / "token-paper.jsonl").write_text('{"seq":1,"event":"mint","ts":"2026-12-20T00:00:00+00:00"}\n')

    # --dry-run makes zero writes and counts every entity accurately
    dr = MIGCLI.dry_run(root=tmp_path)
    assert dr["mode"] == "dry-run" and dr["writes"] == 0 and dr["ddl"]["ok"] is True
    assert dr["would_migrate"] == {
        "accounts": 1,
        "msg_senders": 1,
        "nodes": 1,
        "testnet_transactions": 1,
        "ledger_events": 1,
        "ipfs_snapshots": 0,
    }

    # Idempotent migration into fake Postgres pool
    pool = _FakePool()
    mig_res = MIGCLI.migrate_to_target("postgresql://u:secret@127.0.0.1:5432/encreaze", root=tmp_path, pg_pool=pool)
    assert mig_res["idempotent"] is True
    assert "secret" not in mig_res["target"]
    assert mig_res["migrated"] == dr["would_migrate"]

    # Real local benchmark (small N for fast test)
    bench = MIGCLI.run_benchmark(accounts=200, events_per_account=2, lookups=50)
    assert bench["accounts"] == 200 and bench["ledger_events"] == 400 and bench["total_rows"] == 600
    assert bench["rows_per_sec"] > 0 and bench["lookup_p50_ms"] >= 0 and bench["lookup_p95_ms"] >= bench["lookup_p50_ms"]
    assert bench["db_size_bytes"] > 0 and bench["peak_rss_mib"] > 0 and bench["temp_db_cleaned"] is True


def test_api_db_status_and_migrations_readiness_fields(tmp_path, monkeypatch):
    import socket
    import threading
    from encreaze_app.accounts import AccountApps
    from encreaze_app.auth import Auth
    from encreaze_app.prices import PriceBook
    from encreaze_app import testnet as TN
    from tests.conftest import FakeMarket, FakeFetch, FakeNet

    monkeypatch.delenv("ENCREAZE_DATABASE_URL", raising=False)
    monkeypatch.setattr(TN, "_http", lambda *a, **k: (_ for _ in ()).throw(OSError("offline")))
    monkeypatch.setattr(TN, "rpc", lambda *a, **k: (_ for _ in ()).throw(OSError("offline")))
    auth = Auth(tmp_path / "accounts" / "users.json", iterations=1000)
    mk = FakeMarket()
    pool = AccountApps(
        tmp_path / "ledger",
        market=mk,
        prices=PriceBook(mk, fetch=FakeFetch(), ttl=0),
        net=FakeNet(),
        venue_prices=mk.prices,
        chain_reader=False,
    )
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = SRV.make_server(pool, port=port, auth=auth, require_login=True, ops_dir=tmp_path / "ops")
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        for ep in ("/api/auth/signup", "/api/auth/login"):
            req = urllib.request.Request(
                base + ep,
                data=json.dumps({"email": "pgtest@example.com", "password": "TestPassword!123"}).encode(),
                headers={"Content-Type": "application/json", "Origin": base, "X-Encreaze": "paper"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                if ep.endswith("/login"):
                    cookie = r.headers.get("Set-Cookie", "").split(";")[0]

        def get_json(path: str):
            rq = urllib.request.Request(base + path, headers={"Cookie": cookie})
            with urllib.request.urlopen(rq, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode())

        with urllib.request.urlopen(base + "/api/health", timeout=10) as rh:
            health = json.loads(rh.read().decode())
        assert health["subsystems"] == {"luck": "score", "encryption": "AES-256-GCM", "shield": True, "intelligence": "real-data"}

        st, d = get_json("/api/db/status")
        assert st == 200
        assert set(d["zeropoint"].keys()) == {"zeropointLuck", "zeropointEncryption", "zeropointShield", "zeropointIntelligence"}
        assert d["zeropoint"]["zeropointLuck"]["score_only"] is True
        assert d["zeropoint"]["zeropointEncryption"]["cipher"] == "AES-256-GCM"
        assert d["zeropoint"]["zeropointShield"]["principal_protection"] is True
        assert d["zeropoint"]["zeropointIntelligence"]["real_data_only"] is True
        assert d["backend"] == "sqlite"
        assert d["postgres_ready"] is True
        assert d["partitioning_supported"] is True
        assert d["external_sessions_supported"] is True
        assert d["migration_cli"] == "encreaze_app.migrate_db"
        assert d["mainnet"] == "BLOCKED"

        st_m, m = get_json("/api/migrations/readiness")
        assert st_m == 200
        stages = {s["stage"]: s for s in m["stages"]}
        assert stages["mainnet"]["ready"] is False
        assert "BLOCKED" in stages["mainnet"]["status"]
        notes = " ".join(c.get("note", "") for c in stages["mainnet"]["checks"])
        assert "migrations/postgres/001_init.sql" in notes
        assert "encreaze_app.migrate_db" in notes
    finally:
        srv.shutdown()
        srv.server_close()


def test_zeropoint_suite_imports_and_wiring(tmp_path, monkeypatch):
    """t251u: verify zeropointLuck, zeropointEncryption, zeropointShield, and zeropointIntelligence across modules & APIs."""
    from encreaze_app import zeropoint as ZP_MOD

    for mod in (ZP_MOD, DB, PG, MIGCLI, SRV):
        for sym in ("zeropointLuck", "zeropointEncryption", "zeropointShield", "zeropointIntelligence"):
            assert hasattr(mod, sym), f"{mod.__name__} missing {sym}"

    # Verify core invariants
    st = ZP_MOD.zeropoint_suite_status()
    assert st["zeropointLuck"]["score_only"] is True and st["zeropointLuck"]["blocks"] is False and st["zeropointLuck"]["mode"] == "score"
    assert st["zeropointEncryption"]["cipher"] == "AES-256-GCM" and st["zeropointEncryption"]["at_rest"] is True and st["zeropointEncryption"]["noncustodial"] is True
    assert st["zeropointShield"]["principal_protection"] is True and st["zeropointShield"]["self_backing_forbidden"] is True
    assert st["zeropointIntelligence"]["real_data_only"] is True and st["zeropointIntelligence"]["fabricated_data_allowed"] is False

    # Verify wired into SQLite db.status(), PostgresDB.status(), and migrate_db.dry_run()
    d = DB.Database(tmp_path / "zp.db")
    ds = d.status()
    assert set(ds["zeropoint"].keys()) == {"zeropointLuck", "zeropointEncryption", "zeropointShield", "zeropointIntelligence"}
    assert ds["zeropoint"]["zeropointIntelligence"]["db_summary"]["backend"] == "sqlite"

    pool = _FakePool()
    pg = PG.PostgresDB("postgresql://u:p@127.0.0.1:5432/encreaze", pool=pool, auto_migrate=True)
    ps = pg.status()
    assert set(ps["zeropoint"].keys()) == {"zeropointLuck", "zeropointEncryption", "zeropointShield", "zeropointIntelligence"}
    assert ps["zeropoint"]["zeropointIntelligence"]["db_summary"]["backend"] == "postgresql"

    dr = MIGCLI.dry_run(root=tmp_path)
    assert set(dr["zeropoint"].keys()) == {"zeropointLuck", "zeropointEncryption", "zeropointShield", "zeropointIntelligence"}
