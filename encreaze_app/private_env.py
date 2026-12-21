"""t265u: private encrypted env-var bundle (AES-256-GCM).

Personal / credential values (owner email, treasury addresses, Visa Developer sandbox credentials) can be supplied either as individual
environment variables or inside ONE encrypted environment variable, ENCREAZE_PRIVATE_ENV_ENC:

    base64url( JSON {"v": 1, "alg": "AES-256-GCM", "nonce": <b64url 12 bytes>, "ct": <b64url ciphertext || 16-byte GCM tag>} )

The bundle is decrypted in memory with ENCREAZE_ENV_MASTER_KEY (32-byte key, base64 / base64url / hex), or, when that is unset, with the local
accounts/.zpe.key (urlsafe base64, mode 0600). Nothing here prints, logs, or writes any value. Only whitelisted names are accepted from the bundle,
so an encrypted bundle can never arm mainnet, change the bind host, or override unrelated settings.
"""
from __future__ import annotations

import base64
import binascii
import json
import os
import threading
from pathlib import Path

from .encryption import EncryptionError, aes_gcm_decrypt, aes_gcm_encrypt

BUNDLE_ENV = "ENCREAZE_PRIVATE_ENV_ENC"
MASTER_KEY_ENV = "ENCREAZE_ENV_MASTER_KEY"
AAD = b"encreaze:private-env:v1"
ALLOWED_NAMES = frozenset({
    "ENCREAZE_OWNER_EMAIL",
    "ENCREAZE_TREASURY_SOL_ADDRESS",
    "ENCREAZE_TREASURY_USDC_ADDRESS",
    "ENCREAZE_TREASURY_BTC_ADDRESS",
    "ENCREAZE_VISA_API_USER_ID",
    "ENCREAZE_VISA_API_PASSWORD",
    "ENCREAZE_VISA_CERT_PEM",
    "ENCREAZE_VISA_KEY_PEM",
    "ENCREAZE_VISA_CA_BUNDLE_PEM",
    "ENCREAZE_VISA_API_BASE_URL",
})
_LOCAL_KEY = Path(__file__).resolve().parents[1] / "accounts" / ".zpe.key"

_lock = threading.Lock()
_cache: dict = {"sig": None, "values": {}, "status": "unset"}


class PrivateEnvError(Exception):
    """Raised for malformed bundles / keys. Messages never contain secret material."""


def _b64d(s: str) -> bytes:
    s = str(s).strip()
    pad = "=" * (-len(s) % 4)
    try:
        return base64.urlsafe_b64decode(s + pad)
    except (binascii.Error, ValueError) as e:
        raise PrivateEnvError("invalid base64") from e


def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode("ascii").rstrip("=")


def parse_master_key(raw: str | bytes) -> bytes:
    """Accept a 32-byte key encoded as hex (64 chars) or base64 / base64url (with or without padding)."""
    if isinstance(raw, bytes):
        if len(raw) == 32:
            return raw
        raw = raw.decode("ascii", "strict")
    s = raw.strip()
    if len(s) == 64:
        try:
            k = bytes.fromhex(s)
            if len(k) == 32:
                return k
        except ValueError:
            pass
    k = _b64d(s)
    if len(k) != 32:
        raise PrivateEnvError("master key must decode to 32 bytes")
    return k


def _master_key() -> bytes | None:
    raw = os.environ.get(MASTER_KEY_ENV, "").strip()
    if raw:
        return parse_master_key(raw)
    try:
        if _LOCAL_KEY.is_file():
            return parse_master_key(_LOCAL_KEY.read_bytes())
    except (OSError, PrivateEnvError, UnicodeDecodeError):
        return None
    return None


def encrypt_private_env(payload: dict, key: str | bytes) -> str:
    """Encrypt a dict of whitelisted env values into the ENCREAZE_PRIVATE_ENV_ENC string."""
    if not isinstance(payload, dict):
        raise PrivateEnvError("payload must be a dict")
    bad = sorted(k for k in payload if k not in ALLOWED_NAMES)
    if bad:
        raise PrivateEnvError("payload contains names that are not allowed in the private bundle: " + ", ".join(bad))
    if not all(isinstance(v, str) for v in payload.values()):
        raise PrivateEnvError("payload values must be strings")
    k = parse_master_key(key)
    pt = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    nonce, ct, tag = aes_gcm_encrypt(k, pt, AAD)
    env = {"v": 1, "alg": "AES-256-GCM", "nonce": _b64e(nonce), "ct": _b64e(ct + tag)}
    return _b64e(json.dumps(env, separators=(",", ":"), sort_keys=True).encode("utf-8"))


def decrypt_private_env(token: str, key: str | bytes) -> dict:
    """Decrypt and authenticate a bundle. Raises PrivateEnvError on tamper, wrong key, or malformed input."""
    k = parse_master_key(key)
    try:
        env = json.loads(_b64d(token).decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise PrivateEnvError("malformed private env bundle") from e
    if not isinstance(env, dict) or env.get("v") != 1 or env.get("alg") != "AES-256-GCM":
        raise PrivateEnvError("unsupported private env envelope")
    nonce, blob = _b64d(env.get("nonce", "")), _b64d(env.get("ct", ""))
    if len(nonce) != 12 or len(blob) < 16:
        raise PrivateEnvError("malformed private env bundle")
    try:
        pt = aes_gcm_decrypt(k, nonce, blob[:-16], blob[-16:], AAD)
        data = json.loads(pt.decode("utf-8"))
    except (EncryptionError, UnicodeDecodeError, ValueError) as e:
        raise PrivateEnvError("private env bundle authentication failed") from e
    if not isinstance(data, dict):
        raise PrivateEnvError("private env bundle must contain an object")
    return {k2: v for k2, v in data.items() if k2 in ALLOWED_NAMES and isinstance(v, str)}


def load_private_env() -> dict:
    """Return the decrypted bundle values (cached per bundle/key signature). {} when unset or undecryptable (fail closed, never raises)."""
    token = os.environ.get(BUNDLE_ENV, "").strip()
    if not token:
        return {}
    key = _master_key()
    sig = (token, key)
    with _lock:
        if _cache["sig"] == sig:
            return dict(_cache["values"])
        values, status = {}, "ok"
        if key is None:
            status = "no_master_key"
        else:
            try:
                values = decrypt_private_env(token, key)
            except PrivateEnvError:
                values, status = {}, "decrypt_failed"
        _cache.update(sig=sig, values=values, status=status)
        return dict(values)


def private_env_status() -> dict:
    """Non-secret status: whether a bundle is configured, and how many whitelisted names it provides."""
    vals = load_private_env()
    configured = bool(os.environ.get(BUNDLE_ENV, "").strip())
    return {"configured": configured, "status": _cache["status"] if configured else "unset", "names_loaded": len(vals),
            "master_key_source": ("env" if os.environ.get(MASTER_KEY_ENV, "").strip() else ("local_key_file" if _LOCAL_KEY.is_file() else "none"))}


LOCAL_PRIVATE_ENV_FILE = Path(__file__).resolve().parents[1] / ".env.private"   # t288u: local-only (0600, gitignored, never exported)
LOCAL_PRIVATE_ENV_FILE_ENV = "ENCREAZE_PRIVATE_ENV_FILE"   # optional override of the local file path (tests point it at a temp path)


def _local_private_env_path() -> Path:
    override = os.environ.get(LOCAL_PRIVATE_ENV_FILE_ENV, "").strip()
    return Path(override) if override else LOCAL_PRIVATE_ENV_FILE


def load_local_private_file() -> dict:
    """t288u: read whitelisted KEY=VALUE lines from the local .env.private file (if present). Never logs or returns values elsewhere.
    Only ALLOWED_NAMES are accepted, so the file can never arm mainnet or change unrelated settings."""
    out: dict = {}
    try:
        path = _local_private_env_path()
        if not path.is_file():
            return out
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip().removeprefix("export ").strip()
            v = v.strip().strip('"').strip("'")
            if k in ALLOWED_NAMES and v:
                out[k] = v
    except (OSError, UnicodeDecodeError):
        return {}
    return out


def get_private(name: str, default: str = "") -> str:
    """Individual environment variable wins when set and non-empty; otherwise the local .env.private file (t288u);
    otherwise the private encrypted bundle; otherwise default."""
    v = os.environ.get(name, "")
    if isinstance(v, str) and v.strip():
        return v.strip()
    if name in ALLOWED_NAMES:
        fv = load_local_private_file().get(name, "")
        if fv:
            return fv
    bv = load_private_env().get(name, "")
    return bv.strip() if isinstance(bv, str) and bv.strip() else default
