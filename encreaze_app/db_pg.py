"""t250u: Pooled PostgreSQL database adapter for ENCREAZE.

Implements the exact same repository contract as SQLite WAL Database in db.py,
plus monthly range partitioning and externalized session storage for stateless
multi-worker deployments.

All SQL queries are strictly parameterized (%s placeholders); user input is
never interpolated into SQL strings.

Driver support:
  * psycopg (v3) + psycopg_pool.ConnectionPool (preferred)
  * psycopg2.pool.ThreadedConnectionPool (fallback)
  * Injectable pool/connection factory for offline unit testing
  * Raises PostgresDriverMissingError with clear install guidance when neither
    driver is installed and a live postgresql:// DSN is opened.
"""
from __future__ import annotations

import hashlib
import json
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from . import config as C
from .zeropoint import (
    zeropointEncryption,
    zeropointIntelligence,
    zeropointLuck,
    zeropointShield,
    zeropoint_suite_status,
)

MIGRATIONS_DIR = C.ROOT / "migrations" / "postgres"
INIT_SQL_PATH = MIGRATIONS_DIR / "001_init.sql"
DESK_ACCOUNT = "testnet-desk"
PARTITIONED_TABLES = frozenset({"testnet_transactions", "ledger_events"})
PG_TABLES = (
    "schema_migrations",
    "accounts",
    "msg_senders",
    "nodes",
    "testnet_transactions",
    "ledger_events",
    "sessions",
    "ipfs_snapshots",
)


class PostgresDriverMissingError(RuntimeError):
    """Raised when ENCREAZE_DATABASE_URL targets PostgreSQL without psycopg installed."""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def is_postgres_url(url: str | None) -> bool:
    if not url or not isinstance(url, str):
        return False
    low = url.strip().lower()
    return low.startswith("postgresql://") or low.startswith("postgres://")


def redact_dsn(dsn: str) -> str:
    """Return a log-safe DSN with any password replaced by '***'."""
    try:
        p = urlparse(dsn)
        if not p.scheme:
            return "<invalid-dsn>"
        host = p.hostname or ""
        port = f":{p.port}" if p.port else ""
        user = p.username or ""
        auth = f"{user}:***@" if (user and p.password is not None) else (f"{user}@" if user else "")
        return f"{p.scheme}://{auth}{host}{port}{p.path or ''}"
    except Exception:  # noqa: BLE001
        return "<redacted-dsn>"


def _load_init_sql() -> tuple[str, str]:
    sql = INIT_SQL_PATH.read_text(encoding="utf-8")
    checksum = hashlib.sha256(sql.encode("utf-8")).hexdigest()
    return sql, checksum


def _detect_driver():
    """Return ('psycopg', psycopg_mod, pool_mod) or ('psycopg2', psycopg2_mod, pool_mod) or (None, None, None)."""
    try:
        import psycopg  # type: ignore[import-not-found]
        try:
            import psycopg_pool  # type: ignore[import-not-found]
        except ImportError:
            psycopg_pool = None
        return "psycopg", psycopg, psycopg_pool
    except ImportError:
        pass
    try:
        import psycopg2  # type: ignore[import-not-found]
        import psycopg2.pool  # type: ignore[import-not-found]
        return "psycopg2", psycopg2, psycopg2.pool
    except ImportError:
        return None, None, None


class PostgresDB:
    """Pooled PostgreSQL repository matching db.Database + partitions + sessions."""

    def __init__(
        self,
        dsn: str,
        *,
        min_size: int = 2,
        max_size: int = 16,
        pool: Any = None,
        auto_migrate: bool = True,
    ):
        if not dsn or not is_postgres_url(dsn):
            raise ValueError("PostgresDB requires a postgresql:// or postgres:// DSN")
        self.dsn = dsn
        self.dsn_redacted = redact_dsn(dsn)
        self.min_size = max(1, int(min_size))
        self.max_size = max(self.min_size, int(max_size))
        self._pool = pool
        self._driver_name = "injected" if pool is not None else None
        self._psycopg_mod = None
        if self._pool is None:
            self._init_pool()
        if auto_migrate:
            self.migrate()

    def _init_pool(self) -> None:
        name, mod, pool_mod = _detect_driver()
        if name is None:
            raise PostgresDriverMissingError(
                "PostgreSQL DSN configured, but neither 'psycopg' (v3 + psycopg_pool) nor 'psycopg2' "
                "is installed in this Python environment. Install with: "
                "pip install 'psycopg[binary,pool]'  (or unset ENCREAZE_DATABASE_URL to use the SQLite WAL fallback)."
            )
        self._driver_name = name
        self._psycopg_mod = mod
        if name == "psycopg" and pool_mod is not None:
            self._pool = pool_mod.ConnectionPool(
                conninfo=self.dsn,
                min_size=self.min_size,
                max_size=self.max_size,
                open=True,
            )
        elif name == "psycopg":
            self._pool = None  # direct connect fallback
        else:
            self._pool = pool_mod.ThreadedConnectionPool(self.min_size, self.max_size, dsn=self.dsn)

    @contextmanager
    def _connection(self):
        if self._driver_name == "injected":
            with self._pool.connection() as conn:
                yield conn
            return
        if self._driver_name == "psycopg":
            if self._pool is not None:
                with self._pool.connection() as conn:
                    yield conn
            else:
                with self._psycopg_mod.connect(self.dsn) as conn:
                    yield conn
            return
        # psycopg2 ThreadedConnectionPool
        conn = self._pool.getconn()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            self._pool.putconn(conn)

    def close(self) -> None:
        if self._pool is None:
            return
        if hasattr(self._pool, "close"):
            self._pool.close()
        elif hasattr(self._pool, "closeall"):
            self._pool.closeall()

    @staticmethod
    def _row_to_dict(cur, row) -> dict | None:
        if row is None:
            return None
        if isinstance(row, dict):
            return dict(row)
        cols = [d[0] for d in cur.description]
        return dict(zip(cols, row))

    @staticmethod
    def _rows_to_dicts(cur, rows) -> list[dict]:
        out = []
        cols = [d[0] for d in cur.description] if cur.description else []
        for r in rows:
            out.append(dict(r) if isinstance(r, dict) else dict(zip(cols, r)))
        return out

    # ---- schema & partitions ------------------------------------------------------------------
    def migrate(self) -> int:
        sql, checksum = _load_init_sql()
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql)
                cur.execute(
                    "INSERT INTO schema_migrations (version, name, checksum) "
                    "VALUES (%s, %s, %s) ON CONFLICT (version) DO NOTHING",
                    (1, "001_init.sql: partitioned accounts, msg_senders, nodes, testnet_transactions, ledger_events, sessions", checksum),
                )
            if hasattr(conn, "commit"):
                conn.commit()
        return self.schema_version()

    def schema_version(self) -> int:
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations")
                row = cur.fetchone()
                if row is None:
                    return 0
                val = row[0] if not isinstance(row, dict) else next(iter(row.values()))
                return int(val or 0)

    def ensure_monthly_partition(self, table: str, year: int, month: int) -> dict:
        if table not in PARTITIONED_TABLES:
            raise ValueError(f"unsupported partitioned table: {table!r}")
        year_i, month_i = int(year), int(month)
        if not (2020 <= year_i <= 2100) or not (1 <= month_i <= 12):
            raise ValueError(f"invalid partition year/month: {year_i}-{month_i:02d}")
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT encreaze_ensure_monthly_partition(%s, %s, %s)",
                    (table, year_i, month_i),
                )
                row = cur.fetchone()
            if hasattr(conn, "commit"):
                conn.commit()
        part_name = (
            row[0] if (row and not isinstance(row, dict)) else (next(iter(row.values())) if isinstance(row, dict) else f"{table}_y{year_i:04d}m{month_i:02d}")
        )
        return {"table": table, "partition": part_name, "year": year_i, "month": month_i}

    # ---- status -------------------------------------------------------------------------------
    def status(self) -> dict:
        counts: dict[str, int] = {}
        migrations: list[dict] = []
        pg_version = "PostgreSQL"
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT version()")
                vrow = cur.fetchone()
                if vrow:
                    pg_version = str(vrow[0] if not isinstance(vrow, dict) else next(iter(vrow.values()))).split(",")[0]
                for tbl in PG_TABLES:
                    # tbl is strictly from constant PG_TABLES whitelist
                    cur.execute(f"SELECT COUNT(*) FROM {tbl}")
                    crow = cur.fetchone()
                    counts[tbl] = int((crow[0] if not isinstance(crow, dict) else next(iter(crow.values()))) if crow else 0)
                cur.execute("SELECT version, name, applied_at, checksum FROM schema_migrations ORDER BY version")
                migrations = self._rows_to_dicts(cur, cur.fetchall())
        out = {
            "backend": "postgresql",
            "engine": pg_version,
            "driver": self._driver_name or "psycopg",
            "dsn": self.dsn_redacted,
            "pool": {"min_size": self.min_size, "max_size": self.max_size},
            "postgres_ready": True,
            "partitioning_supported": True,
            "external_sessions_supported": True,
            "migration_cli": "encreaze_app.migrate_db",
            "schema_version": self.schema_version(),
            "migrations": migrations,
            "tables": counts,
            "stores": "public addresses, encrypted wallet metadata, node telemetry, testnet transaction receipts, ledger events, and externalized sessions; never private keys",
        }
        out["zeropoint"] = zeropoint_suite_status(db_status=out)
        return out

    # ---- msg_senders --------------------------------------------------------------------------
    def upsert_sender(
        self,
        address: str,
        chain: str,
        account_id: str | None = None,
        verified: bool | None = None,
        metadata: dict | None = None,
        touch: bool = True,
    ) -> dict:
        if not address or not isinstance(address, str):
            raise ValueError("sender address required")
        t = now_iso()
        meta_str = json.dumps(metadata or {}, sort_keys=True)
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO msg_senders "
                    "(sender_address, chain, account_id, verified_signature, nonce, last_seen_at, created_at, metadata_json) "
                    "VALUES (%s, %s, %s, %s, 0, %s, %s, %s::jsonb) "
                    "ON CONFLICT (sender_address) DO UPDATE SET "
                    "chain = COALESCE(NULLIF(EXCLUDED.chain, ''), msg_senders.chain), "
                    "account_id = COALESCE(EXCLUDED.account_id, msg_senders.account_id), "
                    "verified_signature = CASE WHEN EXCLUDED.verified_signature THEN TRUE ELSE msg_senders.verified_signature END, "
                    "last_seen_at = CASE WHEN %s THEN EXCLUDED.last_seen_at ELSE msg_senders.last_seen_at END, "
                    "metadata_json = msg_senders.metadata_json || EXCLUDED.metadata_json "
                    "RETURNING *",
                    (address, chain, account_id, bool(verified), t, t, meta_str, bool(touch)),
                )
                row = self._row_to_dict(cur, cur.fetchone())
            if hasattr(conn, "commit"):
                conn.commit()
        return self._sender_row(row) if row else {}

    def bump_nonce(self, address: str) -> int:
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE msg_senders SET nonce = nonce + 1, last_seen_at = %s "
                    "WHERE sender_address = %s RETURNING nonce",
                    (now_iso(), address),
                )
                row = cur.fetchone()
            if hasattr(conn, "commit"):
                conn.commit()
        if row is None:
            return 0
        return int(row[0] if not isinstance(row, dict) else row.get("nonce", 0))

    def set_sender_nonce(self, address: str, nonce: int) -> int:
        n = max(0, int(nonce))
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE msg_senders SET nonce = GREATEST(nonce, %s) WHERE sender_address = %s RETURNING nonce",
                    (n, address),
                )
                row = cur.fetchone()
            if hasattr(conn, "commit"):
                conn.commit()
        if row is None:
            return 0
        return int(row[0] if not isinstance(row, dict) else row.get("nonce", 0))

    def sender(self, address: str) -> dict | None:
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM msg_senders WHERE sender_address = %s", (address,))
                row = self._row_to_dict(cur, cur.fetchone())
        return self._sender_row(row) if row else None

    @staticmethod
    def _sender_row(r: dict) -> dict:
        d = dict(r)
        d["verified_signature"] = bool(d.get("verified_signature"))
        raw_meta = d.pop("metadata_json", None)
        if isinstance(raw_meta, dict):
            d["metadata"] = raw_meta
        else:
            try:
                d["metadata"] = json.loads(raw_meta or "{}")
            except (TypeError, ValueError):
                d["metadata"] = {}
        return d

    def senders(
        self,
        account_id: str | None = None,
        address: str | None = None,
        chain: str | None = None,
        include_all: bool = False,
        limit: int = 500,
    ) -> list[dict]:
        sql = "SELECT * FROM msg_senders"
        args: list[Any] = []
        where: list[str] = []
        if not include_all:
            where.append("account_id = %s")
            args.append(account_id or "")
        elif account_id:
            where.append("account_id = %s")
            args.append(account_id)
        if address:
            where.append("lower(sender_address) = lower(%s)")
            args.append(address)
        if chain:
            where.append("chain = %s")
            args.append(chain)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at, sender_address LIMIT %s"
        args.append(max(1, min(int(limit), 5000)))
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, tuple(args))
                rows = self._rows_to_dicts(cur, cur.fetchall())
        return [self._sender_row(r) for r in rows]

    list_senders = senders

    # ---- nodes --------------------------------------------------------------------------------
    def upsert_node(
        self,
        node_id: str,
        chain: str,
        network: str,
        rpc_url: str,
        status: str,
        block_height=None,
        latency_ms=None,
        chain_id=None,
        last_error=None,
    ) -> dict:
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO nodes "
                    "(node_id, chain, network, rpc_url, status, block_height, latency_ms, chain_id, last_checked_at, last_error) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                    "ON CONFLICT (node_id) DO UPDATE SET "
                    "chain = EXCLUDED.chain, network = EXCLUDED.network, rpc_url = EXCLUDED.rpc_url, "
                    "status = EXCLUDED.status, block_height = EXCLUDED.block_height, latency_ms = EXCLUDED.latency_ms, "
                    "chain_id = EXCLUDED.chain_id, last_checked_at = EXCLUDED.last_checked_at, last_error = EXCLUDED.last_error "
                    "RETURNING *",
                    (
                        node_id,
                        chain,
                        network,
                        rpc_url,
                        status,
                        block_height,
                        latency_ms,
                        None if chain_id is None else str(chain_id),
                        now_iso(),
                        last_error,
                    ),
                )
                row = self._row_to_dict(cur, cur.fetchone())
            if hasattr(conn, "commit"):
                conn.commit()
        return row or {}

    def nodes(self) -> list[dict]:
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM nodes ORDER BY chain, node_id")
                return self._rows_to_dicts(cur, cur.fetchall())

    list_nodes = nodes

    # ---- testnet transactions -----------------------------------------------------------------
    def record_tx(self, rec: dict) -> dict:
        rec = dict(rec)
        rec.setdefault("created_at", now_iso())
        if not rec.get("account_id"):
            rec["account_id"] = DESK_ACCOUNT
        raw = rec.get("raw_receipt_json")
        if isinstance(raw, (dict, list)):
            raw = json.dumps(raw, sort_keys=True, default=str)
        amount = None if rec.get("amount") is None else str(rec["amount"])
        fee_paid = None if rec.get("fee_paid") is None else str(rec["fee_paid"])
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO testnet_transactions "
                    "(tx_id, account_id, chain, network, msg_sender, recipient, asset, amount, tx_hash, "
                    "explorer_url, status, fee_paid, block_or_slot, quote_id, kind, note, created_at, raw_receipt_json) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb) "
                    "ON CONFLICT (tx_id, created_at) DO UPDATE SET "
                    "status = EXCLUDED.status, tx_hash = COALESCE(EXCLUDED.tx_hash, testnet_transactions.tx_hash), "
                    "explorer_url = COALESCE(EXCLUDED.explorer_url, testnet_transactions.explorer_url), "
                    "fee_paid = COALESCE(EXCLUDED.fee_paid, testnet_transactions.fee_paid), "
                    "block_or_slot = COALESCE(EXCLUDED.block_or_slot, testnet_transactions.block_or_slot), "
                    "note = COALESCE(EXCLUDED.note, testnet_transactions.note), "
                    "raw_receipt_json = COALESCE(EXCLUDED.raw_receipt_json, testnet_transactions.raw_receipt_json) "
                    "RETURNING *",
                    (
                        rec.get("tx_id"),
                        rec.get("account_id"),
                        rec.get("chain"),
                        rec.get("network"),
                        rec.get("msg_sender"),
                        rec.get("recipient"),
                        rec.get("asset"),
                        amount,
                        rec.get("tx_hash"),
                        rec.get("explorer_url"),
                        rec.get("status"),
                        fee_paid,
                        rec.get("block_or_slot"),
                        rec.get("quote_id"),
                        rec.get("kind"),
                        rec.get("note"),
                        rec.get("created_at"),
                        raw,
                    ),
                )
                row = self._row_to_dict(cur, cur.fetchone())
            if hasattr(conn, "commit"):
                conn.commit()
        return self._tx_row(row) if row else {}

    record_transaction = record_tx

    @staticmethod
    def _tx_row(r: dict) -> dict:
        d = dict(r)
        raw = d.pop("raw_receipt_json", None)
        if isinstance(raw, (dict, list)):
            d["raw_receipt"] = raw
        else:
            try:
                d["raw_receipt"] = json.loads(raw) if raw else None
            except (TypeError, ValueError):
                d["raw_receipt"] = None
        return d

    def tx(self, tx_id: str) -> dict | None:
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM testnet_transactions WHERE tx_id = %s ORDER BY created_at DESC LIMIT 1", (tx_id,))
                row = self._row_to_dict(cur, cur.fetchone())
        return self._tx_row(row) if row else None

    def tx_by_hash(self, chain: str, tx_hash: str) -> dict | None:
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM testnet_transactions WHERE chain = %s AND tx_hash = %s ORDER BY created_at DESC LIMIT 1",
                    (chain, tx_hash),
                )
                row = self._row_to_dict(cur, cur.fetchone())
        return self._tx_row(row) if row else None

    def transactions(
        self,
        chain: str | None = None,
        msg_sender: str | None = None,
        status: str | None = None,
        limit: int = 200,
        account_id: str | None = None,
    ) -> list[dict]:
        """account_id=None returns every row (owner scope); otherwise strictly scoped to that account_id."""
        sql = "SELECT * FROM testnet_transactions"
        args: list[Any] = []
        where: list[str] = []
        for col, val in (("chain", chain), ("msg_sender", msg_sender), ("status", status), ("account_id", account_id)):
            if val:
                where.append(f"{col} = %s")
                args.append(val)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC, tx_id DESC LIMIT %s"
        args.append(max(1, min(int(limit), 1000)))
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, tuple(args))
                rows = self._rows_to_dicts(cur, cur.fetchall())
        return [self._tx_row(r) for r in rows]

    def confirmed_counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT chain, COUNT(*) FROM testnet_transactions "
                    "WHERE status = 'confirmed' AND tx_hash IS NOT NULL GROUP BY chain"
                )
                for r in cur.fetchall():
                    if isinstance(r, dict):
                        out[str(r["chain"])] = int(r["count"])
                    else:
                        out[str(r[0])] = int(r[1])
        return out

    # ---- ledger events / index ----------------------------------------------------------------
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
        ts = created_at or now_iso()
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO ledger_events "
                    "(event_id, account_id, msg_sender, ledger, seq, prev_hash, entry_hash, event_type, payload_json, created_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s) "
                    "ON CONFLICT (event_id, created_at) DO NOTHING",
                    (event_id, account_id, msg_sender, ledger, seq, prev_hash, entry_hash, event_type, payload_str, ts),
                )
                inserted = (cur.rowcount or 0) > 0
            if hasattr(conn, "commit"):
                conn.commit()
        return inserted

    def index_ledger_file(self, account_id: str, ledger: str, path: Path, msg_sender: str | None = None) -> int:
        if not path.exists():
            return 0
        n = 0
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            h = hashlib.sha256(line.encode("utf-8")).hexdigest()
            try:
                obj = json.loads(line)
            except ValueError:
                obj = {}
            ev_id = f"{account_id}:{ledger}:{h[:24]}"
            if self.upsert_ledger_index(
                event_id=ev_id,
                account_id=account_id,
                ledger=ledger,
                entry_hash=h,
                msg_sender=msg_sender,
                seq=obj.get("seq") if isinstance(obj.get("seq"), int) else None,
                prev_hash=obj.get("prev_hash"),
                event_type=str(obj.get("event") or obj.get("type") or "")[:60] or None,
                payload=obj if isinstance(obj, dict) else {"raw": line[:4000]},
                created_at=obj.get("ts") or now_iso(),
            ):
                n += 1
        return n

    def ledger_index(self, account_id: str | None = None, msg_sender: str | None = None, limit: int = 200) -> list[dict]:
        sql = (
            "SELECT event_id, account_id, msg_sender, ledger, seq, event_type AS event, "
            "created_at AS ts, entry_hash FROM ledger_events"
        )
        args: list[Any] = []
        where: list[str] = []
        if account_id:
            where.append("account_id = %s")
            args.append(account_id)
        if msg_sender:
            where.append("msg_sender = %s")
            args.append(msg_sender)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC, event_id DESC LIMIT %s"
        args.append(max(1, min(int(limit), 1000)))
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, tuple(args))
                return self._rows_to_dicts(cur, cur.fetchall())

    list_ledger_index = ledger_index

    # ---- externalized sessions ----------------------------------------------------------------
    def put_session(self, session_id_hash: str, account_id: str, email: str, expires_at: str) -> dict:
        if not session_id_hash or not account_id or not email:
            raise ValueError("session_id_hash, account_id, and email are required")
        t = now_iso()
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO sessions (session_id_hash, account_id, email, expires_at, created_at, last_seen_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s) "
                    "ON CONFLICT (session_id_hash) DO UPDATE SET "
                    "account_id = EXCLUDED.account_id, email = EXCLUDED.email, "
                    "expires_at = EXCLUDED.expires_at, last_seen_at = EXCLUDED.last_seen_at "
                    "RETURNING *",
                    (session_id_hash, account_id, email, expires_at, t, t),
                )
                row = self._row_to_dict(cur, cur.fetchone())
            if hasattr(conn, "commit"):
                conn.commit()
        return row or {}

    def get_session(self, session_id_hash: str) -> dict | None:
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT session_id_hash, account_id, email, expires_at, created_at, last_seen_at "
                    "FROM sessions WHERE session_id_hash = %s AND expires_at > NOW()",
                    (session_id_hash,),
                )
                return self._row_to_dict(cur, cur.fetchone())

    def delete_session(self, session_id_hash: str) -> bool:
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM sessions WHERE session_id_hash = %s", (session_id_hash,))
                deleted = (cur.rowcount or 0) > 0
            if hasattr(conn, "commit"):
                conn.commit()
        return deleted

    def delete_sessions_for_email(self, email: str) -> int:
        if not email:
            return 0
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM sessions WHERE lower(email) = lower(%s)", (email,))
                count = int(cur.rowcount or 0)
            if hasattr(conn, "commit"):
                conn.commit()
        return count

    def prune_expired_sessions(self) -> int:
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM sessions WHERE expires_at <= NOW()")
                count = int(cur.rowcount or 0)
            if hasattr(conn, "commit"):
                conn.commit()
        return count

    # ---- durable accounts (PBKDF2 hashes + AES-256-GCM envelopes only; never plaintext passwords/keys) ---
    @staticmethod
    def _account_row(r: dict | None) -> dict | None:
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
        for col in ("created_at", "updated_at", "pw_changed"):
            if isinstance(d.get(col), datetime):
                d[col] = d[col].isoformat(timespec="seconds")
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
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO accounts (account_id, email, password_hash, role, wallets_zpe, account_addresses, account_keys_zpe, pw_changed, created_at, updated_at) "
                    "VALUES (%s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s, %s, %s) "
                    "ON CONFLICT (account_id) DO UPDATE SET "
                    "email = EXCLUDED.email, password_hash = EXCLUDED.password_hash, role = EXCLUDED.role, "
                    "wallets_zpe = EXCLUDED.wallets_zpe, account_addresses = EXCLUDED.account_addresses, "
                    "account_keys_zpe = EXCLUDED.account_keys_zpe, pw_changed = COALESCE(EXCLUDED.pw_changed, accounts.pw_changed), "
                    "updated_at = EXCLUDED.updated_at "
                    "RETURNING *",
                    (account_id, email.strip().lower(), password_hash, role or "user", w_json, a_json, k_json, pw_changed, created, t),
                )
                row = self._row_to_dict(cur, cur.fetchone())
            if hasattr(conn, "commit"):
                conn.commit()
        return self._account_row(row) or {}

    def get_account_by_email(self, email: str) -> dict | None:
        if not email:
            return None
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM accounts WHERE lower(email) = lower(%s)", (email.strip(),))
                row = self._row_to_dict(cur, cur.fetchone())
        return self._account_row(row)

    def get_account_by_id(self, account_id: str) -> dict | None:
        if not account_id:
            return None
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM accounts WHERE account_id = %s", (account_id,))
                row = self._row_to_dict(cur, cur.fetchone())
        return self._account_row(row)

    def list_accounts(self, limit: int = 1000) -> list[dict]:
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM accounts ORDER BY created_at ASC, account_id ASC LIMIT %s", (max(1, min(int(limit), 5000)),))
                rows = self._rows_to_dicts(cur, cur.fetchall())
        return [r for r in (self._account_row(x) for x in rows) if r is not None]

    # ---- ipfs_snapshots (multi-tier IPFS + DB mirror) -----------------------------------------
    @staticmethod
    def _ipfs_row(r: dict, include_mirror: bool = False) -> dict:
        tiers = r.get("tiers_json")
        if isinstance(tiers, str):
            tiers = json.loads(tiers)
        out = {
            "cid": r["cid"],
            "snapshot_type": r["snapshot_type"],
            "account_id": r["account_id"],
            "encrypted": bool(r["encrypted"]),
            "sha256": r["sha256"],
            "size_bytes": int(r["size_bytes"]),
            "tiers": tiers or [],
            "has_mirror": bool(r.get("payload_mirror")),
            "created_at": str(r["created_at"]),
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
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO ipfs_snapshots "
                    "(cid, snapshot_type, account_id, encrypted, sha256, size_bytes, tiers_json, payload_mirror, created_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s) "
                    "ON CONFLICT (cid) DO UPDATE SET "
                    "snapshot_type = EXCLUDED.snapshot_type, account_id = EXCLUDED.account_id, "
                    "encrypted = EXCLUDED.encrypted, sha256 = EXCLUDED.sha256, size_bytes = EXCLUDED.size_bytes, "
                    "tiers_json = EXCLUDED.tiers_json, payload_mirror = EXCLUDED.payload_mirror, created_at = EXCLUDED.created_at "
                    "RETURNING *",
                    (cid, snapshot_type, account_id, bool(encrypted), sha256, int(size_bytes), tiers_json, payload_mirror, ts),
                )
                row = self._row_to_dict(cur, cur.fetchone())
            if hasattr(conn, "commit"):
                conn.commit()
        return self._ipfs_row(row, include_mirror=False) if row else {}

    def get_ipfs_snapshot(self, cid: str, account_id: str | None = None) -> dict | None:
        with self._connection() as conn:
            with conn.cursor() as cur:
                if account_id is not None:
                    cur.execute("SELECT * FROM ipfs_snapshots WHERE cid = %s AND account_id = %s", (cid, account_id))
                else:
                    cur.execute("SELECT * FROM ipfs_snapshots WHERE cid = %s", (cid,))
                row = self._row_to_dict(cur, cur.fetchone())
        return self._ipfs_row(row, include_mirror=True) if row else None

    def list_ipfs_snapshots(
        self,
        account_id: str | None = None,
        snapshot_type: str | None = None,
        limit: int = 100,
    ) -> list[dict]:
        sql = "SELECT * FROM ipfs_snapshots"
        where, args = [], []
        if account_id is not None:
            where.append("account_id = %s")
            args.append(account_id)
        if snapshot_type:
            where.append("snapshot_type = %s")
            args.append(snapshot_type)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC, cid DESC LIMIT %s"
        args.append(max(1, min(int(limit), 500)))
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, tuple(args))
                rows = self._rows_to_dicts(cur, cur.fetchall())
        return [self._ipfs_row(r, include_mirror=False) for r in rows]



def validate_ddl(sql: str | None = None) -> dict:
    """Static structural validator for migrations/postgres/001_init.sql."""
    text = sql if sql is not None else INIT_SQL_PATH.read_text(encoding="utf-8")
    required_tables = [
        "schema_migrations",
        "accounts",
        "msg_senders",
        "nodes",
        "testnet_transactions",
        "ledger_events",
        "sessions",
    ]
    found_tables = [t for t in required_tables if re.search(rf"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+{t}\b", text, re.I)]
    # t263u: v3 multi-tier IPFS + DB mirror table (reported; required for a staging-ready schema)
    if re.search(r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+ipfs_snapshots\b", text, re.I):
        found_tables.append("ipfs_snapshots")
    partitioned = [
        t for t in ("testnet_transactions", "ledger_events")
        if re.search(rf"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+{t}\b.*?PARTITION\s+BY\s+RANGE\s*\(\s*created_at\s*\)", text, re.I | re.S)
    ]
    default_parts = [
        t for t in ("testnet_transactions", "ledger_events")
        if re.search(rf"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+{t}_default\s+PARTITION\s+OF\s+{t}\s+DEFAULT", text, re.I)
    ]
    has_helper = bool(re.search(r"CREATE\s+OR\s+REPLACE\s+FUNCTION\s+encreaze_ensure_monthly_partition\s*\(", text, re.I))
    return {
        "ok": set(required_tables) <= set(found_tables) and "ipfs_snapshots" in found_tables and len(partitioned) == 2 and len(default_parts) == 2 and has_helper,
        "checksum": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "tables": found_tables,
        "missing_tables": [t for t in required_tables + ["ipfs_snapshots"] if t not in found_tables],
        "partitioned_tables": partitioned,
        "default_partitions": default_parts,
        "monthly_partition_helper": has_helper,
    }
