"""IPFS database backend for ENCREAZE (ENCREAZE_DATABASE_URL=ipfs://...).

Restores IPFS as a selectable database URL for ENCREAZE's msg.sender / node database:
  - Supported URL schemes:
      * ipfs://                      (default local Kubo RPC + configured off-box Pinata / remote tiers)
      * ipfs://local | ipfs://kubo   (explicit local Kubo RPC + configured remote tiers)
      * ipfs://127.0.0.1:5001[/ns]   (explicit loopback Kubo RPC + optional namespace)
      * ipfs://pinata[/ns]           (Pinata off-box IPFS tier via ENCREAZE_PINATA_JWT, no local Kubo required)
      * ipfs+http://127.0.0.1:5001   (explicit loopback HTTP Kubo RPC)
      * ipfs+https://host[:port]     (explicit public HTTPS IPFS RPC, SSRF-validated)
  - Storage model:
      * Every msg.sender / node write persists to the local SQLite WAL transactional mirror (mode 0600)
        AND immediately pins an AES-256-GCM encrypted (zeropointEncryption), secret-guarded state document
        to all healthy configured IPFS tiers (Kubo RPC, Pinata, remote PSA) via IpfsStore, updating the
        real content-addressed head CID.
      * Reads (load_from_ipfs / senders / sender / nodes) can read directly from IPFS by CID (Kubo RPC ->
        HTTP Gateway -> DB mirror failover with SHA-256 verification and AES-256-GCM decryption) and
        automatically hydrate an empty local mirror from the latest head CID.
      * Never fabricates CIDs, hashes, or balances; never logs or returns secrets.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import threading
import urllib.parse
from pathlib import Path
from typing import Any

from . import config as C
from .ipfs_store import DEFAULT_KUBO_GATEWAY, DEFAULT_KUBO_RPC, IpfsError, IpfsStore, VALID_CID_RE

IPFS_DB_SCHEMES = ("ipfs", "ipfs+http", "ipfs+https")
_SAFE_NS_RE = re.compile(r"^[a-zA-Z0-9._-]{1,64}$")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def is_ipfs_url(url: str | None) -> bool:
    raw = str(url or "").strip().lower()
    return any(raw.startswith(s + "://") for s in IPFS_DB_SCHEMES)


def _is_non_public_ip(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def parse_ipfs_database_url(url: str) -> dict[str, Any]:
    """Parse and SSRF-validate an ipfs://, ipfs+http://, or ipfs+https:// database URL."""
    raw = str(url or "").strip()
    if not is_ipfs_url(raw):
        raise ValueError("ENCREAZE_DATABASE_URL is not an ipfs:// URL")
    u = urllib.parse.urlparse(raw)
    scheme = u.scheme.lower()
    if u.username or u.password:
        raise ValueError("IPFS database URL must not embed credentials")

    host = (u.hostname or "").strip().lower()
    port = u.port
    path_parts = [p for p in (u.path or "").split("/") if p]
    namespace = path_parts[0] if path_parts else "encreaze"
    if not _SAFE_NS_RE.fullmatch(namespace):
        raise ValueError("IPFS database URL namespace contains invalid characters")

    qs = urllib.parse.parse_qs(u.query or "")
    head_cid = (qs.get("head") or qs.get("cid") or [""])[0].strip() or None
    if head_cid is not None and not VALID_CID_RE.fullmatch(head_cid):
        raise ValueError("IPFS database URL head CID is invalid")

    mode = "kubo"
    rpc_urls: list[str] | None = None

    if scheme == "ipfs":
        if host in ("", "local", "kubo", "default"):
            mode = "kubo"
            rpc_urls = None  # use IpfsStore env / default 127.0.0.1:5001
        elif host == "pinata":
            mode = "pinata"
            rpc_urls = []  # skip local Kubo; use Pinata off-box tier
        elif host in _LOOPBACK_HOSTS:
            mode = "kubo"
            p = port or 5001
            h_fmt = f"[{host}]" if ":" in host else host
            rpc_urls = [f"http://{h_fmt}:{p}"]
        else:
            raise ValueError(
                f"ipfs:// host {host!r} is not allowed; use ipfs://local, ipfs://pinata, "
                "ipfs://127.0.0.1:5001, or ipfs+https://<public-host>"
            )
    elif scheme == "ipfs+http":
        if host not in _LOOPBACK_HOSTS:
            raise ValueError("ipfs+http:// is restricted to loopback hosts (127.0.0.1, localhost, ::1)")
        p = port or 5001
        h_fmt = f"[{host}]" if ":" in host else host
        rpc_urls = [f"http://{h_fmt}:{p}"]
    elif scheme == "ipfs+https":
        if not host or host in _LOOPBACK_HOSTS or host in ("ip6-localhost", "metadata.google.internal") or host.endswith(".local") or host.endswith(".internal"):
            raise ValueError(f"ipfs+https:// host {host!r} is forbidden (SSRF guard)")
        if _is_non_public_ip(host):
            raise ValueError(f"ipfs+https:// non-public IP {host!r} is forbidden (SSRF guard)")
        p_str = f":{port}" if port else ""
        rpc_urls = [f"https://{host}{p_str}"]

    return {
        "url": raw,
        "scheme": scheme,
        "mode": mode,
        "host": host or "local",
        "port": port,
        "namespace": namespace,
        "rpc_urls": rpc_urls,
        "head_cid": head_cid,
    }


class IpfsDatabase:
    """IPFS-backed msg.sender & node database with encrypted content-addressed persistence
    and a local SQLite WAL transactional mirror (zero single point of failure)."""

    def __init__(
        self,
        database_url: str,
        *,
        mirror_path: Path | str | None = None,
        mirror_db: Any = None,
        key_dir: Path | str | None = None,
        gateway_urls: list[str] | None = None,
        timeout: float = 4.0,
        safe_accounts_provider: Any = None,
    ):
        from .db import DEFAULT_DB, Database

        self.parsed = parse_ipfs_database_url(database_url)
        self.database_url = self.parsed["url"]
        self.namespace = self.parsed["namespace"]
        self.mode = self.parsed["mode"]
        self.mirror = mirror_db if mirror_db is not None else Database(mirror_path or DEFAULT_DB)
        self._safe_accounts_provider = safe_accounts_provider
        self.path = self.mirror.path
        self.key_dir = Path(key_dir) if key_dir is not None else (C.ROOT / "accounts")

        gw_urls = gateway_urls
        if gw_urls is None and self.mode == "pinata":
            gw_urls = []
        self.ipfs_store = IpfsStore(
            self.mirror,
            key_dir=self.key_dir,
            rpc_urls=self.parsed["rpc_urls"],
            gateway_urls=gw_urls,
            timeout=timeout,
        )
        self._head_path = self.mirror.path.parent / f".ipfs_db_head_{self.namespace}.json"
        self._sync_lock = threading.Lock()
        self._head_cid: str | None = self.parsed["head_cid"] or self._read_head_file()
        self._last_pin: dict[str, Any] | None = None
        self._hydrated = False

        if self._head_cid:
            # If the local mirror has no senders/nodes yet, hydrate from IPFS immediately
            if not self.mirror.senders(include_all=True) and not self.mirror.nodes():
                try:
                    self.load_from_ipfs(self._head_cid, hydrate_mirror=True)
                except Exception:  # noqa: BLE001
                    pass

    # ---- Head pointer management (0600, contains CID metadata only, never secrets) -----------
    @property
    def head_cid(self) -> str | None:
        return self._head_cid

    def _read_head_file(self) -> str | None:
        try:
            if self._head_path.is_file():
                d = json.loads(self._head_path.read_text(encoding="utf-8"))
                cid = str(d.get("head_cid") or "").strip()
                if cid and VALID_CID_RE.fullmatch(cid):
                    return cid
        except Exception:  # noqa: BLE001
            pass
        # Fallback: latest ipfs_db_state snapshot recorded in mirror
        try:
            snaps = self.mirror.list_ipfs_snapshots(snapshot_type="ipfs_db_state", limit=1)
            if snaps and snaps[0].get("cid"):
                return str(snaps[0]["cid"])
        except Exception:  # noqa: BLE001
            pass
        return None

    def _write_head_file(self, cid: str, sha256: str, ipfs_pinned: bool) -> None:
        self._head_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._head_path.with_suffix(".tmp")
        payload = json.dumps(
            {
                "namespace": self.namespace,
                "head_cid": cid,
                "sha256": sha256,
                "ipfs_pinned": bool(ipfs_pinned),
                "mode": self.mode,
            },
            indent=2,
            sort_keys=True,
        )
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
        os.replace(tmp, self._head_path)
        try:
            os.chmod(self._head_path, 0o600)
        except OSError:
            pass

    # ---- Core IPFS read/write state sync -----------------------------------------------------
    def _build_state_doc(self) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "schema": "encreaze.ipfs_db.v1",
            "namespace": self.namespace,
            "prev_cid": self._head_cid,
            "msg_senders": self.mirror.senders(include_all=True, limit=5000),
            "nodes": self.mirror.nodes(),
        }
        if callable(self._safe_accounts_provider):
            summaries = self._safe_accounts_provider()
            if summaries:
                doc["account_summaries"] = summaries
        return doc

    def flush_to_ipfs(self) -> dict[str, Any]:
        """Encrypt (AES-256-GCM) and pin the current msg.sender + node database state to IPFS."""
        with self._sync_lock:
            doc = self._build_state_doc()
            res = self.ipfs_store.pin_snapshot(
                doc,
                snapshot_type="ipfs_db_state",
                account_id="owner",
                encrypt=True,
            )
            self._head_cid = str(res["cid"])
            self._last_pin = res
            self._write_head_file(self._head_cid, str(res["sha256"]), bool(res.get("ipfs_pinned")))
            return res

    def load_from_ipfs(self, cid: str | None = None, *, hydrate_mirror: bool = True) -> dict[str, Any]:
        """Fetch and decrypt the msg.sender + node database state directly from IPFS by CID.
        Verifies SHA-256 across tiers (Kubo RPC -> Gateway -> DB mirror) and optionally hydrates the mirror."""
        target_cid = (cid or self._head_cid or self._read_head_file() or "").strip()
        if not target_cid:
            raise IpfsError(404, "NO_HEAD_CID", "no IPFS database head CID recorded yet")
        rec = self.ipfs_store.retrieve_encrypted_db_state(target_cid)
        payload = rec.get("payload")
        if not isinstance(payload, dict) or payload.get("schema") != "encreaze.ipfs_db.v1":
            raise IpfsError(502, "INVALID_IPFS_DB_STATE", "retrieved IPFS object is not an encreaze.ipfs_db.v1 state")

        senders = payload.get("msg_senders") or []
        nodes = payload.get("nodes") or []
        if hydrate_mirror:
            with self._sync_lock:
                for s in senders:
                    addr = (s.get("sender_address") or s.get("msg_sender") or s.get("address")) if isinstance(s, dict) else None
                    ver = s.get("verified_signature") if (isinstance(s, dict) and "verified_signature" in s) else (s.get("verified") if isinstance(s, dict) else None)
                    if isinstance(s, dict) and addr and s.get("chain"):
                        self.mirror.upsert_sender(
                            address=str(addr),
                            chain=str(s["chain"]),
                            account_id=s.get("account_id"),
                            verified=bool(ver) if ver is not None else None,
                            metadata=s.get("metadata") if isinstance(s.get("metadata"), dict) else None,
                            touch=False,
                        )
                        if isinstance(s.get("nonce"), int) and s["nonce"] > 0 and hasattr(self.mirror, "set_sender_nonce"):
                            self.mirror.set_sender_nonce(str(addr), int(s["nonce"]))
                for n in nodes:
                    if isinstance(n, dict) and n.get("node_id") and n.get("chain"):
                        self.mirror.upsert_node(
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
                self._head_cid = target_cid
                self._hydrated = True
        return {
            "cid": target_cid,
            "source_tier": rec.get("served_by"),
            "sha256": rec.get("sha256"),
            "encrypted": rec.get("encrypted"),
            "namespace": payload.get("namespace"),
            "prev_cid": payload.get("prev_cid"),
            "msg_senders_count": len(senders),
            "nodes_count": len(nodes),
            "msg_senders": senders,
            "nodes": nodes,
        }

    # ---- Database interface (msg_senders & nodes backed by IPFS + mirror) --------------------
    @property
    def conn(self):
        return self.mirror.conn

    @property
    def write_lock(self):
        return self.mirror.write_lock

    def schema_version(self) -> int:
        return self.mirror.schema_version()

    def migrate(self) -> int:
        return self.mirror.migrate()

    def status(self) -> dict:
        base = self.mirror.status()
        pin = self._last_pin or {}
        return {
            **base,
            "engine": "ipfs",
            "mirror_engine": base.get("engine", "sqlite"),
            "database_url_scheme": self.parsed["scheme"],
            "ipfs_mode": self.mode,
            "ipfs_namespace": self.namespace,
            "head_cid": self._head_cid,
            "ipfs_pinned": bool(pin.get("ipfs_pinned")) if pin else bool(self._head_cid and not str(self._head_cid).startswith("local-sha256-")),
            "ipfs_encrypted": True,
            "ipfs_tiers": pin.get("tiers") or [],
            "default_kubo_rpc": DEFAULT_KUBO_RPC,
            "default_kubo_gateway": DEFAULT_KUBO_GATEWAY,
        }

    def upsert_sender(
        self,
        address: str,
        chain: str,
        account_id: str | None = None,
        verified: bool | None = None,
        metadata: dict | None = None,
        touch: bool = True,
    ) -> dict:
        row = self.mirror.upsert_sender(
            address, chain, account_id=account_id, verified=verified, metadata=metadata, touch=touch
        )
        pin = self.flush_to_ipfs()
        return {**row, "ipfs_cid": pin["cid"], "ipfs_pinned": pin["ipfs_pinned"]}

    def bump_nonce(self, address: str) -> int:
        nonce = self.mirror.bump_nonce(address)
        self.flush_to_ipfs()
        return nonce

    def sender(self, address: str) -> dict | None:
        row = self.mirror.sender(address)
        if row is None and self._head_cid and not self._hydrated:
            try:
                self.load_from_ipfs(self._head_cid, hydrate_mirror=True)
                row = self.mirror.sender(address)
            except Exception:  # noqa: BLE001
                pass
        return row

    def senders(
        self,
        account_id: str | None = None,
        address: str | None = None,
        chain: str | None = None,
        include_all: bool = False,
        limit: int = 500,
    ) -> list:
        rows = self.mirror.senders(
            account_id=account_id, address=address, chain=chain, include_all=include_all, limit=limit
        )
        if not rows and self._head_cid and not self._hydrated:
            try:
                self.load_from_ipfs(self._head_cid, hydrate_mirror=True)
                rows = self.mirror.senders(
                    account_id=account_id, address=address, chain=chain, include_all=include_all, limit=limit
                )
            except Exception:  # noqa: BLE001
                pass
        return rows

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
        row = self.mirror.upsert_node(
            node_id,
            chain,
            network,
            rpc_url,
            status,
            block_height=block_height,
            latency_ms=latency_ms,
            chain_id=chain_id,
            last_error=last_error,
        )
        pin = self.flush_to_ipfs()
        return {**row, "ipfs_cid": pin["cid"], "ipfs_pinned": pin["ipfs_pinned"]}

    def nodes(self) -> list:
        rows = self.mirror.nodes()
        if not rows and self._head_cid and not self._hydrated:
            try:
                self.load_from_ipfs(self._head_cid, hydrate_mirror=True)
                rows = self.mirror.nodes()
            except Exception:  # noqa: BLE001
                pass
        return rows

    # ---- Delegated relational mirror methods -------------------------------------------------
    def __getattr__(self, name: str):
        return getattr(self.mirror, name)


__all__ = [
    "IPFS_DB_SCHEMES",
    "IpfsDatabase",
    "is_ipfs_url",
    "parse_ipfs_database_url",
]
