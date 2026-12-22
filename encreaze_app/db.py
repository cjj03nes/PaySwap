"""t244u: the relational msg.sender + node database (SQLite, WAL mode, foreign keys ON).

File: data/encreaze.db (0600, directory 0700). Standard-library sqlite3 only.

Tables
  schema_migrations      applied schema versions
  msg_senders            one row per (chain, public sender address): the account it belongs to, whether an ownership signature verified it,
                         and a nonce that is incremented whenever a testnet transaction is sent from it
  nodes                  live RPC / Horizon telemetry per chain node (status, block height, latency, chain id, last error)
  testnet_transactions   real TESTNET transactions (and plainly recorded failed / unfunded attempts) with the real tx hash from the chain
  account_ledger_index   indexed mirror of the paper JSONL ledger entries by account_id and msg_sender

Only PUBLIC addresses are stored. Nothing here stores, logs or returns key material."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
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

DATA_DIR = C.ROOT / "data"
DEFAULT_DB = DATA_DIR / "encreaze.db"
SCHEMA_VERSION = 2
DESK_ACCOUNT = "testnet-desk"   # t248u: legacy desk rows (recorded before account_id existed) belong to the shared testnet desk

SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS msg_senders (
    sender_address     TEXT PRIMARY KEY,
    chain              TEXT NOT NULL,
    account_id         TEXT,
    verified_signature INTEGER NOT NULL DEFAULT 0,
    nonce              INTEGER NOT NULL DEFAULT 0,
    last_seen_at       TEXT,
    created_at         TEXT NOT NULL,
    metadata_json      TEXT
);
CREATE INDEX IF NOT EXISTS ix_msg_senders_account ON msg_senders(account_id);
CREATE INDEX IF NOT EXISTS ix_msg_senders_chain ON msg_senders(chain);

CREATE TABLE IF NOT EXISTS nodes (
    node_id         TEXT PRIMARY KEY,
    chain           TEXT NOT NULL,
    network         TEXT NOT NULL,
    rpc_url         TEXT NOT NULL,
    status          TEXT,
    block_height    INTEGER,
    latency_ms      REAL,
    chain_id        TEXT,
    last_checked_at TEXT,
    last_error      TEXT
);

CREATE TABLE IF NOT EXISTS testnet_transactions (
    tx_id            TEXT PRIMARY KEY,
    chain            TEXT NOT NULL,
    network          TEXT NOT NULL,
    msg_sender       TEXT,
    recipient        TEXT,
    asset            TEXT,
    amount           TEXT,
    tx_hash          TEXT,
    explorer_url     TEXT,
    status           TEXT NOT NULL,
    fee_paid         TEXT,
    block_or_slot    INTEGER,
    quote_id         TEXT,
    created_at       TEXT NOT NULL,
    raw_receipt_json TEXT,
    kind             TEXT,
    note             TEXT
);
CREATE INDEX IF NOT EXISTS ix_ttx_chain ON testnet_transactions(chain);
CREATE INDEX IF NOT EXISTS ix_ttx_sender ON testnet_transactions(msg_sender);
CREATE INDEX IF NOT EXISTS ix_ttx_status ON testnet_transactions(status);
CREATE UNIQUE INDEX IF NOT EXISTS ux_ttx_hash ON testnet_transactions(chain, tx_hash) WHERE tx_hash IS NOT NULL;

CREATE TABLE IF NOT EXISTS account_ledger_index (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id   TEXT NOT NULL,
    msg_sender   TEXT,
    ledger       TEXT NOT NULL,
    seq          INTEGER,
    event        TEXT,
    ts           TEXT,
    entry_hash   TEXT NOT NULL,
    payload_json TEXT,
    indexed_at   TEXT NOT NULL,
    UNIQUE(account_id, ledger, entry_hash)
);
CREATE INDEX IF NOT EXISTS ix_ali_account ON account_ledger_index(account_id);
CREATE INDEX IF NOT EXISTS ix_ali_sender ON account_ledger_index(msg_sender);
"""

TABLES = ("schema_migrations", "msg_senders", "nodes", "testnet_transactions", "account_ledger_index", "ipfs_snapshots")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    """Thread-safe SQLite access: one connection per thread, WAL, foreign keys on, a write lock for multi-statement writes."""

    def __init__(self, path=None):
        self.path = Path(path or DEFAULT_DB)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        if not self.path.exists():
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT, 0o600)
            os.close(fd)
        self._local = threading.local()
        self._conns: list = []
        self._conns_lock = threading.Lock()
        self.write_lock = threading.RLock()
        self.migrate()
        self._chmod()

    def _chmod(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self.path) + suffix)
            try:
                if p.exists():
                    os.chmod(p, 0o600)
            except OSError:
                pass

    @property
    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(str(self.path), timeout=15, isolation_level=None, check_same_thread=True)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA foreign_keys=ON")
            c.execute("PRAGMA busy_timeout=15000")
            c.execute("PRAGMA synchronous=NORMAL")
            self._local.conn = c
            with self._conns_lock:
                self._conns.append(c)
        return c

    # ---- schema ---------------------------------------------------------------------------------------------------------------
    def migrate(self) -> int:
        with self.write_lock:
            c = self.conn
            c.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)")
            have = {r[0] for r in c.execute("SELECT version FROM schema_migrations")}
            if 1 not in have:
                c.execute("BEGIN IMMEDIATE")
                try:
                    for stmt in SCHEMA_V1.split(";"):
                        if stmt.strip():
                            c.execute(stmt)
                    c.execute("INSERT OR IGNORE INTO schema_migrations(version, name, applied_at) VALUES (1, 'msg_senders, nodes, testnet_transactions, account_ledger_index', ?)", (now_iso(),))
                    c.execute("COMMIT")
                except Exception:
                    c.execute("ROLLBACK")
                    raise
            self._migrate_v2(have)
            self._migrate_v3(have)
            return self.schema_version()

    def _migrate_v2(self, have: set) -> None:
        """t248u (audit M-2): add testnet_transactions.account_id so transaction history can be scoped per account.
        Existing rows are preserved; rows recorded before this column existed are attributed to the shared testnet desk."""
        c = self.conn
        cols = {r[1] for r in c.execute("PRAGMA table_info(testnet_transactions)")}
        if 2 in have and "account_id" in cols:
            return
        c.execute("BEGIN IMMEDIATE")
        try:
            if "account_id" not in cols:
                c.execute("ALTER TABLE testnet_transactions ADD COLUMN account_id TEXT")
            c.execute("UPDATE testnet_transactions SET account_id=? WHERE account_id IS NULL", (DESK_ACCOUNT,))
            c.execute("CREATE INDEX IF NOT EXISTS ix_ttx_account ON testnet_transactions(account_id)")
            c.execute("INSERT OR IGNORE INTO schema_migrations(version, name, applied_at) VALUES (2, 't248u: testnet_transactions.account_id (per-account scoping)', ?)", (now_iso(),))
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise

    def _migrate_v3(self, have: set) -> None:
        """t255u/t256u: add ipfs_snapshots table for multi-tier IPFS + DB content-addressed mirror (no SPOF)."""
        c = self.conn
        has_tbl = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ipfs_snapshots'").fetchone() is not None
        if 3 in have and has_tbl:
            return
        c.execute("BEGIN IMMEDIATE")
        try:
            c.execute(
                """CREATE TABLE IF NOT EXISTS ipfs_snapshots (
                    cid            TEXT PRIMARY KEY,
                    snapshot_type  TEXT NOT NULL,
                    account_id     TEXT NOT NULL,
                    encrypted      INTEGER NOT NULL DEFAULT 0,
                    sha256         TEXT NOT NULL,
                    size_bytes     INTEGER NOT NULL,
                    tiers_json     TEXT NOT NULL,
                    payload_mirror TEXT NOT NULL,
                    created_at     TEXT NOT NULL
                )"""
            )
            c.execute("CREATE INDEX IF NOT EXISTS ix_ipfs_account ON ipfs_snapshots(account_id)")
            c.execute("CREATE INDEX IF NOT EXISTS ix_ipfs_type ON ipfs_snapshots(snapshot_type)")
            c.execute("CREATE INDEX IF NOT EXISTS ix_ipfs_created ON ipfs_snapshots(created_at DESC)")
            c.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, name, applied_at) VALUES (3, 't255u: ipfs_snapshots (multi-tier IPFS + DB mirror)', ?)",
                (now_iso(),),
            )
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise

    def schema_version(self) -> int:
        r = self.conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()
        return int(r[0])

    # ---- status ---------------------------------------------------------------------------------------------------------------
    def status(self) -> dict:
        c = self.conn
        counts = {t: int(c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]) for t in TABLES}
        size = sum(Path(str(self.path) + s).stat().st_size for s in ("", "-wal", "-shm") if Path(str(self.path) + s).exists())
        try:
            rel = str(self.path.relative_to(C.ROOT))
        except ValueError:
            rel = self.path.name
        out = {
            "backend": "sqlite",
            "engine": "SQLite " + sqlite3.sqlite_version,
            "driver": "python stdlib sqlite3",
            "postgres_ready": True,
            "partitioning_supported": True,
            "external_sessions_supported": True,
            "migration_cli": "encreaze_app.migrate_db",
            "file": rel,
            "journal_mode": c.execute("PRAGMA journal_mode").fetchone()[0],
            "foreign_keys": bool(c.execute("PRAGMA foreign_keys").fetchone()[0]),
            "schema_version": self.schema_version(),
            "migrations": [dict(r) for r in c.execute("SELECT version, name, applied_at FROM schema_migrations ORDER BY version")],
            "tables": counts,
            "file_size_bytes": size,
            "file_mode": oct(self.path.stat().st_mode & 0o777),
            "stores": "public addresses, node telemetry, testnet transaction receipts and a paper ledger index; never key material",
        }
        out["zeropoint"] = zeropoint_suite_status(db_status=out)
        return out

    # ---- msg_senders ----------------------------------------------------------------------------------------------------------
    def upsert_sender(self, address: str, chain: str, account_id: str | None = None, verified: bool | None = None,
                      metadata: dict | None = None, touch: bool = True) -> dict:
        if not address or not isinstance(address, str):
            raise ValueError("sender address required")
        t = now_iso()
        with self.write_lock:
            c = self.conn
            row = c.execute("SELECT * FROM msg_senders WHERE sender_address=?", (address,)).fetchone()
            if row is None:
                c.execute("INSERT INTO msg_senders(sender_address, chain, account_id, verified_signature, nonce, last_seen_at, created_at, metadata_json) "
                          "VALUES (?,?,?,?,0,?,?,?)", (address, chain, account_id, 1 if verified else 0, t, t, json.dumps(metadata or {}, sort_keys=True)))
            else:
                meta = json.loads(row["metadata_json"] or "{}")
                if metadata:
                    meta.update(metadata)
                c.execute("UPDATE msg_senders SET chain=?, account_id=COALESCE(?, account_id), verified_signature=CASE WHEN ? THEN 1 ELSE verified_signature END, "
                          "last_seen_at=CASE WHEN ? THEN ? ELSE last_seen_at END, metadata_json=? WHERE sender_address=?",
                          (chain or row["chain"], account_id, 1 if verified else 0, 1 if touch else 0, t, json.dumps(meta, sort_keys=True), address))
            return self.sender(address)

    def bump_nonce(self, address: str) -> int:
        with self.write_lock:
            self.conn.execute("UPDATE msg_senders SET nonce = nonce + 1, last_seen_at=? WHERE sender_address=?", (now_iso(), address))
            r = self.conn.execute("SELECT nonce FROM msg_senders WHERE sender_address=?", (address,)).fetchone()
            return int(r[0]) if r else 0

    def set_sender_nonce(self, address: str, nonce: int) -> int:
        n = max(0, int(nonce))
        with self.write_lock:
            self.conn.execute("UPDATE msg_senders SET nonce = MAX(nonce, ?) WHERE sender_address=?", (n, address))
            r = self.conn.execute("SELECT nonce FROM msg_senders WHERE sender_address=?", (address,)).fetchone()
            return int(r[0]) if r else 0

    def sender(self, address: str) -> dict | None:
        r = self.conn.execute("SELECT * FROM msg_senders WHERE sender_address=?", (address,)).fetchone()
        return self._sender_row(r) if r else None

    @staticmethod
    def _sender_row(r) -> dict:
        d = dict(r)
        d["verified_signature"] = bool(d["verified_signature"])
        try:
            d["metadata"] = json.loads(d.pop("metadata_json") or "{}")
        except ValueError:
            d["metadata"] = {}
        return d

    def senders(self, account_id: str | None = None, address: str | None = None, chain: str | None = None, include_all: bool = False, limit: int = 500) -> list:
        sql, args, where = "SELECT * FROM msg_senders", [], []
        if not include_all:
            where.append("account_id = ?")
            args.append(account_id or "")
        elif account_id:
            where.append("account_id = ?")
            args.append(account_id)
        if address:
            where.append("lower(sender_address) = lower(?)")
            args.append(address)
        if chain:
            where.append("chain = ?")
            args.append(chain)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at, sender_address LIMIT ?"
        args.append(int(limit))
        return [self._sender_row(r) for r in self.conn.execute(sql, args)]

    # ---- nodes ----------------------------------------------------------------------------------------------------------------
    def upsert_node(self, node_id: str, chain: str, network: str, rpc_url: str, status: str, block_height=None, latency_ms=None,
                    chain_id=None, last_error=None) -> dict:
        with self.write_lock:
            self.conn.execute(
                "INSERT INTO nodes(node_id, chain, network, rpc_url, status, block_height, latency_ms, chain_id, last_checked_at, last_error) VALUES (?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(node_id) DO UPDATE SET chain=excluded.chain, network=excluded.network, rpc_url=excluded.rpc_url, status=excluded.status, "
                "block_height=excluded.block_height, latency_ms=excluded.latency_ms, chain_id=excluded.chain_id, last_checked_at=excluded.last_checked_at, last_error=excluded.last_error",
                (node_id, chain, network, rpc_url, status, block_height, latency_ms, None if chain_id is None else str(chain_id), now_iso(), last_error))
        return dict(self.conn.execute("SELECT * FROM nodes WHERE node_id=?", (node_id,)).fetchone())

    def nodes(self) -> list:
        return [dict(r) for r in self.conn.execute("SELECT * FROM nodes ORDER BY chain, node_id")]

    # ---- testnet transactions -------------------------------------------------------------------------------------------------
    def record_tx(self, rec: dict) -> dict:
        cols = ("tx_id", "chain", "network", "msg_sender", "recipient", "asset", "amount", "tx_hash", "explorer_url", "status", "fee_paid",
                "block_or_slot", "quote_id", "created_at", "raw_receipt_json", "kind", "note", "account_id")
        rec = dict(rec)
        if not rec.get("account_id"):
            prev = self.conn.execute("SELECT account_id FROM testnet_transactions WHERE tx_id=?", (rec.get("tx_id"),)).fetchone()
            rec["account_id"] = (prev[0] if prev and prev[0] else None) or DESK_ACCOUNT   # re-records keep the original account
        rec.setdefault("created_at", now_iso())
        if isinstance(rec.get("raw_receipt_json"), (dict, list)):
            rec["raw_receipt_json"] = json.dumps(rec["raw_receipt_json"], sort_keys=True, default=str)
        for k in ("amount", "fee_paid"):
            if rec.get(k) is not None:
                rec[k] = str(rec[k])
        with self.write_lock:
            self.conn.execute(f"INSERT OR REPLACE INTO testnet_transactions({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", [rec.get(k) for k in cols])
        return self.tx(rec["tx_id"])

    @staticmethod
    def _tx_row(r) -> dict:
        d = dict(r)
        raw = d.pop("raw_receipt_json", None)
        try:
            d["raw_receipt"] = json.loads(raw) if raw else None
        except ValueError:
            d["raw_receipt"] = None
        return d

    def tx(self, tx_id: str) -> dict | None:
        r = self.conn.execute("SELECT * FROM testnet_transactions WHERE tx_id=?", (tx_id,)).fetchone()
        return self._tx_row(r) if r else None

    def tx_by_hash(self, chain: str, tx_hash: str) -> dict | None:
        r = self.conn.execute("SELECT * FROM testnet_transactions WHERE chain=? AND tx_hash=?", (chain, tx_hash)).fetchone()
        return self._tx_row(r) if r else None

    def transactions(self, chain: str | None = None, msg_sender: str | None = None, status: str | None = None, limit: int = 200,
                     account_id: str | None = None) -> list:
        """account_id=None returns every row (owner scope); otherwise only rows recorded by that account."""
        sql, args, where = "SELECT * FROM testnet_transactions", [], []
        for col, val in (("chain", chain), ("msg_sender", msg_sender), ("status", status), ("account_id", account_id)):
            if val:
                where.append(f"{col} = ?")
                args.append(val)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC, tx_id DESC LIMIT ?"
        args.append(max(1, min(int(limit), 1000)))
        return [self._tx_row(r) for r in self.conn.execute(sql, args)]

    def confirmed_counts(self) -> dict:
        out = {}
        for r in self.conn.execute("SELECT chain, COUNT(*) FROM testnet_transactions WHERE status='confirmed' AND tx_hash IS NOT NULL GROUP BY chain"):
            out[r[0]] = int(r[1])
        return out

    # ---- ledger index ---------------------------------------------------------------------------------------------------------
    def index_ledger_file(self, account_id: str, ledger: str, path: Path, msg_sender: str | None = None) -> int:
        if not path.exists():
            return 0
        n = 0
        with self.write_lock:
            c = self.conn
            for line in path.read_text().splitlines():
                line = line.strip()
                if not line:
                    continue
                h = hashlib.sha256(line.encode()).hexdigest()
                try:
                    obj = json.loads(line)
                except ValueError:
                    obj = {}
                cur = c.execute("INSERT OR IGNORE INTO account_ledger_index(account_id, msg_sender, ledger, seq, event, ts, entry_hash, payload_json, indexed_at) "
                                "VALUES (?,?,?,?,?,?,?,?,?)",
                                (account_id, msg_sender, ledger, obj.get("seq") if isinstance(obj.get("seq"), int) else None,
                                 str(obj.get("event") or obj.get("type") or "")[:60] or None, obj.get("ts"), h, line[:4000], now_iso()))
                n += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        return n

    def ledger_index(self, account_id: str | None = None, msg_sender: str | None = None, limit: int = 200) -> list:
        sql, args, where = "SELECT id, account_id, msg_sender, ledger, seq, event, ts, entry_hash, indexed_at FROM account_ledger_index", [], []
        if account_id:
            where.append("account_id = ?")
            args.append(account_id)
        if msg_sender:
            where.append("msg_sender = ?")
            args.append(msg_sender)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id LIMIT ?"
        args.append(int(limit))
        return [dict(r) for r in self.conn.execute(sql, args)]


    # ---- unified repository aliases & externalized session helpers (t250u) ----------------------------------------------------
    list_senders = senders
    list_nodes = nodes
    record_transaction = record_tx
    list_ledger_index = ledger_index

    def upsert_ledger_index(
        self,
        *,
        event_id: str,
        account_id: str,
        ledger: str,
        entry_hash: str,
        msg_sender: str | None = None,
        seq: int | None = None,
        prev_hash: str | None = None,
        event_type: str | None = None,
        payload: dict | str | None = None,
        created_at: str | None = None,
    ) -> bool:
        payload_str = json.dumps(payload, sort_keys=True) if isinstance(payload, dict) else (payload or "{}")
        with self.write_lock:
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO account_ledger_index"
                "(account_id, msg_sender, ledger, seq, event, ts, entry_hash, payload_json, indexed_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (account_id, msg_sender, ledger, seq, (event_type or "")[:60] or None, created_at, entry_hash, payload_str[:4000], now_iso()),
            )
            return bool(cur.rowcount and cur.rowcount > 0)

    def ensure_monthly_partition(self, table: str, year: int, month: int) -> dict:
        if table not in ("testnet_transactions", "ledger_events"):
            raise ValueError(f"unsupported partitioned table: {table!r}")
        y, m = int(year), int(month)
        if not (2020 <= y <= 2100) or not (1 <= m <= 12):
            raise ValueError(f"invalid partition year/month: {y}-{m:02d}")
        return {
            "backend": "sqlite",
            "table": table,
            "partition": f"{table}_y{y:04d}m{m:02d}",
            "year": y,
            "month": m,
            "native_partition": False,
            "note": "native RANGE partitioning activates automatically when ENCREAZE_DATABASE_URL points to PostgreSQL",
        }

    def _ensure_sessions_table(self) -> None:
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS sessions ("
            "session_id_hash TEXT PRIMARY KEY, "
            "account_id TEXT NOT NULL, "
            "email TEXT NOT NULL, "
            "expires_at TEXT NOT NULL, "
            "created_at TEXT NOT NULL, "
            "last_seen_at TEXT NOT NULL)"
        )

    def put_session(self, session_id_hash: str, account_id: str, email: str, expires_at: str) -> dict:
        if not session_id_hash or not account_id or not email:
            raise ValueError("session_id_hash, account_id, and email are required")
        t = now_iso()
        with self.write_lock:
            self._ensure_sessions_table()
            self.conn.execute(
                "INSERT INTO sessions(session_id_hash, account_id, email, expires_at, created_at, last_seen_at) "
                "VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(session_id_hash) DO UPDATE SET "
                "account_id=excluded.account_id, email=excluded.email, expires_at=excluded.expires_at, last_seen_at=excluded.last_seen_at",
                (session_id_hash, account_id, email, expires_at, t, t),
            )
            row = self.conn.execute("SELECT * FROM sessions WHERE session_id_hash=?", (session_id_hash,)).fetchone()
        return dict(row) if row else {}

    def get_session(self, session_id_hash: str) -> dict | None:
        with self.write_lock:
            self._ensure_sessions_table()
            row = self.conn.execute(
                "SELECT session_id_hash, account_id, email, expires_at, created_at, last_seen_at "
                "FROM sessions WHERE session_id_hash=? AND expires_at > ?",
                (session_id_hash, now_iso()),
            ).fetchone()
        return dict(row) if row else None

    def delete_session(self, session_id_hash: str) -> bool:
        with self.write_lock:
            self._ensure_sessions_table()
            cur = self.conn.execute("DELETE FROM sessions WHERE session_id_hash=?", (session_id_hash,))
            return bool(cur.rowcount and cur.rowcount > 0)

    def delete_sessions_for_email(self, email: str) -> int:
        if not email:
            return 0
        with self.write_lock:
            self._ensure_sessions_table()
            cur = self.conn.execute("DELETE FROM sessions WHERE lower(email) = lower(?)", (email,))
            return int(cur.rowcount or 0)

    def prune_expired_sessions(self) -> int:
        with self.write_lock:
            self._ensure_sessions_table()
            cur = self.conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now_iso(),))
            return int(cur.rowcount or 0)

    def _ensure_accounts_table(self) -> None:
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS accounts ("
            "account_id TEXT PRIMARY KEY, "
            "email TEXT NOT NULL UNIQUE, "
            "password_hash TEXT NOT NULL, "
            "role TEXT NOT NULL DEFAULT 'user', "
            "wallets_zpe TEXT NOT NULL DEFAULT '{}', "
            "account_addresses TEXT NOT NULL DEFAULT '{}', "
            "account_keys_zpe TEXT NOT NULL DEFAULT '{}', "
            "pw_changed TEXT, "
            "created_at TEXT NOT NULL, "
            "updated_at TEXT NOT NULL)"
        )

    @staticmethod
    def _account_row(r) -> dict | None:
        if not r:
            return None
        d = dict(r)
        for col in ("wallets_zpe", "account_addresses", "account_keys_zpe"):
            val = d.get(col)
            if isinstance(val, str):
                try:
                    d[col] = json.loads(val) if val else {}
                except ValueError:
                    d[col] = {}
            elif val is None:
                d[col] = {}
        return d

    def upsert_account(
        self,
        *,
        account_id: str,
        email: str,
        password_hash: str,
        role: str = "user",
        wallets_zpe: dict | None = None,
        account_addresses: dict | None = None,
        account_keys_zpe: dict | None = None,
        created_at: str | None = None,
        pw_changed: str | None = None,
    ) -> dict:
        if not account_id or not email or not password_hash:
            raise ValueError("account_id, email, and password_hash are required")
        t = now_iso()
        created = created_at or t
        w_json = json.dumps(wallets_zpe or {}, sort_keys=True)
        a_json = json.dumps(account_addresses or {}, sort_keys=True)
        k_json = json.dumps(account_keys_zpe or {}, sort_keys=True)
        with self.write_lock:
            self._ensure_accounts_table()
            self.conn.execute(
                "INSERT INTO accounts(account_id, email, password_hash, role, wallets_zpe, account_addresses, account_keys_zpe, pw_changed, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(account_id) DO UPDATE SET "
                "email=excluded.email, password_hash=excluded.password_hash, role=excluded.role, "
                "wallets_zpe=excluded.wallets_zpe, account_addresses=excluded.account_addresses, "
                "account_keys_zpe=excluded.account_keys_zpe, pw_changed=COALESCE(excluded.pw_changed, accounts.pw_changed), "
                "updated_at=excluded.updated_at",
                (account_id, email.strip().lower(), password_hash, role or "user", w_json, a_json, k_json, pw_changed, created, t),
            )
            row = self.conn.execute("SELECT * FROM accounts WHERE account_id=?", (account_id,)).fetchone()
        return self._account_row(row) or {}

    def get_account_by_email(self, email: str) -> dict | None:
        if not email:
            return None
        with self.write_lock:
            self._ensure_accounts_table()
            row = self.conn.execute("SELECT * FROM accounts WHERE lower(email) = lower(?)", (email.strip(),)).fetchone()
        return self._account_row(row)

    def get_account_by_id(self, account_id: str) -> dict | None:
        if not account_id:
            return None
        with self.write_lock:
            self._ensure_accounts_table()
            row = self.conn.execute("SELECT * FROM accounts WHERE account_id=?", (account_id,)).fetchone()
        return self._account_row(row)

    def list_accounts(self, limit: int = 1000) -> list[dict]:
        with self.write_lock:
            self._ensure_accounts_table()
            rows = self.conn.execute(
                "SELECT * FROM accounts ORDER BY created_at ASC, account_id ASC LIMIT ?",
                (max(1, min(int(limit), 5000)),),
            ).fetchall()
        return [r for r in (self._account_row(x) for x in rows) if r is not None]

    # ---- ipfs_snapshots (multi-tier IPFS + DB mirror) -----------------------------------------
    @staticmethod
    def _ipfs_row(r: dict, include_mirror: bool = False) -> dict:
        out = {
            "cid": r["cid"],
            "snapshot_type": r["snapshot_type"],
            "account_id": r["account_id"],
            "encrypted": bool(r["encrypted"]),
            "sha256": r["sha256"],
            "size_bytes": int(r["size_bytes"]),
            "tiers": json.loads(r["tiers_json"]) if r.get("tiers_json") else [],
            "has_mirror": bool(r.get("payload_mirror")),
            "created_at": r["created_at"],
        }
        if include_mirror:
            out["payload_mirror"] = r.get("payload_mirror")
        return out

    def record_ipfs_snapshot(
        self,
        *,
        cid: str,
        snapshot_type: str,
        account_id: str,
        encrypted: bool,
        sha256: str,
        size_bytes: int,
        tiers: list,
        payload_mirror: str,
        created_at: str | None = None,
    ) -> dict:
        ts = created_at or now_iso()
        tiers_json = json.dumps(tiers, sort_keys=True)
        with self.write_lock:
            self.conn.execute(
                """INSERT INTO ipfs_snapshots(cid, snapshot_type, account_id, encrypted, sha256, size_bytes, tiers_json, payload_mirror, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(cid) DO UPDATE SET
                     snapshot_type=excluded.snapshot_type,
                     account_id=excluded.account_id,
                     encrypted=excluded.encrypted,
                     sha256=excluded.sha256,
                     size_bytes=excluded.size_bytes,
                     tiers_json=excluded.tiers_json,
                     payload_mirror=excluded.payload_mirror,
                     created_at=excluded.created_at""",
                (cid, snapshot_type, account_id, 1 if encrypted else 0, sha256, int(size_bytes), tiers_json, payload_mirror, ts),
            )
            row = self.conn.execute("SELECT * FROM ipfs_snapshots WHERE cid=?", (cid,)).fetchone()
        return self._ipfs_row(dict(row), include_mirror=False)

    def get_ipfs_snapshot(self, cid: str, account_id: str | None = None) -> dict | None:
        if account_id is not None:
            row = self.conn.execute("SELECT * FROM ipfs_snapshots WHERE cid=? AND account_id=?", (cid, account_id)).fetchone()
        else:
            row = self.conn.execute("SELECT * FROM ipfs_snapshots WHERE cid=?", (cid,)).fetchone()
        return self._ipfs_row(dict(row), include_mirror=True) if row else None

    def list_ipfs_snapshots(
        self,
        account_id: str | None = None,
        snapshot_type: str | None = None,
        limit: int = 100,
    ) -> list[dict]:
        sql = "SELECT * FROM ipfs_snapshots"
        where, args = [], []
        if account_id is not None:
            where.append("account_id=?")
            args.append(account_id)
        if snapshot_type:
            where.append("snapshot_type=?")
            args.append(snapshot_type)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC, cid DESC LIMIT ?"
        args.append(max(1, min(int(limit), 500)))
        rows = self.conn.execute(sql, tuple(args)).fetchall()
        return [self._ipfs_row(dict(r), include_mirror=False) for r in rows]


_DB: Database | None = None
_DB_LOCK = threading.Lock()


def open_db(
    path=None,
    database_url: str | None = None,
    *,
    key_dir=None,
    ipfs_url: str | None = None,
    postgres_url: str | None = None,
    mode: str | None = None,
    pg_pool=None,
):
    """Backend selector driven by ENCREAZE_DATABASE_URL (+ optional ENCREAZE_DATABASE_MODE=combined / ENCREAZE_IPFS_DATABASE_URL / ENCREAZE_POSTGRES_URL).
    - Combined mode (Postgres durable primary + SQLite WAL local mirror + encrypted IPFS off-box store):
        * activated when ENCREAZE_DATABASE_MODE=combined, OR when both a PostgreSQL URL and an IPFS URL are configured.
        * never silently drops a required store in explicit combined mode.
    - Single-backend modes (backward-compatible):
        * ipfs://, ipfs+http://, ipfs+https:// -> IpfsDatabase (encrypted IPFS msg.sender/node DB + SQLite WAL mirror)
        * postgresql:// or postgres://         -> PostgresDB (pooled PostgreSQL adapter)
        * sqlite:///path or unset              -> SQLite WAL Database (data/encreaze.db, mode 0600)
    """
    from .db_combined import CombinedDatabase
    from .db_ipfs import IpfsDatabase, is_ipfs_url
    from .db_pg import PostgresDB, is_postgres_url

    url = (database_url if database_url is not None else os.environ.get("ENCREAZE_DATABASE_URL", "")).strip()
    env_mode = (mode if mode is not None else os.environ.get("ENCREAZE_DATABASE_MODE", "")).strip().lower()
    env_ipfs = (ipfs_url if ipfs_url is not None else os.environ.get("ENCREAZE_IPFS_DATABASE_URL", "")).strip()
    env_pg = (postgres_url if postgres_url is not None else os.environ.get("ENCREAZE_POSTGRES_URL", "")).strip()
    mirror_env = os.environ.get("ENCREAZE_SQLITE_MIRROR_PATH", "").strip()
    mirror_path = Path(path) if path is not None else (Path(mirror_env) if mirror_env else DEFAULT_DB)

    resolved_pg = url if is_postgres_url(url) else (env_pg if is_postgres_url(env_pg) else "")
    resolved_ipfs = url if is_ipfs_url(url) else (env_ipfs if is_ipfs_url(env_ipfs) else "")

    if env_mode == "combined" or (resolved_pg and resolved_ipfs):
        if not resolved_pg:
            raise ValueError(
                "ENCREAZE_DATABASE_MODE=combined requires a PostgreSQL URL in ENCREAZE_DATABASE_URL or ENCREAZE_POSTGRES_URL"
            )
        if not resolved_ipfs:
            resolved_ipfs = "ipfs://pinata/encreaze" if os.environ.get("ENCREAZE_PINATA_JWT", "").strip() else "ipfs://local/encreaze"
        return CombinedDatabase(
            postgres_dsn=resolved_pg,
            sqlite_path=mirror_path,
            ipfs_url=resolved_ipfs,
            key_dir=key_dir,
            pg_pool=pg_pool,
        )

    if is_ipfs_url(url):
        return IpfsDatabase(url, mirror_path=mirror_path, key_dir=key_dir)
    if is_postgres_url(url):
        return PostgresDB(url, pool=pg_pool)
    if url.lower().startswith("sqlite:///"):
        return Database(Path(url[len("sqlite:///"):]))
    if url.lower().startswith("sqlite://"):
        rel = url[len("sqlite://"):]
        return Database(Path(rel) if rel else mirror_path)
    return Database(mirror_path)


def get_db(
    path=None,
    database_url: str | None = None,
    *,
    key_dir=None,
    ipfs_url: str | None = None,
    postgres_url: str | None = None,
    mode: str | None = None,
):
    """Process-wide database (ENCREAZE_DATABASE_URL / combined mode if set, else SQLite WAL data/encreaze.db)."""
    global _DB
    has_env = bool(
        os.environ.get("ENCREAZE_DATABASE_URL", "").strip()
        or os.environ.get("ENCREAZE_DATABASE_MODE", "").strip()
        or os.environ.get("ENCREAZE_IPFS_DATABASE_URL", "").strip()
        or os.environ.get("ENCREAZE_POSTGRES_URL", "").strip()
    )
    if any(x is not None for x in (path, database_url, ipfs_url, postgres_url, mode)) or has_env:
        return open_db(
            path=path,
            database_url=database_url,
            key_dir=key_dir,
            ipfs_url=ipfs_url,
            postgres_url=postgres_url,
            mode=mode,
        )
    with _DB_LOCK:
        if _DB is None:
            _DB = Database(DEFAULT_DB)
        return _DB
