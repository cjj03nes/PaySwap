"""t250u: Idempotent ENCREAZE database migration CLI and local scale benchmark.

Usage:
  ./encreaze ...  or  python -m encreaze_app.migrate_db --dry-run
  python -m encreaze_app.migrate_db --target postgresql://user:pass@host:5432/encreaze
  python -m encreaze_app.migrate_db --benchmark --accounts 10000

Strictly PAPER / TESTNET safe:
  * --dry-run makes zero writes and reports exact source row counts + PostgreSQL DDL checksum.
  * --target applies migrations/postgres/001_init.sql idempotently and migrates accounts,
    msg_senders, nodes, testnet_transactions, ledger_events, and v3 ipfs_snapshots with ON CONFLICT DO NOTHING / upsert.
  * --benchmark runs in an isolated temporary directory and deletes all temporary files when done.
  * Never prints or logs plaintext passwords, keys, or secrets.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import resource
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from . import config as C
from .zeropoint import (
    zeropointEncryption,
    zeropointIntelligence,
    zeropointLuck,
    zeropointShield,
    zeropoint_suite_status,
)
from .db import DEFAULT_DB, Database
from .db_pg import INIT_SQL_PATH, PostgresDB, is_postgres_url, redact_dsn, validate_ddl


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read_source_accounts(root: Path) -> list[dict]:
    """Read accounts from accounts/users.json without printing or exposing secrets."""
    users_path = root / "accounts" / "users.json"
    if not users_path.exists():
        return []
    try:
        raw = json.loads(users_path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return []
    users_obj = raw.get("users", raw) if isinstance(raw, dict) else {}
    if not isinstance(users_obj, dict):
        return []
    out = []
    for email, rec in users_obj.items():
        if not isinstance(rec, dict):
            continue
        aid = str(rec.get("id") or rec.get("account_id") or hashlib.sha256(email.lower().encode()).hexdigest()[:16])
        pw_hash = str(rec.get("pw_hash") or rec.get("password_hash") or "")
        role = "owner" if email.lower() == C.OWNER_EMAIL.lower() else str(rec.get("role") or "user")
        wallets_zpe = {
            "wallets_enc": rec.get("wallets_enc"),
            "personal_wallet_enc": rec.get("personal_wallet_enc"),
            "zpe_version": raw.get("zpe") if isinstance(raw, dict) else None,
        }
        out.append({
            "account_id": aid,
            "email": email.lower(),
            "password_hash": pw_hash,
            "role": role,
            "wallets_zpe": wallets_zpe,
            "created_at": rec.get("created_at") or _now_iso(),
            "updated_at": rec.get("updated_at") or rec.get("created_at") or _now_iso(),
        })
    return out


def _read_source_sqlite(root: Path) -> dict[str, list[dict]]:
    db_path = root / "data" / "encreaze.db"
    empty = {"msg_senders": [], "nodes": [], "testnet_transactions": [], "account_ledger_index": [], "ipfs_snapshots": []}
    if not db_path.exists():
        return empty
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        out = {}
        for tbl in empty:
            if tbl in tables:
                out[tbl] = [dict(r) for r in conn.execute(f"SELECT * FROM {tbl}")]
            else:
                out[tbl] = []
        return out
    finally:
        conn.close()


def _read_source_ledger_events(root: Path) -> list[dict]:
    ledger_dir = root / "ledger"
    if not ledger_dir.exists():
        return []
    events: list[dict] = []
    for p in sorted(ledger_dir.rglob("*.jsonl")):
        if not p.is_file():
            continue
        rel = p.relative_to(ledger_dir)
        parts = rel.parts
        if len(parts) >= 3 and parts[0] == "accounts":
            account_id = parts[1]
            ledger_name = p.stem
        elif len(parts) >= 2 and parts[0] == "company":
            account_id = "company"
            ledger_name = p.stem
        else:
            account_id = "site"
            ledger_name = p.stem
        for idx, raw_line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines()):
            line = raw_line.strip()
            if not line:
                continue
            entry_hash = hashlib.sha256(line.encode("utf-8")).hexdigest()
            try:
                obj = json.loads(line)
                if not isinstance(obj, dict):
                    obj = {"raw": line[:4000]}
            except ValueError:
                obj = {"raw": line[:4000]}
            events.append({
                "event_id": f"{account_id}:{ledger_name}:{entry_hash[:24]}",
                "account_id": account_id,
                "msg_sender": obj.get("msg_sender") or obj.get("sender"),
                "ledger": ledger_name,
                "seq": obj.get("seq") if isinstance(obj.get("seq"), int) else idx + 1,
                "prev_hash": obj.get("prev_hash"),
                "entry_hash": entry_hash,
                "event_type": str(obj.get("event") or obj.get("type") or "")[:60] or None,
                "payload": obj,
                "created_at": obj.get("ts") or obj.get("created_at") or _now_iso(),
            })
    return events


def collect_source_snapshot(root: Path | None = None) -> dict:
    base = Path(root or C.ROOT)
    accounts = _read_source_accounts(base)
    sq = _read_source_sqlite(base)
    ledger_events = _read_source_ledger_events(base)
    return {
        "root": str(base),
        "accounts": accounts,
        "msg_senders": sq["msg_senders"],
        "nodes": sq["nodes"],
        "testnet_transactions": sq["testnet_transactions"],
        "ledger_events": ledger_events,
        "ipfs_snapshots": sq["ipfs_snapshots"],
    }


def source_table_counts(root: Path | None = None) -> dict:
    """t263u: exact row count of every table in the source SQLite DB (read-only), plus its schema version."""
    db_path = Path(root or C.ROOT) / "data" / "encreaze.db"
    if not db_path.exists():
        return {"present": False, "schema_version": 0, "tables": {}}
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        names = sorted(r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"))
        counts = {n: int(conn.execute(f'SELECT COUNT(*) FROM "{n}"').fetchone()[0]) for n in names}
        ver = 0
        if "schema_migrations" in names:
            ver = int(conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()[0])
        return {"present": True, "schema_version": ver, "tables": counts}
    finally:
        conn.close()


def dry_run(root: Path | None = None) -> dict:
    snap = collect_source_snapshot(root)
    ddl = validate_ddl()
    src = source_table_counts(root)
    return {
        "mode": "dry-run",
        "writes": 0,
        "root": snap["root"],
        "ddl": {
            "path": str(INIT_SQL_PATH),
            "ok": ddl["ok"],
            "checksum": ddl["checksum"],
            "tables": ddl["tables"],
            "partitioned_tables": ddl["partitioned_tables"],
            "ipfs_snapshots_table": "ipfs_snapshots" in ddl["tables"],
        },
        "source_sqlite": src,
        "would_migrate": {
            "accounts": len(snap["accounts"]),
            "msg_senders": len(snap["msg_senders"]),
            "nodes": len(snap["nodes"]),
            "testnet_transactions": len(snap["testnet_transactions"]),
            "ledger_events": len(snap["ledger_events"]),
            "ipfs_snapshots": len(snap["ipfs_snapshots"]),
        },
        "zeropoint": zeropoint_suite_status(),
        "total_rows": (
            len(snap["accounts"])
            + len(snap["msg_senders"])
            + len(snap["nodes"])
            + len(snap["testnet_transactions"])
            + len(snap["ledger_events"])
            + len(snap["ipfs_snapshots"])
        ),
    }


def migrate_to_target(target_url: str, root: Path | None = None, *, pg_pool=None) -> dict:
    """Idempotently migrate all source records into a PostgreSQL target DSN."""
    if not is_postgres_url(target_url):
        raise ValueError("migrate_to_target requires a postgresql:// or postgres:// URL")
    snap = collect_source_snapshot(root)
    pg = PostgresDB(target_url, pool=pg_pool, auto_migrate=True)
    migrated = {"accounts": 0, "msg_senders": 0, "nodes": 0, "testnet_transactions": 0, "ledger_events": 0, "ipfs_snapshots": 0}
    try:
        with pg._connection() as conn:
            with conn.cursor() as cur:
                for a in snap["accounts"]:
                    cur.execute(
                        "INSERT INTO accounts (account_id, email, password_hash, role, wallets_zpe, created_at, updated_at) "
                        "VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s) "
                        "ON CONFLICT (account_id) DO NOTHING",
                        (
                            a["account_id"],
                            a["email"],
                            a["password_hash"],
                            a["role"],
                            json.dumps(a["wallets_zpe"], sort_keys=True),
                            a["created_at"],
                            a["updated_at"],
                        ),
                    )
                    migrated["accounts"] += 1
            if hasattr(conn, "commit"):
                conn.commit()

        for s in snap["msg_senders"]:
            meta = s.get("metadata_json")
            if isinstance(meta, str):
                try:
                    meta = json.loads(meta)
                except ValueError:
                    meta = {}
            pg.upsert_sender(
                address=s["sender_address"],
                chain=s["chain"],
                account_id=s.get("account_id"),
                verified=bool(s.get("verified_signature")),
                metadata=meta if isinstance(meta, dict) else {},
                touch=False,
            )
            migrated["msg_senders"] += 1

        for n in snap["nodes"]:
            pg.upsert_node(
                node_id=n["node_id"],
                chain=n["chain"],
                network=n["network"],
                rpc_url=n["rpc_url"],
                status=n.get("status") or "unknown",
                block_height=n.get("block_height"),
                latency_ms=n.get("latency_ms"),
                chain_id=n.get("chain_id"),
                last_error=n.get("last_error"),
            )
            migrated["nodes"] += 1

        for tx in snap["testnet_transactions"]:
            pg.record_tx(tx)
            migrated["testnet_transactions"] += 1

        for ev in snap["ledger_events"]:
            pg.upsert_ledger_index(
                event_id=ev["event_id"],
                account_id=ev["account_id"],
                ledger=ev["ledger"],
                entry_hash=ev["entry_hash"],
                msg_sender=ev.get("msg_sender"),
                seq=ev.get("seq"),
                prev_hash=ev.get("prev_hash"),
                event_type=ev.get("event_type"),
                payload=ev.get("payload"),
                created_at=ev.get("created_at"),
            )
            migrated["ledger_events"] += 1

        # t263u: carry the v3 IPFS snapshot rows (CID metadata + DB mirror payload) into PostgreSQL idempotently
        for snap_row in snap["ipfs_snapshots"]:
            tiers = snap_row.get("tiers_json")
            if isinstance(tiers, str):
                try:
                    tiers = json.loads(tiers)
                except ValueError:
                    tiers = []
            pg.record_ipfs_snapshot(
                cid=snap_row["cid"],
                snapshot_type=snap_row["snapshot_type"],
                account_id=snap_row["account_id"],
                encrypted=bool(snap_row.get("encrypted")),
                sha256=snap_row["sha256"],
                size_bytes=int(snap_row.get("size_bytes") or 0),
                tiers=tiers if isinstance(tiers, list) else [],
                payload_mirror=snap_row.get("payload_mirror") or "",
                created_at=snap_row.get("created_at"),
            )
            migrated["ipfs_snapshots"] += 1

        return {
            "mode": "migrate",
            "target": redact_dsn(target_url),
            "schema_version": pg.schema_version(),
            "migrated": migrated,
            "idempotent": True,
            "zeropoint": zeropoint_suite_status(),
        }
    finally:
        if pg_pool is None:
            pg.close()


def _peak_rss_mib() -> float:
    # Linux ru_maxrss is in KiB
    kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(kb / 1024.0, 2)


def run_benchmark(accounts: int = 10_000, events_per_account: int = 2, lookups: int = 500) -> dict:
    """Run a real, reproducible local SQLite WAL scale benchmark in an isolated temporary DB."""
    n_accounts = max(100, int(accounts))
    k_events = max(1, int(events_per_account))
    n_lookups = max(50, int(lookups))

    with tempfile.TemporaryDirectory(prefix="encreaze-bench-") as tmpdir:
        db_path = Path(tmpdir) / "bench.db"
        db = Database(db_path)
        conn = db.conn
        now = _now_iso()

        # Bulk-insert N synthetic msg_senders (accounts) + N*K ledger events in WAL transactions
        t0 = time.perf_counter()
        sender_rows = [
            (f"0x{i:040x}", "ethereum", f"acct-{i:07d}", 1, 0, now, now, '{"bench":true}')
            for i in range(n_accounts)
        ]
        conn.execute("BEGIN IMMEDIATE")
        conn.executemany(
            "INSERT INTO msg_senders(sender_address, chain, account_id, verified_signature, nonce, last_seen_at, created_at, metadata_json) "
            "VALUES (?,?,?,?,?,?,?,?)",
            sender_rows,
        )
        conn.execute("COMMIT")
        t1 = time.perf_counter()

        ledger_rows = []
        for i in range(n_accounts):
            aid = f"acct-{i:07d}"
            addr = f"0x{i:040x}"
            for seq in range(1, k_events + 1):
                eh = hashlib.sha256(f"{aid}:{seq}".encode()).hexdigest()
                ledger_rows.append((aid, addr, "paper", seq, "deposit", now, eh, '{"amount":"0.00"}', now))
        conn.execute("BEGIN IMMEDIATE")
        conn.executemany(
            "INSERT INTO account_ledger_index(account_id, msg_sender, ledger, seq, event, ts, entry_hash, payload_json, indexed_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            ledger_rows,
        )
        conn.execute("COMMIT")
        t2 = time.perf_counter()

        # Measure real indexed lookups (account_id index on msg_senders + account_ledger_index)
        latencies_ms: list[float] = []
        step = max(1, n_accounts // n_lookups)
        for j in range(n_lookups):
            idx = (j * step) % n_accounts
            aid = f"acct-{idx:07d}"
            lt0 = time.perf_counter()
            s_rows = conn.execute("SELECT sender_address, nonce FROM msg_senders WHERE account_id = ?", (aid,)).fetchall()
            l_rows = conn.execute("SELECT seq, entry_hash FROM account_ledger_index WHERE account_id = ? ORDER BY id LIMIT 10", (aid,)).fetchall()
            lt1 = time.perf_counter()
            assert len(s_rows) == 1 and len(l_rows) == k_events
            latencies_ms.append((lt1 - lt0) * 1000.0)

        latencies_ms.sort()
        p50 = latencies_ms[int(0.50 * (len(latencies_ms) - 1))]
        p95 = latencies_ms[int(0.95 * (len(latencies_ms) - 1))]
        p99 = latencies_ms[int(0.99 * (len(latencies_ms) - 1))]
        mean_ms = sum(latencies_ms) / len(latencies_ms)

        db_bytes = sum(
            Path(str(db_path) + s).stat().st_size
            for s in ("", "-wal", "-shm")
            if Path(str(db_path) + s).exists()
        )
        for c in list(db._conns):
            try:
                c.close()
            except Exception:
                pass

    total_rows = n_accounts + (n_accounts * k_events)
    insert_total_s = t2 - t0
    return {
        "mode": "benchmark",
        "backend": "sqlite-wal",
        "sqlite_version": sqlite3.sqlite_version,
        "accounts": n_accounts,
        "events_per_account": k_events,
        "ledger_events": n_accounts * k_events,
        "total_rows": total_rows,
        "accounts_insert_sec": round(t1 - t0, 4),
        "events_insert_sec": round(t2 - t1, 4),
        "total_insert_sec": round(insert_total_s, 4),
        "rows_per_sec": round(total_rows / max(insert_total_s, 1e-6), 1),
        "indexed_lookups": n_lookups,
        "lookup_p50_ms": round(p50, 4),
        "lookup_p95_ms": round(p95, 4),
        "lookup_p99_ms": round(p99, 4),
        "lookup_mean_ms": round(mean_ms, 4),
        "db_size_bytes": db_bytes,
        "db_size_mib": round(db_bytes / (1024 * 1024), 2),
        "peak_rss_mib": _peak_rss_mib(),
        "temp_db_cleaned": True,
        "zeropoint": zeropoint_suite_status(),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m encreaze_app.migrate_db", description="ENCREAZE PostgreSQL migration CLI & local scale benchmark")
    ap.add_argument("--root", default=str(C.ROOT), help="ENCREAZE repository root (default: this repo)")
    ap.add_argument("--dry-run", action="store_true", help="Report exact rows that would migrate with zero writes")
    ap.add_argument("--target", default=None, help="Target PostgreSQL DSN (postgresql://...)")
    ap.add_argument("--benchmark", action="store_true", help="Run isolated local scale benchmark and delete temp DB")
    ap.add_argument("--accounts", type=int, default=10_000, help="Number of synthetic accounts for --benchmark (default 10000)")
    ap.add_argument("--events-per-account", type=int, default=2, help="Ledger events per account for --benchmark (default 2)")
    args = ap.parse_args(argv)

    if args.benchmark:
        res = run_benchmark(accounts=args.accounts, events_per_account=args.events_per_account)
        print(json.dumps(res, indent=2))
        return 0
    if args.target:
        res = migrate_to_target(args.target, root=Path(args.root))
        print(json.dumps(res, indent=2))
        return 0
    # Default or explicit --dry-run
    res = dry_run(root=Path(args.root))
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
