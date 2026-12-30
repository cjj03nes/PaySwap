"""t255u / t256u: Resilient multi-tier IPFS + DB content-addressed snapshot & aggregation layer (no single point of failure).

Architecture (optimal aggregation, zero single point of failure):
  - Write path:
      1. Strictly refuses any payload containing secret / private-key / seed / mnemonic / password material (400 SECRET_REFUSED)
         BEFORE encryption, IPFS upload, or DB persistence.
      2. Optionally encrypts the canonical JSON payload with zeropointEncryption (AES-256-GCM at rest).
      3. Computes SHA-256 + byte length of the exact stored bytes.
      4. Pins to EVERY healthy configured IPFS backend:
           - Primary local Kubo RPC (default http://127.0.0.1:5001)
           - Optional secondary Kubo RPC endpoints (ENCREAZE_IPFS_RPC_URLS, comma-separated)
           - Optional Pinata REST API (only if PINATA_JWT env var is set)
      5. Always persists a SHA-256-verified mirror record in the relational DB (SQLite WAL v3 / PostgreSQL ipfs_snapshots)
         so ENCREAZE never loses availability even if the local Kubo daemon is temporarily stopped.
  - Read / failover path (retrieve(cid)):
      1. Healthy Kubo RPC /api/v0/cat
      2. Local / configured HTTP Gateways /ipfs/<cid>
      3. Local DB mirror (verifying SHA-256 integrity on every tier; any integrity mismatch fails over to the next tier)
  - Optimal aggregation (aggregate_status()):
      Combines live health from SQLite/PostgreSQL DB, local Kubo IPFS + secondary endpoints/gateways,
      and the 3 testnet RPC nodes into a single fault-tolerant view with active redundancy count and SPOF detection.

Rules kept:
  - LOCAL PAPER + TESTNET ONLY; Mainnet stays BLOCKED, Visa NOT CONNECTED.
  - Never fabricates CIDs, hashes, balances, or failover results.
  - Imports and wires all 6 requested ZeroPoint & interoperability symbols cleanly.
"""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import config as C
from .encryption import EncryptionError, ZeroPointEncryption
from .noncustodial import find_secret
from .zeropoint import (
    instilledInteroperability,
    zeropointAbilities,
    zeropointEncryption,
    zeropointIntelligence,
    zeropointLuck,
    zeropointReserve,
    zeropointReserves,
    zeropointShield,
)

DEFAULT_KUBO_RPC = "http://127.0.0.1:5001"
DEFAULT_KUBO_GATEWAY = "http://127.0.0.1:8080"
PINATA_API_DEFAULT = "https://api.pinata.cloud"
MAX_IPFS_READ_BYTES = 5 * 1024 * 1024  # t260u: hard cap on every Kubo RPC / gateway / remote pinning response read
SENSITIVE_SCOPES = frozenset({"reserves", "company", "accounts", "treasury"})
VALID_CID_RE = re.compile(r"\A(Qm[1-9A-HJ-NP-Za-km-z]{44}|b[a-z2-7]{30,120}|local-sha256-[0-9a-f]{64})\Z")
SECRET_VALUE_RE = re.compile(
    r"(-----BEGIN [A-Z ]*PRIVATE KEY-----|sk_live_[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|xprv[1-9A-HJ-NP-Za-km-z]{30,}|"
    r"\bS[A-Z2-7]{55}\b|\bnsec1[0-9a-z]{30,}\b|"
    r"(?:postgres(?:ql)?|rediss?)://[^/\s:@]*:[^/\s@]+@)",
)
HEX64_RE = re.compile(r"^(?:0x)?[0-9a-fA-F]{64}$")
SEED_PHRASE_RE = re.compile(r"^[a-z]{3,12}(?:\s+[a-z]{3,12}){11,23}$")
SAFE_HASH_KEYS = frozenset({
    "sha256", "manifest_sha256", "tip", "entry_hash", "prev_hash", "tx_hash", "block_hash", "hash", "digest",
    "prev_cid", "cid", "head_cid", "ipfs_cid",
})
SECRET_KEY_NAME_RE = re.compile(
    r"(private_?key|privkey|secret_?key|seed_?phrase|mnemonic|password|passwd|passphrase|pin_code|api_?secret|jwt_?secret|desk_?secret|webhook_?secret|^secret$|^seed$|^wif$)",
    re.I,
)


class IpfsError(Exception):
    def __init__(self, status: int, code: str, message: str, extra: dict | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra or {}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
EMBEDDED_HEX64_RE = re.compile(r"(?<![0-9A-Za-z])(?:0x)?([0-9a-fA-F]{64})(?![0-9A-Za-z])")
JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
B58_TOKEN_RE = re.compile(r"[1-9A-HJ-NP-Za-km-z]{80,90}")
ZPE_KEY_FILENAME = ".zpe.key"


def _b58decode_len(tok: str) -> int | None:
    n = 0
    for ch in tok:
        i = B58_ALPHABET.find(ch)
        if i < 0:
            return None
        n = n * 58 + i
    raw_len = (n.bit_length() + 7) // 8
    return raw_len + (len(tok) - len(tok.lstrip("1")))


def _mnemonic_like(s_: str) -> bool:
    toks = [t for t in re.split(r"[\s,]+", s_.strip()) if t]
    return len(toks) in (12, 15, 18, 21, 24) and all(re.fullmatch(r"[a-z]{3,8}", t) for t in toks)


def _zpe_key_forms(key_dir: Path | str | None) -> list[str]:
    """Load the live zeropointEncryption key (env ENCREAZE_ZPE_KEY and/or .zpe.key file) IN MEMORY ONLY
    and return its textual forms for exact-substring refusal.
    The value is never logged, returned, or included in any error message."""
    raws: list[bytes] = []
    env_k = os.environ.get("ENCREAZE_ZPE_KEY", "").strip()
    if env_k:
        raws.append(env_k.encode("ascii", errors="ignore"))
    try:
        base = Path(key_dir) if key_dir is not None else (C.ROOT / "accounts")
        f_raw = (base / ZPE_KEY_FILENAME).read_bytes().strip()
        if f_raw:
            raws.append(f_raw)
    except Exception:  # noqa: BLE001
        pass
    if not raws:
        return []
    forms = set()
    for raw in raws:
        try:
            forms.add(raw.decode("ascii"))
        except UnicodeDecodeError:
            pass
        key = raw
        try:
            dec = base64.urlsafe_b64decode(raw + b"=" * (-len(raw) % 4))
            if len(dec) == 32:
                key = dec
        except Exception:  # noqa: BLE001
            pass
        if len(raw) == 32:
            key = raw
        forms.add(key.hex())
        forms.add(key.hex().upper())
        for enc in (base64.b64encode, base64.urlsafe_b64encode):
            b = enc(key).decode("ascii")
            forms.add(b)
            forms.add(b.rstrip("="))
    return [f for f in forms if len(f) >= 32]


def _scan_secrets_extra(obj: Any, depth: int = 0, key_name: str = "", key_forms: list[str] | None = None) -> str | None:
    """t260u (L-1): recursively walk every dict key, dict value, list item and nested string."""
    if depth > 24:
        return "nests too deeply to verify safely"
    forms = key_forms or []
    if isinstance(obj, dict):
        for k, v in obj.items():
            ks = str(k)
            if SECRET_KEY_NAME_RE.search(ks):
                return "contains a disallowed secret field name"
            hit = _scan_secrets_extra(ks, depth + 1, key_name="__dict_key__", key_forms=forms)
            if hit:
                return hit
            hit = _scan_secrets_extra(v, depth + 1, key_name=ks.lower(), key_forms=forms)
            if hit:
                return hit
    elif isinstance(obj, (list, tuple)):
        if len(obj) == 64 and all(isinstance(x, int) and not isinstance(x, bool) and 0 <= x <= 255 for x in obj):
            return "contains a 64-byte secret key array"
        if 32 <= len(obj) <= 128 and all(isinstance(x, int) and not isinstance(x, bool) and 0 <= x <= 255 for x in obj):
            return "contains a key-sized byte array"
        for item in obj:
            hit = _scan_secrets_extra(item, depth + 1, key_name=key_name, key_forms=forms)
            if hit:
                return hit
    elif isinstance(obj, (bytes, bytearray)):
        if len(obj) in (32, 64):
            return "contains raw key-sized bytes"
        try:
            return _scan_secrets_extra(bytes(obj).decode("utf-8"), depth + 1, key_name=key_name, key_forms=forms)
        except UnicodeDecodeError:
            return None
    elif isinstance(obj, str):
        s_ = obj.strip()
        for f in forms:
            if f in obj:
                return "contains protected local encryption key material"
        if SECRET_VALUE_RE.search(s_):
            return "contains private-key or secret token material"
        if JWT_RE.search(obj):
            return "contains a JWT-shaped token"
        if SEED_PHRASE_RE.match(s_):
            return "looks like a seed / recovery phrase"
        whole_hex = bool(HEX64_RE.match(s_))
        local_cid = s_.startswith("local-sha256-") and bool(HEX64_RE.match(s_[len("local-sha256-"):]))
        if whole_hex and key_name not in SAFE_HASH_KEYS:
            return "looks like a 32-byte private key (64 hex characters)"
        if not whole_hex and not (local_cid and key_name in SAFE_HASH_KEYS):
            # Embedded 64-hex private keys inside longer free text are refused everywhere (allowlisted hash fields
            # are exempt only when the WHOLE value is exactly the checksum).
            if EMBEDDED_HEX64_RE.search(obj):
                return "contains an embedded 64-hex private key"
        for tok in B58_TOKEN_RE.findall(obj):
            if _b58decode_len(tok) == 64:
                return "contains a base58 Solana-style 64-byte secret key"
        why = find_secret(obj, names=False)
        if why == "looks like a seed / recovery phrase" and not _mnemonic_like(s_):
            # find_secret's word heuristic also flags ordinary prose (e.g. status sentences); only refuse
            # mnemonic-shaped text: >= 12 tokens, all lowercase 3-8 letter words, from the 12/15/18/21/24 sizes.
            why = None
        if why and not (whole_hex and key_name in SAFE_HASH_KEYS):
            return why
    return None


def refuse_ipfs_secrets(payload: Any, key_dir: Path | str | None = None) -> None:
    """Strictly refuse any payload containing private keys, seeds, mnemonics, passwords, JWTs, key arrays, or the local
    zeropointEncryption key before IPFS upload. Reasons are generic and never echo the offending value."""
    why = _scan_secrets_extra(payload, key_forms=_zpe_key_forms(key_dir))
    if why:
        raise IpfsError(
            400,
            "SECRET_REFUSED",
            f"Refused and not uploaded to IPFS: payload {why}. Never store private keys, seed phrases, passwords, or secrets on IPFS.",
        )


def is_sensitive_scope(snapshot_type: str, payload: Any = None) -> bool:
    """t260u (L-2): reserves / company / accounts / treasury scopes must always be AES-256-GCM encrypted."""
    st = str(snapshot_type or "").strip().lower()
    if st in SENSITIVE_SCOPES or any(w in st for w in SENSITIVE_SCOPES):
        return True
    if isinstance(payload, dict):
        inner = str(payload.get("snapshot_type") or "").strip().lower()
        if inner and (inner in SENSITIVE_SCOPES or any(w in inner for w in SENSITIVE_SCOPES)):
            return True
        if any(k in payload for k in ("company_overview", "zeropointReserve", "zeropointReserves", "accounts", "treasury")):
            return True
    return False


def _multipart_file(field_name: str, filename: str, content: bytes) -> tuple[bytes, str]:
    boundary = "----EncreazeIpfs" + uuid.uuid4().hex
    parts = [
        f"--{boundary}\r\n".encode("ascii"),
        f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'.encode("utf-8"),
        b"Content-Type: application/json\r\n\r\n",
        content,
        b"\r\n",
        f"--{boundary}--\r\n".encode("ascii"),
    ]
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _remote_url_allowed(u: str) -> bool:
    try:
        p = urllib.parse.urlsplit(u)
    except ValueError:
        return False
    if p.username or p.password or not p.hostname:
        return False
    host = p.hostname.lower()
    if p.scheme == "https":
        if host in ("localhost", "ip6-localhost", "metadata.google.internal") or host.endswith(".local") or host.endswith(".internal"):
            return False
        try:
            ip = ipaddress.ip_address(host)
            if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
                ip = ip.ipv4_mapped
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
                return False
        except ValueError:
            pass
        return True
    return p.scheme == "http" and host in ("127.0.0.1", "localhost", "::1")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """t260u: never follow HTTP redirects from Kubo RPC, gateways, or remote pinning services."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        raise urllib.error.HTTPError(req.full_url, code, "redirect refused", headers, fp)


def _read_capped(resp) -> bytes:
    data = resp.read(MAX_IPFS_READ_BYTES + 1)
    if len(data) > MAX_IPFS_READ_BYTES:
        raise IpfsError(502, "RESPONSE_TOO_LARGE", f"IPFS response exceeds {MAX_IPFS_READ_BYTES} bytes")
    return data


def _safe_err(e: Exception) -> str:
    """Error text without ever echoing credentials (Authorization headers are never part of exception text)."""
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code}" + (" (redirect refused)" if 300 <= e.code < 400 else "")
    if isinstance(e, IpfsError):
        return e.code
    return type(e).__name__


class IpfsStore:
    """Resilient multi-tier IPFS + DB content-addressed snapshot and aggregation store."""

    def __init__(
        self,
        db,
        *,
        key_dir: Path | str | None = None,
        rpc_urls: list[str] | None = None,
        gateway_urls: list[str] | None = None,
        timeout: float = 4.0,
        remote_gateway_urls: list[str] | None = None,
    ):
        self.db = db
        self.key_dir = Path(key_dir) if key_dir is not None else (C.ROOT / "accounts")
        self.timeout = float(timeout)
        self._zpe: ZeroPointEncryption | None = None

        if rpc_urls is not None:
            self.rpc_urls = [u.rstrip("/") for u in rpc_urls if u and u.strip()]
        else:
            primary = os.environ.get("ENCREAZE_IPFS_RPC_URL", DEFAULT_KUBO_RPC).strip().rstrip("/")
            extras = [u.strip().rstrip("/") for u in os.environ.get("ENCREAZE_IPFS_RPC_URLS", "").split(",") if u.strip()]
            seen: list[str] = []
            for u in ([primary] if primary else []) + extras:
                if u not in seen:
                    seen.append(u)
            self.rpc_urls = seen

        if gateway_urls is not None:
            self.gateway_urls = [u.rstrip("/") for u in gateway_urls if u and u.strip()]
        else:
            raw_gws = os.environ.get("ENCREAZE_IPFS_GATEWAYS", DEFAULT_KUBO_GATEWAY)
            self.gateway_urls = [u.strip().rstrip("/") for u in raw_gws.split(",") if u.strip()]

        # t260u Step 2: off-box remote read gateways (Tier 3). Only https:// (or http://127.0.0.1 / localhost for local tests).
        self.remote_gateway_urls: list[str] = []
        self.remote_gateway_rejected = 0
        for u in (remote_gateway_urls if remote_gateway_urls is not None
                  else os.environ.get("ENCREAZE_IPFS_REMOTE_GATEWAYS", "").split(",")):
            u = (u or "").strip().rstrip("/")
            if not u:
                continue
            if _remote_url_allowed(u):
                if u not in self.remote_gateway_urls:
                    self.remote_gateway_urls.append(u)
            else:
                self.remote_gateway_rejected += 1
        self._opener = urllib.request.build_opener(_NoRedirect)
        self._remote_health: dict = {"checked_at": 0.0, "result": None}

    def _cipher(self) -> ZeroPointEncryption:
        if self._zpe is None:
            self._zpe = ZeroPointEncryption(self.key_dir)
        return self._zpe

    # ---- low-level HTTP helpers --------------------------------------------------------------
    def _open(self, req: urllib.request.Request, timeout: float | None = None) -> bytes:
        with self._opener.open(req, timeout=timeout or self.timeout) as resp:
            return _read_capped(resp)

    def _post_rpc(self, base_url: str, path: str, body: bytes = b"", content_type: str | None = None) -> tuple[bytes, float]:
        t0 = time.perf_counter()
        url = f"{base_url}{path}"
        headers: dict[str, str] = {}
        if content_type:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        data = self._open(req)
        return data, round((time.perf_counter() - t0) * 1000.0, 2)

    def _get_gateway(self, base_url: str, cid: str) -> tuple[bytes, float]:
        t0 = time.perf_counter()
        url = f"{base_url}/ipfs/{urllib.parse.quote(cid, safe='')}"
        req = urllib.request.Request(url, method="GET")
        data = self._open(req)
        return data, round((time.perf_counter() - t0) * 1000.0, 2)

    def _probe_gateway(self, base_url: str) -> dict:
        t0 = time.perf_counter()
        # Kubo gateway responds 200/400/404/405 on /ipfs/ when alive; connection refused means offline
        req = urllib.request.Request(f"{base_url}/ipfs/", method="HEAD")
        try:
            self._open(req)
            ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return {"url": base_url, "status": "healthy", "http_status": 200, "latency_ms": ms}
        except urllib.error.HTTPError as e:
            ms = round((time.perf_counter() - t0) * 1000.0, 2)
            # 400/404/405 on bare /ipfs/ confirms the local Kubo HTTP gateway listener is up and serving
            if e.code in (400, 404, 405, 501):
                return {"url": base_url, "status": "healthy", "http_status": e.code, "latency_ms": ms}
            return {"url": base_url, "status": "degraded", "http_status": e.code, "latency_ms": ms, "error": _safe_err(e)}
        except Exception as e:  # noqa: BLE001
            ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return {"url": base_url, "status": "offline", "latency_ms": ms, "error": _safe_err(e)}

    def _probe_rpc(self, base_url: str) -> dict:
        try:
            ver_raw, ms_v = self._post_rpc(base_url, "/api/v0/version")
            ver = json.loads(ver_raw.decode("utf-8"))
            id_raw, ms_id = self._post_rpc(base_url, "/api/v0/id")
            ident = json.loads(id_raw.decode("utf-8"))
            return {
                "url": base_url,
                "status": "healthy",
                "peer_id": ident.get("ID"),
                "agent_version": ident.get("AgentVersion"),
                "version": ver.get("Version"),
                "repo": ver.get("Repo"),
                "latency_ms": round(ms_v + ms_id, 2),
            }
        except Exception as e:  # noqa: BLE001
            return {"url": base_url, "status": "offline", "error": _safe_err(e)}

    # ---- t260u Step 2: off-box remote pinning (Pinata / IPFS Pinning Services API) -------------
    @staticmethod
    def _remote_pin_config() -> dict:
        jwt = os.environ.get("ENCREAZE_PINATA_JWT", "").strip()
        psa_url = os.environ.get("ENCREAZE_IPFS_REMOTE_PIN_URL", "").strip().rstrip("/")
        psa_tok = os.environ.get("ENCREAZE_IPFS_REMOTE_PIN_TOKEN", "").strip()
        if jwt:
            base = os.environ.get("ENCREAZE_PINATA_API_URL", "").strip().rstrip("/") or PINATA_API_DEFAULT
            if not _remote_url_allowed(base):
                return {"configured": False, "provider": "pinata", "reason": "Pinata API URL must be https:// (or local http://127.0.0.1 for tests)"}
            return {"configured": True, "provider": "pinata", "base": base, "_auth": jwt}
        if psa_url and psa_tok:
            if not _remote_url_allowed(psa_url):
                return {"configured": False, "provider": "psa", "reason": "remote pin URL must be https:// (or local http://127.0.0.1 for tests)"}
            return {"configured": True, "provider": "psa", "base": psa_url, "_auth": psa_tok}
        return {"configured": False, "provider": None}

    def _remote_health_probe(self, cfg: dict) -> dict:
        """Real auth probe against the configured remote pinning service (cached 60 s). Never returns the credential."""
        now = time.time()
        cached = self._remote_health.get("result")
        if cached is not None and now - float(self._remote_health.get("checked_at") or 0) < 60:
            return cached
        t0 = time.perf_counter()
        path = "/data/testAuthentication" if cfg["provider"] == "pinata" else "/pins?limit=1"
        req = urllib.request.Request(cfg["base"] + path, headers={"Authorization": f"Bearer {cfg['_auth']}"}, method="GET")
        try:
            self._open(req, timeout=min(self.timeout, 5.0))
            res = {"healthy": True, "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
        except Exception as e:  # noqa: BLE001
            res = {"healthy": False, "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2), "error": _safe_err(e)}
        self._remote_health = {"checked_at": now, "result": res}
        return res

    def _pin_remote(self, raw_bytes: bytes, snapshot_type: str, cid: str | None) -> dict | None:
        cfg = self._remote_pin_config()
        if not cfg.get("configured"):
            return None
        provider = cfg["provider"]
        tier = "remote_pinning_service"
        t0 = time.perf_counter()
        try:
            if provider == "pinata":
                boundary = "----EncreazePinata" + uuid.uuid4().hex
                name = f"encreaze-{snapshot_type}-{_now_iso()}"
                parts = [
                    f"--{boundary}\r\n".encode(),
                    f'Content-Disposition: form-data; name="file"; filename="{snapshot_type}.json"\r\n'.encode(),
                    b"Content-Type: application/json\r\n\r\n", raw_bytes, b"\r\n",
                    f"--{boundary}\r\n".encode(),
                    b'Content-Disposition: form-data; name="pinataOptions"\r\n\r\n',
                    json.dumps({"cidVersion": 1}).encode(), b"\r\n",
                    f"--{boundary}\r\n".encode(),
                    b'Content-Disposition: form-data; name="pinataMetadata"\r\n\r\n',
                    json.dumps({"name": name}).encode(), b"\r\n",
                    f"--{boundary}--\r\n".encode(),
                ]
                req = urllib.request.Request(
                    cfg["base"] + "/pinning/pinFileToIPFS",
                    data=b"".join(parts),
                    headers={"Authorization": f"Bearer {cfg['_auth']}", "Content-Type": f"multipart/form-data; boundary={boundary}"},
                    method="POST",
                )
                out = json.loads(self._open(req, timeout=max(self.timeout, 15.0)).decode("utf-8"))
                rcid = str(out.get("IpfsHash") or "")
                if not VALID_CID_RE.fullmatch(rcid):
                    raise IpfsError(502, "REMOTE_BAD_CID", "remote pinning service returned no valid CID")
                if cid and rcid != cid:
                    return {"tier": tier, "provider": provider, "status": "cid_mismatch", "cid": rcid}
                return {"tier": tier, "provider": provider, "status": "pinned", "cid": rcid,
                        "remote_request_id": out.get("ID") or out.get("id"),
                        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
            # IPFS Pinning Services API: pins an existing CID (the service must be able to fetch the block)
            if not cid or cid.startswith("local-sha256-"):
                return {"tier": tier, "provider": provider, "status": "skipped",
                        "reason": "PSA pins by CID; no IPFS CID was produced locally"}
            req = urllib.request.Request(
                cfg["base"] + "/pins",
                data=json.dumps({"cid": cid, "name": f"encreaze-{snapshot_type}"}).encode(),
                headers={"Authorization": f"Bearer {cfg['_auth']}", "Content-Type": "application/json"},
                method="POST",
            )
            out = json.loads(self._open(req, timeout=max(self.timeout, 15.0)).decode("utf-8"))
            rcid = str(((out.get("pin") or {}).get("cid")) or "")
            if rcid and rcid != cid:
                return {"tier": tier, "provider": provider, "status": "cid_mismatch", "cid": rcid}
            return {"tier": tier, "provider": provider, "status": str(out.get("status") or "queued"),
                    "cid": cid, "remote_request_id": out.get("requestid"),
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
        except Exception as e:  # noqa: BLE001
            return {"tier": tier, "provider": provider, "status": "unavailable",
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2), "error": _safe_err(e)}

    # ---- No-SPOF write path ------------------------------------------------------------------
    def pin_snapshot(
        self,
        payload: dict,
        *,
        snapshot_type: str = "custom",
        account_id: str = "owner",
        encrypt: bool | None = None,
    ) -> dict:
        """Validate (SECRET_REFUSED), optionally encrypt (zeropointEncryption), pin to every healthy IPFS backend,
        and persist a SHA-256-verified mirror in the relational database."""
        if not isinstance(payload, dict):
            raise IpfsError(400, "BAD_REQUEST", "snapshot payload must be a JSON object")
        snap_type = str(snapshot_type or "custom").strip()[:64] or "custom"
        acct = str(account_id or "owner").strip()[:120] or "owner"

        # 1. Refuse any secret/key/seed/password BEFORE encryption, upload, or DB write
        refuse_ipfs_secrets(payload, key_dir=self.key_dir)

        # 1b. t260u (L-2): sensitive scopes (reserves/company/accounts/treasury) are ALWAYS AES-256-GCM encrypted
        if is_sensitive_scope(snap_type, payload):
            if encrypt is False:
                raise IpfsError(400, "ENCRYPTION_REQUIRED",
                                "sensitive snapshots (reserves/company/accounts/treasury) must be AES-256-GCM encrypted; encrypt: false is refused")
            encrypt = True
        encrypt = bool(encrypt)

        # 2. Optionally encrypt with zeropointEncryption (AES-256-GCM)
        aad = f"encreaze:ipfs:{snap_type}"
        if encrypt:
            try:
                stored_obj = self._cipher().encrypt_json(payload, aad=aad)
            except EncryptionError as e:
                raise IpfsError(500, "ENCRYPTION_FAILED", str(e)) from None
        else:
            stored_obj = payload

        raw_bytes = json.dumps(stored_obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
        sha256 = hashlib.sha256(raw_bytes).hexdigest()
        size_bytes = len(raw_bytes)

        # 3. Fan-out write + pin to every configured Kubo RPC node (+ Pinata if configured)
        tiers: list[dict] = []
        primary_cid: str | None = None
        mp_body, mp_ct = _multipart_file("file", f"{snap_type}.json", raw_bytes)

        for idx, rpc_url in enumerate(self.rpc_urls):
            tier_name = "kubo_rpc_primary" if idx == 0 else f"kubo_rpc_secondary_{idx}"
            try:
                resp_bytes, ms = self._post_rpc(rpc_url, "/api/v0/add?pin=true&cid-version=1", mp_body, mp_ct)
                # Kubo /api/v0/add returns newline-delimited JSON; take the last non-empty JSON object
                lines = [ln for ln in resp_bytes.decode("utf-8").splitlines() if ln.strip()]
                info = json.loads(lines[-1])
                cid = str(info.get("Hash") or "")
                if not cid:
                    raise ValueError("Kubo /api/v0/add returned no Hash")
                if primary_cid is None:
                    primary_cid = cid
                tiers.append({"tier": tier_name, "url": rpc_url, "status": "pinned", "cid": cid, "latency_ms": ms})
            except Exception as e:  # noqa: BLE001
                tiers.append({"tier": tier_name, "url": rpc_url, "status": "unavailable", "error": _safe_err(e)})

        remote_res = self._pin_remote(raw_bytes, snap_type, primary_cid)
        remote_pinned = False
        remote_provider = None
        remote_request_id = None
        if remote_res is not None:
            tiers.append(remote_res)
            remote_provider = remote_res.get("provider")
            remote_request_id = remote_res.get("remote_request_id")
            ok_states = ("pinned",) if remote_provider == "pinata" else ("pinned", "pinning", "queued")
            remote_pinned = remote_res.get("status") in ok_states
            if primary_cid is None and remote_provider == "pinata" and remote_res.get("status") == "pinned" and remote_res.get("cid"):
                primary_cid = str(remote_res["cid"])

        ipfs_pinned = primary_cid is not None
        final_cid = primary_cid or f"local-sha256-{sha256}"

        # 4. Always persist SHA-256-verified mirror in relational DB (no single point of failure)
        created_at = _now_iso()
        tiers.append({"tier": "db_mirror", "status": "mirrored", "sha256": sha256})
        self.db.record_ipfs_snapshot(
            cid=final_cid,
            snapshot_type=snap_type,
            account_id=acct,
            encrypted=bool(encrypt),
            sha256=sha256,
            size_bytes=size_bytes,
            tiers=tiers,
            payload_mirror=raw_bytes.decode("utf-8"),
            created_at=created_at,
        )

        healthy_writes = sum(1 for t in tiers if t.get("status") in ("pinned", "mirrored"))
        return {
            "remote_pinned": remote_pinned,
            "remote_provider": remote_provider,
            "remote_request_id": remote_request_id,
            "off_box_redundant": remote_pinned,
            "cid": final_cid,
            "snapshot_type": snap_type,
            "account_id": acct,
            "encrypted": bool(encrypt),
            "sha256": sha256,
            "size_bytes": size_bytes,
            "ipfs_pinned": ipfs_pinned,
            "gateway_url": (f"{self.gateway_urls[0]}/ipfs/{final_cid}" if (ipfs_pinned and self.gateway_urls) else None),
            "tiers": tiers,
            "redundancy_count": healthy_writes,
            "spof_free": healthy_writes >= 2,
            "created_at": created_at,
        }

    # ---- No-SPOF read / failover path --------------------------------------------------------
    def retrieve(
        self,
        cid: str,
        *,
        account_id: str | None = None,
        decrypt: bool = True,
    ) -> dict:
        """Retrieve a snapshot across tiers in order: (1) Kubo RPC /api/v0/cat, (2) HTTP Gateway /ipfs/<cid>,
        (3) DB mirror — verifying SHA-256 integrity on every tier and failing over seamlessly."""
        cid = cid if isinstance(cid, str) else str(cid or "")
        # t260u: exact match (\A...\Z); trailing newlines / whitespace are rejected, never stripped away
        if not VALID_CID_RE.fullmatch(cid):
            raise IpfsError(400, "BAD_CID", "invalid IPFS CID format")

        row = self.db.get_ipfs_snapshot(cid, account_id=account_id)
        # t260u: only DB-tracked snapshots (within the caller's account/owner scope) may be read
        if row is None:
            raise IpfsError(404, "NOT_FOUND", "snapshot not found in the tracked ipfs_snapshots index for this account")
        if not row.get("sha256"):
            raise IpfsError(409, "UNVERIFIABLE", "tracked snapshot has no stored SHA-256; refusing unverified read")

        expected_sha = row["sha256"] if row else None
        is_encrypted = bool(row["encrypted"]) if row else False
        snap_type = row["snapshot_type"] if row else "custom"
        is_local_fallback = cid.startswith("local-sha256-")

        attempts: list[dict] = []
        raw_bytes: bytes | None = None
        served_by: str | None = None

        def _accept(tier_name: str, data: bytes, ms: float | None = None) -> bool:
            nonlocal raw_bytes, served_by
            actual = hashlib.sha256(data).hexdigest()
            if expected_sha and actual != expected_sha:
                attempts.append({"tier": tier_name, "status": "integrity_mismatch", "sha256": actual, "latency_ms": ms})
                return False
            raw_bytes = data
            served_by = tier_name
            attempts.append({"tier": tier_name, "status": "ok", "sha256": actual, "latency_ms": ms})
            return True

        # Tier 1: Healthy Kubo RPC /api/v0/cat
        if not is_local_fallback:
            for idx, rpc_url in enumerate(self.rpc_urls):
                tier_name = "kubo_rpc_primary" if idx == 0 else f"kubo_rpc_secondary_{idx}"
                try:
                    data, ms = self._post_rpc(rpc_url, f"/api/v0/cat?arg={urllib.parse.quote(cid, safe='')}")
                    if _accept(tier_name, data, ms):
                        break
                except Exception as e:  # noqa: BLE001
                    attempts.append({"tier": tier_name, "status": "unavailable", "error": _safe_err(e)})

        # Tier 2: Configured HTTP Gateways /ipfs/<cid>
        if raw_bytes is None and not is_local_fallback:
            for idx, gw_url in enumerate(self.gateway_urls):
                tier_name = "kubo_gateway_local" if idx == 0 else f"ipfs_gateway_{idx}"
                try:
                    data, ms = self._get_gateway(gw_url, cid)
                    if _accept(tier_name, data, ms):
                        break
                except Exception as e:  # noqa: BLE001
                    attempts.append({"tier": tier_name, "status": "unavailable", "error": _safe_err(e)})

        # Tier 3: Off-box remote HTTPS gateways (SHA-256 verified against the stored hash)
        if raw_bytes is None and not is_local_fallback:
            for idx, gw_url in enumerate(self.remote_gateway_urls):
                tier_name = f"remote_gateway_{idx + 1}"
                try:
                    data, ms = self._get_gateway(gw_url, cid)
                    if _accept(tier_name, data, ms):
                        break
                except Exception as e:  # noqa: BLE001
                    attempts.append({"tier": tier_name, "status": "unavailable", "error": _safe_err(e)})

        # Tier 4: Local DB mirror (SHA-256 verified)
        if raw_bytes is None and row and row.get("payload_mirror"):
            t0 = time.perf_counter()
            mirror_bytes = row["payload_mirror"].encode("utf-8")
            ms = round((time.perf_counter() - t0) * 1000.0, 2)
            _accept("db_mirror", mirror_bytes, ms)

        if raw_bytes is None or served_by is None:
            raise IpfsError(404, "NOT_FOUND", "snapshot unavailable across all IPFS and DB mirror tiers", {"attempts": attempts})

        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        if actual_sha != expected_sha:
            raise IpfsError(502, "INTEGRITY_FAILED", "retrieved snapshot failed SHA-256 verification against the stored hash")
        try:
            obj = json.loads(raw_bytes.decode("utf-8"))
        except ValueError:
            raise IpfsError(502, "BAD_SNAPSHOT", "retrieved snapshot is not valid JSON") from None

        decrypted = False
        if is_encrypted and decrypt and isinstance(obj, dict) and obj.get("alg") == "AES-256-GCM":
            try:
                obj = self._cipher().decrypt_json(obj, aad=f"encreaze:ipfs:{snap_type}")
                decrypted = True
            except EncryptionError as e:
                raise IpfsError(500, "DECRYPTION_FAILED", str(e)) from None

        return {
            "cid": cid,
            "snapshot_type": snap_type,
            "served_by": served_by,
            "failover_used": served_by != "kubo_rpc_primary",
            "sha256_verified": bool(expected_sha is None or actual_sha == expected_sha),
            "sha256": actual_sha,
            "size_bytes": len(raw_bytes),
            "encrypted": is_encrypted,
            "decrypted": decrypted,
            "attempts": attempts,
            "payload": obj,
        }

    def retrieve_encrypted_db_state(self, cid: str) -> dict:
        """Fetch an AES-256-GCM encrypted ipfs_db_state document directly from IPFS tiers (for IpfsDatabase hydration).
        Cryptographically authenticates with zeropointEncryption AAD 'encreaze:ipfs:ipfs_db_state' even if the local mirror is empty."""
        cid = cid if isinstance(cid, str) else str(cid or "")
        if not VALID_CID_RE.fullmatch(cid):
            raise IpfsError(400, "BAD_CID", "invalid IPFS CID format")
        row = self.db.get_ipfs_snapshot(cid, account_id=None)
        expected_sha = row["sha256"] if (row and row.get("sha256")) else None
        is_local_fallback = cid.startswith("local-sha256-")

        attempts: list[dict] = []
        raw_bytes: bytes | None = None
        served_by: str | None = None

        def _accept(tier_name: str, data: bytes, ms: float | None = None) -> bool:
            nonlocal raw_bytes, served_by
            actual = hashlib.sha256(data).hexdigest()
            if expected_sha and actual != expected_sha:
                attempts.append({"tier": tier_name, "status": "integrity_mismatch", "sha256": actual, "latency_ms": ms})
                return False
            raw_bytes = data
            served_by = tier_name
            attempts.append({"tier": tier_name, "status": "ok", "sha256": actual, "latency_ms": ms})
            return True

        if not is_local_fallback:
            for idx, rpc_url in enumerate(self.rpc_urls):
                tier_name = "kubo_rpc_primary" if idx == 0 else f"kubo_rpc_secondary_{idx}"
                try:
                    data, ms = self._post_rpc(rpc_url, f"/api/v0/cat?arg={urllib.parse.quote(cid, safe='')}")
                    if _accept(tier_name, data, ms):
                        break
                except Exception as e:  # noqa: BLE001
                    attempts.append({"tier": tier_name, "status": "unavailable", "error": _safe_err(e)})
        if raw_bytes is None and not is_local_fallback:
            for idx, gw_url in enumerate(self.gateway_urls):
                tier_name = "kubo_gateway_local" if idx == 0 else f"ipfs_gateway_{idx}"
                try:
                    data, ms = self._get_gateway(gw_url, cid)
                    if _accept(tier_name, data, ms):
                        break
                except Exception as e:  # noqa: BLE001
                    attempts.append({"tier": tier_name, "status": "unavailable", "error": _safe_err(e)})
        if raw_bytes is None and not is_local_fallback:
            for idx, gw_url in enumerate(self.remote_gateway_urls):
                tier_name = f"remote_gateway_{idx + 1}"
                try:
                    data, ms = self._get_gateway(gw_url, cid)
                    if _accept(tier_name, data, ms):
                        break
                except Exception as e:  # noqa: BLE001
                    attempts.append({"tier": tier_name, "status": "unavailable", "error": _safe_err(e)})
        if raw_bytes is None and row and row.get("payload_mirror"):
            t0 = time.perf_counter()
            mirror_bytes = row["payload_mirror"].encode("utf-8")
            _accept("db_mirror", mirror_bytes, round((time.perf_counter() - t0) * 1000.0, 2))

        if raw_bytes is None or served_by is None:
            raise IpfsError(404, "NOT_FOUND", "IPFS database state unavailable across all tiers", {"attempts": attempts})

        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        try:
            env = json.loads(raw_bytes.decode("utf-8"))
        except ValueError:
            raise IpfsError(502, "BAD_SNAPSHOT", "retrieved IPFS database state is not valid JSON") from None
        if not isinstance(env, dict) or env.get("alg") != "AES-256-GCM":
            raise IpfsError(502, "ENCRYPTION_REQUIRED", "IPFS database state must be AES-256-GCM encrypted")
        try:
            payload = self._cipher().decrypt_json(env, aad="encreaze:ipfs:ipfs_db_state")
        except EncryptionError as e:
            raise IpfsError(500, "DECRYPTION_FAILED", str(e)) from None

        if row is None:
            self.db.record_ipfs_snapshot(
                cid=cid,
                snapshot_type="ipfs_db_state",
                account_id="owner",
                encrypted=True,
                sha256=actual_sha,
                size_bytes=len(raw_bytes),
                tiers=[{"tier": served_by, "status": "hydrated"}],
                payload_mirror=raw_bytes.decode("utf-8"),
            )
        return {
            "cid": cid,
            "served_by": served_by,
            "sha256": actual_sha,
            "encrypted": True,
            "payload": payload,
            "attempts": attempts,
        }

    # ---- Optimal aggregation summary ---------------------------------------------------------
    def aggregate_status(
        self,
        *,
        db_status: dict | None = None,
        nodes: list[dict] | None = None,
        company_overview: dict | None = None,
    ) -> dict:
        """Combine live health from SQLite/PostgreSQL DB, local Kubo IPFS + secondary endpoints/gateways,
        and the 3 testnet RPC nodes into one fault-tolerant redundancy view."""
        rpc_probes = [self._probe_rpc(u) for u in self.rpc_urls]
        gw_probes = [self._probe_gateway(u) for u in self.gateway_urls]
        db_info = db_status if isinstance(db_status, dict) else self.db.status()
        db_healthy = bool(db_info and db_info.get("backend"))

        active_tiers: list[str] = []
        for idx, p in enumerate(rpc_probes):
            if p["status"] == "healthy":
                active_tiers.append("kubo_rpc_primary" if idx == 0 else f"kubo_rpc_secondary_{idx}")
        for idx, g in enumerate(gw_probes):
            if g["status"] == "healthy":
                active_tiers.append("kubo_gateway_local" if idx == 0 else f"ipfs_gateway_{idx}")
        if db_healthy:
            active_tiers.append("db_mirror")

        redundancy_count = len(active_tiers)
        spof_free = redundancy_count >= 2
        local_active = list(active_tiers)
        local_spof_free = len(local_active) >= 2

        # t260u Step 2: honest off-box status (never fabricated)
        rcfg = self._remote_pin_config()
        remote_configured = bool(rcfg.get("configured"))
        remote_health = self._remote_health_probe(rcfg) if remote_configured else None
        remote_active = bool(remote_configured and remote_health and remote_health.get("healthy"))
        rgw_probes = [self._probe_gateway(u) for u in self.remote_gateway_urls]
        for idx, g in enumerate(rgw_probes):
            if g["status"] == "healthy":
                active_tiers.append(f"remote_gateway_{idx + 1}")
        if remote_active:
            active_tiers.append("remote_pinning_service")
        off_box_redundant = remote_active
        pinata_configured = remote_configured and rcfg.get("provider") == "pinata"
        if any(p["status"] == "healthy" for p in rpc_probes) and db_healthy and spof_free:
            overall = "optimal"
        elif redundancy_count >= 1:
            overall = "degraded"
        else:
            overall = "offline"

        primary_rpc = rpc_probes[0] if rpc_probes else {"status": "offline"}
        testnet_nodes = nodes if isinstance(nodes, list) else self.db.nodes()
        online_testnet_nodes = sum(1 for n in testnet_nodes if n.get("status") == "online")

        ipfs_summary = {
            "mode": C.MODE,
            "mainnet": "BLOCKED",
            "visa": "NOT CONNECTED",
            "overall_health": overall,
            "redundancy_count": redundancy_count,
            "spof_free": spof_free,
            "single_point_of_failure": not spof_free,
            "active_storage_tiers": active_tiers,
            "kubo": primary_rpc,
            "rpc_endpoints": rpc_probes,
            "gateways": gw_probes,
            "pinata_configured": pinata_configured,
            "local_active_storage_tiers": local_active,
            "local_spof_free": local_spof_free,
            "off_box_redundant": off_box_redundant,
            "remote_pinning_service": {
                "configured": remote_configured,
                "provider": rcfg.get("provider"),
                "active": remote_active,
                "health": remote_health,
                **({"reason": rcfg["reason"]} if rcfg.get("reason") else {}),
                **({} if remote_configured else {"hint": "Not configured — set ENCREAZE_PINATA_JWT or ENCREAZE_IPFS_REMOTE_PIN_URL + ENCREAZE_IPFS_REMOTE_PIN_TOKEN"}),
            },
            "remote_gateways": {
                "configured": bool(self.remote_gateway_urls),
                "count": len(self.remote_gateway_urls),
                "healthy": sum(1 for g in rgw_probes if g["status"] == "healthy"),
                "rejected_insecure": self.remote_gateway_rejected,
                "probes": rgw_probes,
            },
            "sensitive_scopes_encryption": "AES-256-GCM (zeropointEncryption) mandatory for reserves/company/accounts/treasury",
            "read_limits": {"max_response_bytes": MAX_IPFS_READ_BYTES, "follow_redirects": False, "tracked_cids_only": True},
            "db": {
                "backend": db_info.get("backend"),
                "schema_version": db_info.get("schema_version"),
                "healthy": db_healthy,
                "ipfs_snapshots": (db_info.get("tables") or {}).get("ipfs_snapshots", 0),
            },
            "testnet_nodes": {
                "total": len(testnet_nodes),
                "online": online_testnet_nodes,
                "chains": [n.get("chain") for n in testnet_nodes],
            },
            "secret_guard": "SECRET_REFUSED active (plaintext keys/seeds/passwords never uploaded)",
            "encryption_at_rest": zeropointEncryption.status(accounts_dir=self.key_dir),
        }

        ipfs_summary["modules"] = {
            "instilledInteroperability": instilledInteroperability.status(ipfs_status=ipfs_summary, db_status=db_info),
            "zeropointAbilities": zeropointAbilities.status(ipfs_status=ipfs_summary, db_status=db_info),
            "zeropointIntelligence": zeropointIntelligence.status(db_status=db_info, ipfs_status=ipfs_summary, nodes=testnet_nodes),
            "zeropointLuck": zeropointLuck.status(),
            "zeropointReserve": zeropointReserve.status(company_overview=company_overview, ipfs_status=ipfs_summary),
            "zeropointReserves": zeropointReserves.status(company_overview=company_overview, ipfs_status=ipfs_summary),
            "zeropointShield": zeropointShield.status(),
            "zeropointEncryption": ipfs_summary["encryption_at_rest"],
        }
        return ipfs_summary


__all__ = [
    "IpfsError",
    "IpfsStore",
    "refuse_ipfs_secrets",
    "instilledInteroperability",
    "zeropointAbilities",
    "zeropointIntelligence",
    "zeropointLuck",
    "zeropointReserve",
    "zeropointReserves",
    "zeropointEncryption",
    "zeropointShield",
]
