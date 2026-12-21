"""Local PAPER partner credentials for external companies. Keys are generated on this box, stored only as SHA-256 hashes in var/partners.json,
and the plain key is written once to var/credentials/<partner>.key (mode 0600). A key is never printed, logged or returned by the API."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from pathlib import Path

from . import config as C

KEY_PREFIX = "pbk_paper_"
_lock = threading.Lock()


def _load(path: Path) -> dict:
    return json.loads(path.read_text()) if path.is_file() else {}


def _write_private(path: Path, text: str):
    """t219u: 0600 from the first byte + atomic replace (the registry used to be written with the umask mode and chmod-ed afterwards)."""
    tmp = Path(f"{path}.tmp{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def _h(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def create_partner(name: str, scopes=C.SCOPES, reserve_assist_cap_usd: str = "0", partners_file: Path | None = None, cred_dir: Path | None = None) -> dict:
    """Create a local paper credential: only the SHA-256 hash is stored in the registry (0600); the plain key goes once to a 0600 file and is never printed."""
    pf, cd = Path(partners_file or C.PARTNERS_FILE), Path(cred_dir or C.CRED_DIR)
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:32]
    if not slug:
        raise ValueError("partner name needs letters or digits")
    bad = [s for s in scopes if s not in C.SCOPES]
    if bad:
        raise ValueError(f"unknown scope(s) {bad}; scopes are {list(C.SCOPES)}")
    with _lock:
        pf.parent.mkdir(parents=True, exist_ok=True)
        cd.mkdir(parents=True, exist_ok=True)
        data = _load(pf)
        pid = "p_" + slug
        if pid in data:
            raise ValueError(f"partner {pid} already exists (revoke it first to rotate)")
        key = KEY_PREFIX + secrets.token_urlsafe(32)
        data[pid] = {"name": name, "scopes": list(scopes), "key_sha256": _h(key), "created": int(time.time()), "revoked": False,
                     "reserve_assist_cap_usd": str(reserve_assist_cap_usd), "mode": "PAPER local credential: works only against the local paper API"}
        _write_private(pf, json.dumps(data, indent=2, sort_keys=True))
        kp = cd / f"{pid}.key"
        fd = os.open(kp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(key + "\n")
    return {"partner_id": pid, "scopes": list(scopes), "credential_file": str(kp), "reserve_assist_cap_usd": str(reserve_assist_cap_usd), "key": "(written to the credential file only; never printed)"}


def revoke_partner(pid: str, partners_file: Path | None = None) -> bool:
    """Mark a partner revoked (its key stops authenticating immediately); returns False if the id is unknown."""
    pf = Path(partners_file or C.PARTNERS_FILE)
    with _lock:
        data = _load(pf)
        if pid not in data:
            return False
        data[pid]["revoked"] = True
        _write_private(pf, json.dumps(data, indent=2, sort_keys=True))
        return True


def authenticate(key: str | None, partners_file: Path | None = None) -> dict | None:
    """Returns {"id", **partner} for a valid, non-revoked key, else None. Constant-time compare against every stored hash."""
    if not key or not key.startswith(KEY_PREFIX) or len(key) > 200:
        return None
    hk = _h(key)
    found = None
    for pid, p in _load(Path(partners_file or C.PARTNERS_FILE)).items():
        if hmac.compare_digest(p.get("key_sha256", ""), hk) and not p.get("revoked"):
            found = {"id": pid, **{k: v for k, v in p.items() if k != "key_sha256"}}
    return found


def list_partners(partners_file: Path | None = None) -> list:
    """List partners (id, name, scopes, revoked, reserve-assist cap); never any key or hash."""
    return [{"id": k, "name": v["name"], "scopes": v["scopes"], "revoked": v["revoked"], "reserve_assist_cap_usd": v.get("reserve_assist_cap_usd", "0")}
            for k, v in sorted(_load(Path(partners_file or C.PARTNERS_FILE)).items())]
