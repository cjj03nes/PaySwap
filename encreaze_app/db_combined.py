"""Combined 3-tier database backend for ENCREAZE:
  1. PostgreSQL (PostgresDB)  — Durable primary store (accounts, sessions, msg_senders, nodes,
                                 testnet_transactions, ledger_events, ipfs_snapshots). Survives Render redeploys.
  2. SQLite WAL (Database)    — Local transactional WAL mirror (mode 0600) and read fallback.
  3. IPFS (IpfsDatabase)      — Off-box AES-256-GCM encrypted (zeropointEncryption), secret-guarded
                                 content-addressed snapshots of msg_senders, nodes, and sanitized
                                 non-secret public account summaries (Kubo RPC + Pinata / remote PSA).

Configuration (zero secrets in repo):
  - ENCREAZE_DATABASE_MODE=combined
  - ENCREAZE_DATABASE_URL=postgresql://...  (or ENCREAZE_POSTGRES_URL)
  - ENCREAZE_IPFS_DATABASE_URL=ipfs://pinata/encreaze  (or ipfs://local/encreaze)
  - ENCREAZE_SQLITE_MIRROR_PATH=data/encreaze.db  (optional)
  - ENCREAZE_ZPE_KEY=<base64url 32-byte key>  (ensures AES-256-GCM key survives container restarts)
"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from . import config as C
from .db import DEFAULT_DB, Database
from .db_ipfs import IpfsDatabase
from .db_pg import PostgresDB
from .zeropoint import zeropoint_suite_status


def _sanitize_account_summary(row: dict) -> dict:
    """Return strictly non-secret public account metadata safe for encrypted IPFS backup.
    NEVER includes email, password_hash, wallets_zpe, account_keys_zpe, or any secret/credential."""
    addrs = row.get("account_addresses") or {}
    chains = addrs.get("chains") if isinstance(addrs, dict) else {}
    return {
        "account_id": str(row.get("account_id") or ""),
        "role": str(row.get("role") or "user"),
        "created_at": str(row.get("created_at") or ""),
        "public_chains": {str(k): str(v) for k, v in (chains or {}).items() if isinstance(v, str)},
    }


class CombinedDatabase:
    """Coordinates PostgreSQL (durable primary) + SQLite WAL (local mirror) + IPFS (off-box encrypted)."""

    def __init__(
        self,
        *,
        postgres_dsn: str,
        sqlite_path: Path | str | None = None,
        ipfs_url: str = "ipfs://local/encreaze",
        key_dir: Path | str | None = None,
        pg_pool: Any = None,
        timeout: float = 4.0,
    ):
        self._lock = threading.RLock()
        self.key_dir = Path(key_dir) if key_dir is not None else (C.ROOT / "accounts")
        self.pg = PostgresDB(postgres_dsn, pool=pg_pool)
        self.sqlite = Database(sqlite_path or DEFAULT_DB)
        self.path = self.sqlite.path
        self.ipfs_url = ipfs_url

        # Hydrate empty SQLite mirror from durable Postgres on cold start (e.g., Render restart)
        self._hydrate_sqlite_from_pg()

        self.ipfs_db = IpfsDatabase(
            ipfs_url,
            mirror_db=self.sqlite,
            key_dir=self.key_dir,
            timeout=timeout,
            safe_accounts_provider=self._safe_account_summaries,
        )
        # Point IpfsStore at self so ipfs_snapshots are durably stored in BOTH Postgres and SQLite
        self.ipfs_store = self.ipfs_db.ipfs_store
        self.ipfs_store.db = self

    def close(self) -> None:
        try:
            self.pg.close()
        except Exception:  # noqa: BLE001
            pass

    # ---- Hydration & safe IPFS summaries ------------------------------------------------------
    def _safe_account_summaries(self) -> list[dict]:
        try:
            rows = self.pg.list_accounts(limit=2000)
        except Exception:  # noqa: BLE001
            rows = self.sqlite.list_accounts(limit=2000)
        return [_sanitize_account_summary(r) for r in rows if r.get("account_id")]

    def _hydrate_sqlite_from_pg(self) -> dict[str, int]:
        """Mirror existing durable Postgres records into a fresh local SQLite WAL mirror."""
        hydrated = {"accounts": 0, "msg_senders": 0, "nodes": 0, "ipfs_snapshots": 0}
        try:
            if not self.sqlite.list_accounts(limit=1):
                for a in self.pg.list_accounts(limit=2000):
                    self.sqlite.upsert_account(
                        account_id=a["account_id"],
                        email=a["email"],
                        password_hash=a["password_hash"],
                        role=a.get("role") or "user",
                        wallets_zpe=a.get("wallets_zpe"),
                        account_addresses=a.get("account_addresses"),
                        account_keys_zpe=a.get("account_keys_zpe"),
                        created_at=a.get("created_at"),
                        pw_changed=a.get("pw_changed"),
                    )
                    hydrated["accounts"] += 1
            if not self.sqlite.senders(include_all=True, limit=1):
                for s in self.pg.senders(include_all=True, limit=2000):
                    self.sqlite.upsert_sender(
                        address=s["sender_address"],
                        chain=s["chain"],
                        account_id=s.get("account_id"),
                        verified=s.get("verified_signature"),
                        metadata=s.get("metadata"),
                        touch=False,
                    )
                    if isinstance(s.get("nonce"), int) and s["nonce"] > 0:
                        self.sqlite.set_sender_nonce(s["sender_address"], int(s["nonce"]))
                    hydrated["msg_senders"] += 1
            if not self.sqlite.nodes():
                for n in self.pg.nodes():
                    self.sqlite.upsert_node(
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
                    hydrated["nodes"] += 1
            if not self.sqlite.list_ipfs_snapshots(limit=1):
                for snap in self.pg.list_ipfs_snapshots(limit=200):
                    full = self.pg.get_ipfs_snapshot(snap["cid"])
                    if full:
                        self.sqlite.record_ipfs_snapshot(
                            cid=full["cid"],
                            snapshot_type=full["snapshot_type"],
                            account_id=full["account_id"],
                            encrypted=bool(full.get("encrypted")),
                            sha256=full["sha256"],
                            size_bytes=int(full["size_bytes"]),
                            tiers=full.get("tiers") or [],
                            payload_mirror=full.get("payload_mirror") or "",
                            created_at=full.get("created_at"),
                        )
                        hydrated["ipfs_snapshots"] += 1
        except Exception:  # noqa: BLE001
            pass
        return hydrated

    # ---- Status & schema ----------------------------------------------------------------------
    @property
    def head_cid(self) -> str | None:
        return self.ipfs_db.head_cid

    def schema_version(self) -> int:
        return self.pg.schema_version()

    def migrate(self) -> int:
        v = self.pg.migrate()
        self.sqlite.migrate()
        return v

    def ensure_monthly_partition(self, table: str, year: int, month: int) -> dict:
        return self.pg.ensure_monthly_partition(table, year, month)

    def status(self) -> dict:
        pg_st = self.pg.status()
        sq_st = self.sqlite.status()
        ip_st = self.ipfs_db.status()
        out = {
            **pg_st,
            "backend": "combined",
            "engine": "PostgreSQL + SQLite WAL + IPFS",
            "durable_primary": "postgresql",
            "local_mirror": "sqlite_wal",
            "offbox_store": "ipfs",
            "storage_tiers": {
                "postgres": True,
                "sqlite": True,
                "ipfs": True,
            },
            "postgres": {
                "dsn_redacted": pg_st.get("dsn") or self.pg.dsn_redacted,
                "driver": pg_st.get("driver"),
                "schema_version": pg_st.get("schema_version"),
                "tables": pg_st.get("tables"),
                "partitioning_supported": True,
            },
            "sqlite_mirror": {
                "file": sq_st.get("file"),
                "journal_mode": sq_st.get("journal_mode"),
                "file_mode": sq_st.get("file_mode"),
                "tables": sq_st.get("tables"),
            },
            "ipfs_db": {
                "mode": ip_st.get("ipfs_mode"),
                "namespace": ip_st.get("ipfs_namespace"),
                "head_cid": ip_st.get("head_cid"),
                "ipfs_pinned": ip_st.get("ipfs_pinned"),
                "ipfs_encrypted": True,
                "tiers": ip_st.get("ipfs_tiers"),
            },
            "head_cid": ip_st.get("head_cid"),
            "ipfs_pinned": ip_st.get("ipfs_pinned"),
            "ipfs_encrypted": True,
        }
        out["zeropoint"] = zeropoint_suite_status(db_status=out)
        return out

    # ---- Accounts (Postgres primary -> SQLite mirror -> safe non-secret summary to IPFS) ------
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
        flush_ipfs: bool = True,
    ) -> dict:
        with self._lock:
            row = self.pg.upsert_account(
                account_id=account_id,
                email=email,
                password_hash=password_hash,
                role=role,
                wallets_zpe=wallets_zpe,
                account_addresses=account_addresses,
                account_keys_zpe=account_keys_zpe,
                created_at=created_at,
                pw_changed=pw_changed,
            )
            self.sqlite.upsert_account(
                account_id=account_id,
                email=email,
                password_hash=password_hash,
                role=role,
                wallets_zpe=wallets_zpe,
                account_addresses=account_addresses,
                account_keys_zpe=account_keys_zpe,
                created_at=row.get("created_at") or created_at,
                pw_changed=pw_changed,
            )
            if flush_ipfs:
                try:
                    self.ipfs_db.flush_to_ipfs()
                except Exception:  # noqa: BLE001
                    pass
            return row

    def get_account_by_email(self, email: str) -> dict | None:
        return self.pg.get_account_by_email(email)

    def get_account_by_id(self, account_id: str) -> dict | None:
        return self.pg.get_account_by_id(account_id)

    def list_accounts(self, limit: int = 1000) -> list[dict]:
        return self.pg.list_accounts(limit=limit)

    # ---- Sessions (Postgres primary -> SQLite mirror; never uploaded to IPFS) -----------------
    def put_session(self, session_id_hash: str, account_id: str, email: str, expires_at: str) -> dict:
        with self._lock:
            row = self.pg.put_session(session_id_hash, account_id, email, expires_at)
            try:
                self.sqlite.put_session(session_id_hash, account_id, email, expires_at)
            except Exception:  # noqa: BLE001
                pass
            return row

    def get_session(self, session_id_hash: str) -> dict | None:
        return self.pg.get_session(session_id_hash)

    def delete_session(self, session_id_hash: str) -> bool:
        with self._lock:
            ok = self.pg.delete_session(session_id_hash)
            try:
                self.sqlite.delete_session(session_id_hash)
            except Exception:  # noqa: BLE001
                pass
            return ok

    def delete_sessions_for_email(self, email: str) -> int:
        with self._lock:
            n = self.pg.delete_sessions_for_email(email)
            try:
                self.sqlite.delete_sessions_for_email(email)
            except Exception:  # noqa: BLE001
                pass
            return n

    def prune_expired_sessions(self) -> int:
        with self._lock:
            n = self.pg.prune_expired_sessions()
            try:
                self.sqlite.prune_expired_sessions()
            except Exception:  # noqa: BLE001
                pass
            return n

    # ---- msg_senders (Postgres primary -> SQLite mirror -> encrypted IPFS pin) ----------------
    def upsert_sender(
        self,
        address: str,
        chain: str,
        account_id: str | None = None,
        verified: bool | None = None,
        metadata: dict | None = None,
        touch: bool = True,
    ) -> dict:
        with self._lock:
            row = self.pg.upsert_sender(
                address, chain, account_id=account_id, verified=verified, metadata=metadata, touch=touch
            )
            self.sqlite.upsert_sender(
                address, chain, account_id=account_id, verified=verified, metadata=metadata, touch=touch
            )
            pin = self.ipfs_db.flush_to_ipfs()
            return {**row, "ipfs_cid": pin["cid"], "ipfs_pinned": pin["ipfs_pinned"]}

    def bump_nonce(self, address: str) -> int:
        with self._lock:
            n = self.pg.bump_nonce(address)
            self.sqlite.set_sender_nonce(address, n)
            self.ipfs_db.flush_to_ipfs()
            return n

    def set_sender_nonce(self, address: str, nonce: int) -> int:
        with self._lock:
            n = self.pg.set_sender_nonce(address, nonce)
            self.sqlite.set_sender_nonce(address, n)
            return n

    def sender(self, address: str) -> dict | None:
        try:
            return self.pg.sender(address)
        except Exception:  # noqa: BLE001
            return self.sqlite.sender(address)

    def senders(
        self,
        account_id: str | None = None,
        address: str | None = None,
        chain: str | None = None,
        include_all: bool = False,
        limit: int = 500,
    ) -> list[dict]:
        try:
            return self.pg.senders(
                account_id=account_id, address=address, chain=chain, include_all=include_all, limit=limit
            )
        except Exception:  # noqa: BLE001
            return self.sqlite.senders(
                account_id=account_id, address=address, chain=chain, include_all=include_all, limit=limit
            )

    # ---- nodes (Postgres primary -> SQLite mirror -> encrypted IPFS pin) ----------------------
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
        with self._lock:
            row = self.pg.upsert_node(
                node_id, chain, network, rpc_url, status,
                block_height=block_height, latency_ms=latency_ms, chain_id=chain_id, last_error=last_error,
            )
            self.sqlite.upsert_node(
                node_id, chain, network, rpc_url, status,
                block_height=block_height, latency_ms=latency_ms, chain_id=chain_id, last_error=last_error,
            )
            pin = self.ipfs_db.flush_to_ipfs()
            return {**row, "ipfs_cid": pin["cid"], "ipfs_pinned": pin["ipfs_pinned"]}

    def nodes(self) -> list[dict]:
        try:
            return self.pg.nodes()
        except Exception:  # noqa: BLE001
            return self.sqlite.nodes()

    # ---- testnet_transactions & ledger_events (Postgres primary -> SQLite mirror) -------------
    def record_transaction(self, **kw) -> dict:
        with self._lock:
            row = self.pg.record_transaction(**kw)
            try:
                self.sqlite.record_transaction(**kw)
            except Exception:  # noqa: BLE001
                pass
            return row

    def transactions(self, **kw) -> list[dict]:
        try:
            return self.pg.transactions(**kw)
        except Exception:  # noqa: BLE001
            return self.sqlite.transactions(**kw)

    def upsert_ledger_index(self, **kw) -> bool:
        with self._lock:
            ok = self.pg.upsert_ledger_index(**kw)
            try:
                self.sqlite.upsert_ledger_index(**kw)
            except Exception:  # noqa: BLE001
                pass
            return ok

    def index_ledger_file(self, account_id: str, ledger: str, path: Path, msg_sender: str | None = None) -> int:
        with self._lock:
            n = self.pg.index_ledger_file(account_id, ledger, path, msg_sender=msg_sender)
            try:
                self.sqlite.index_ledger_file(account_id, ledger, path, msg_sender=msg_sender)
            except Exception:  # noqa: BLE001
                pass
            return n

    def ledger_index(self, account_id: str | None = None, msg_sender: str | None = None, limit: int = 200) -> list[dict]:
        try:
            return self.pg.ledger_index(account_id=account_id, msg_sender=msg_sender, limit=limit)
        except Exception:  # noqa: BLE001
            return self.sqlite.ledger_index(account_id=account_id, msg_sender=msg_sender, limit=limit)

    list_ledger_index = ledger_index

    # ---- ipfs_snapshots (Postgres primary + SQLite mirror) ------------------------------------
    def record_ipfs_snapshot(self, **kw) -> dict:
        with self._lock:
            row = self.pg.record_ipfs_snapshot(**kw)
            try:
                self.sqlite.record_ipfs_snapshot(**kw)
            except Exception:  # noqa: BLE001
                pass
            return row

    def get_ipfs_snapshot(self, cid: str, account_id: str | None = None) -> dict | None:
        row = self.pg.get_ipfs_snapshot(cid, account_id=account_id)
        if row is not None:
            return row
        return self.sqlite.get_ipfs_snapshot(cid, account_id=account_id)

    def list_ipfs_snapshots(
        self,
        account_id: str | None = None,
        snapshot_type: str | None = None,
        limit: int = 100,
    ) -> list[dict]:
        try:
            return self.pg.list_ipfs_snapshots(account_id=account_id, snapshot_type=snapshot_type, limit=limit)
        except Exception:  # noqa: BLE001
            return self.sqlite.list_ipfs_snapshots(account_id=account_id, snapshot_type=snapshot_type, limit=limit)

    # ---- IPFS state sync & cold-start hydration -----------------------------------------------
    def flush_to_ipfs(self) -> dict[str, Any]:
        return self.ipfs_db.flush_to_ipfs()

    def load_from_ipfs(self, cid: str | None = None, *, hydrate_mirror: bool = True) -> dict[str, Any]:
        res = self.ipfs_db.load_from_ipfs(cid, hydrate_mirror=hydrate_mirror)
        if hydrate_mirror:
            with self._lock:
                for s in res.get("msg_senders") or []:
                    addr = (s.get("sender_address") or s.get("msg_sender") or s.get("address")) if isinstance(s, dict) else None
                    ver = s.get("verified_signature") if (isinstance(s, dict) and "verified_signature" in s) else (s.get("verified") if isinstance(s, dict) else None)
                    if isinstance(s, dict) and addr and s.get("chain"):
                        self.pg.upsert_sender(
                            address=str(addr),
                            chain=str(s["chain"]),
                            account_id=s.get("account_id"),
                            verified=bool(ver) if ver is not None else None,
                            metadata=s.get("metadata") if isinstance(s.get("metadata"), dict) else None,
                            touch=False,
                        )
                        if isinstance(s.get("nonce"), int) and s["nonce"] > 0:
                            self.pg.set_sender_nonce(str(addr), int(s["nonce"]))
                for n in res.get("nodes") or []:
                    if isinstance(n, dict) and n.get("node_id") and n.get("chain"):
                        self.pg.upsert_node(
                            node_id=str(n["node_id"]),
                            chain=str(n["chain"]),
                            network=str(n.get("network") or "mainnet"),
                            rpc_url=str(n.get("rpc_url") or ""),
                            status=str(n.get("status") or "unknown"),
                            block_height=n.get("block_height"),
                            latency_ms=n.get("latency_ms"),
                            chain_id=n.get("chain_id"),
                            last_error=n.get("last_error"),
                        )
        return res


__all__ = ["CombinedDatabase"]
