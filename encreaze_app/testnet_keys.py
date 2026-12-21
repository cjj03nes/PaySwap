"""t244u: signing for the EPHEMERAL TESTNET-ONLY desk keypairs (TESTNET_ONLY_ZERO_VALUE).

These keys exist only to sign free-testnet smoke transactions on Stellar Testnet, Solana Devnet and Ethereum Sepolia. They are created here,
stored encrypted at rest (zeropointEncryption AES-256-GCM, t248u) in accounts/.testnet-keys.json (mode 0600, excluded from the release manifest and backups) and are never printed, logged or returned by any
API. They are NOT user keys: user accounts stay noncustodial (keys in the browser). No mainnet key or user key is ever loaded here.

Primitives: OpenSSL libcrypto via ctypes (ed25519 + secp256k1, as encreaze_app/encryption.py already does for AES-GCM); Keccak-256 and base58/strkey
helpers from encreaze_app/noncustodial.py. Standard library otherwise."""
from __future__ import annotations

import base64
import ctypes
import ctypes.util
import json
import os
import threading
from pathlib import Path

from . import config as C
from .noncustodial import b58encode, crc16xmodem, keccak256

KEYS_PATH = C.ROOT / "accounts" / ".testnet-keys.json"
LABEL = "TESTNET_ONLY_ZERO_VALUE"

_lib = ctypes.CDLL(ctypes.util.find_library("crypto") or "libcrypto.so.3")
_lib.EVP_PKEY_Q_keygen.restype = ctypes.c_void_p
_lib.EVP_PKEY_Q_keygen.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p]
_lib.EVP_PKEY_get_raw_public_key.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_size_t)]
_lib.EVP_PKEY_get_raw_private_key.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_size_t)]
_lib.EVP_PKEY_new_raw_private_key.restype = ctypes.c_void_p
_lib.EVP_PKEY_new_raw_private_key.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t]
_lib.EVP_MD_CTX_new.restype = ctypes.c_void_p
_lib.EVP_DigestSignInit.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
_lib.EVP_DigestSign.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_size_t), ctypes.c_char_p, ctypes.c_size_t]
_lib.EVP_PKEY_CTX_new_from_name.restype = ctypes.c_void_p
_lib.EVP_PKEY_CTX_new_from_name.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
_lib.EVP_PKEY_keygen_init.argtypes = [ctypes.c_void_p]
_lib.EVP_PKEY_CTX_set_group_name.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
_lib.EVP_PKEY_keygen.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
_lib.EVP_PKEY_get_octet_string_param.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
_lib.EVP_PKEY_get_bn_param.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p)]
_lib.BN_bn2binpad.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
_lib.EVP_PKEY_CTX_new_from_pkey.restype = ctypes.c_void_p
_lib.EVP_PKEY_CTX_new_from_pkey.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p]
_lib.EVP_PKEY_fromdata_init.argtypes = [ctypes.c_void_p]
_lib.EVP_PKEY_fromdata.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p), ctypes.c_int, ctypes.c_void_p]
_lib.OSSL_PARAM_BLD_new.restype = ctypes.c_void_p
_lib.OSSL_PARAM_BLD_push_utf8_string.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_size_t]
_lib.OSSL_PARAM_BLD_push_BN.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_void_p]
_lib.OSSL_PARAM_BLD_push_octet_string.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_size_t]
_lib.OSSL_PARAM_BLD_to_param.restype = ctypes.c_void_p
_lib.OSSL_PARAM_BLD_to_param.argtypes = [ctypes.c_void_p]
_lib.BN_bin2bn.restype = ctypes.c_void_p
_lib.BN_bin2bn.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p]
_lib.EVP_PKEY_sign_init.argtypes = [ctypes.c_void_p]
_lib.EVP_PKEY_sign.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_size_t), ctypes.c_char_p, ctypes.c_size_t]
_lib.EVP_PKEY_free.argtypes = [ctypes.c_void_p]
_lib.EVP_PKEY_CTX_free.argtypes = [ctypes.c_void_p]
_lib.EVP_MD_CTX_free.argtypes = [ctypes.c_void_p]
_lib.OSSL_PARAM_BLD_free.argtypes = [ctypes.c_void_p]
_lib.OSSL_PARAM_free.argtypes = [ctypes.c_void_p]
_lib.BN_free.argtypes = [ctypes.c_void_p]
_EVP_PKEY_KEYPAIR = 0x87   # private + public + domain parameters (OpenSSL 3 key-pair import)


# ---- ed25519 -----------------------------------------------------------------------------------------------------------------------------
def ed25519_generate() -> tuple[bytes, bytes]:
    pk = _lib.EVP_PKEY_Q_keygen(None, None, b"ED25519")
    try:
        pub, prv = ctypes.create_string_buffer(32), ctypes.create_string_buffer(32)
        n1, n2 = ctypes.c_size_t(32), ctypes.c_size_t(32)
        if not pk or _lib.EVP_PKEY_get_raw_public_key(pk, pub, ctypes.byref(n1)) != 1 or _lib.EVP_PKEY_get_raw_private_key(pk, prv, ctypes.byref(n2)) != 1:
            raise RuntimeError("ed25519 key generation failed")
        return prv.raw[:32], pub.raw[:32]
    finally:
        if pk:
            _lib.EVP_PKEY_free(pk)


def ed25519_public(seed: bytes) -> bytes:
    pk = _lib.EVP_PKEY_new_raw_private_key(1087, None, seed, 32)       # EVP_PKEY_ED25519
    try:
        pub = ctypes.create_string_buffer(32)
        n = ctypes.c_size_t(32)
        if not pk or _lib.EVP_PKEY_get_raw_public_key(pk, pub, ctypes.byref(n)) != 1:
            raise RuntimeError("ed25519 public key derivation failed")
        return pub.raw[:32]
    finally:
        if pk:
            _lib.EVP_PKEY_free(pk)


def ed25519_sign(seed: bytes, msg: bytes) -> bytes:
    pk = _lib.EVP_PKEY_new_raw_private_key(1087, None, seed, 32)
    ctx = _lib.EVP_MD_CTX_new()
    try:
        if not pk or not ctx or _lib.EVP_DigestSignInit(ctx, None, None, None, pk) != 1:
            raise RuntimeError("ed25519 sign init failed")
        sig = ctypes.create_string_buffer(64)
        sl = ctypes.c_size_t(64)
        if _lib.EVP_DigestSign(ctx, sig, ctypes.byref(sl), msg, len(msg)) != 1:
            raise RuntimeError("ed25519 sign failed")
        return sig.raw[:64]
    finally:
        if ctx:
            _lib.EVP_MD_CTX_free(ctx)
        if pk:
            _lib.EVP_PKEY_free(pk)


# ---- secp256k1 ---------------------------------------------------------------------------------------------------------------------------
def _ec_pub_uncompressed(pk) -> bytes:
    b = ctypes.create_string_buffer(65)
    n = ctypes.c_size_t()
    if _lib.EVP_PKEY_get_octet_string_param(pk, b"pub", b, 65, ctypes.byref(n)) != 1 or n.value != 65:
        raise RuntimeError("secp256k1 public key export failed")
    return b.raw[:65]


def secp_generate() -> tuple[bytes, bytes]:
    ctx = _lib.EVP_PKEY_CTX_new_from_name(None, b"EC", None)
    pk = ctypes.c_void_p()
    bn = ctypes.c_void_p()
    try:
        _lib.EVP_PKEY_keygen_init(ctx)
        _lib.EVP_PKEY_CTX_set_group_name(ctx, b"secp256k1")
        if _lib.EVP_PKEY_keygen(ctx, ctypes.byref(pk)) != 1:
            raise RuntimeError("secp256k1 key generation failed")
        _lib.EVP_PKEY_get_bn_param(pk, b"priv", ctypes.byref(bn))
        pb = ctypes.create_string_buffer(32)
        _lib.BN_bn2binpad(bn, pb, 32)
        return pb.raw[:32], _ec_pub_uncompressed(pk)
    finally:
        if bn.value:
            _lib.BN_free(bn)
        if pk.value:
            _lib.EVP_PKEY_free(pk)
        if ctx:
            _lib.EVP_PKEY_CTX_free(ctx)


def _ec_from_priv(priv: bytes):
    q = _mul(int.from_bytes(priv, "big"), _G)
    pub = b"\x04" + q[0].to_bytes(32, "big") + q[1].to_bytes(32, "big")
    ctx = _lib.EVP_PKEY_CTX_new_from_name(None, b"EC", None)
    bld = None
    bn = None
    params = None
    try:
        if not ctx or _lib.EVP_PKEY_fromdata_init(ctx) != 1:
            raise RuntimeError("fromdata init failed")
        bld = _lib.OSSL_PARAM_BLD_new()
        _lib.OSSL_PARAM_BLD_push_utf8_string(bld, b"group", b"secp256k1", 0)
        bn = _lib.BN_bin2bn(priv, 32, None)
        _lib.OSSL_PARAM_BLD_push_BN(bld, b"priv", bn)
        _lib.OSSL_PARAM_BLD_push_octet_string(bld, b"pub", pub, len(pub))
        params = _lib.OSSL_PARAM_BLD_to_param(bld)
        pk = ctypes.c_void_p()
        if _lib.EVP_PKEY_fromdata(ctx, ctypes.byref(pk), _EVP_PKEY_KEYPAIR, params) != 1:
            raise RuntimeError("secp256k1 private key import failed")
        return pk
    finally:
        if params:
            _lib.OSSL_PARAM_free(params)
        if bn:
            _lib.BN_free(bn)
        if bld:
            _lib.OSSL_PARAM_BLD_free(bld)
        if ctx:
            _lib.EVP_PKEY_CTX_free(ctx)


def secp_public(priv: bytes) -> bytes:
    pk = _ec_from_priv(priv)
    try:
        return _ec_pub_uncompressed(pk)
    finally:
        if pk and pk.value:
            _lib.EVP_PKEY_free(pk)


def _der_to_rs(der: bytes) -> tuple[int, int]:
    if der[0] != 0x30:
        raise ValueError("bad DER signature")
    i = 2 if der[1] < 0x80 else 3
    if der[i] != 0x02:
        raise ValueError("bad DER signature")
    lr = der[i + 1]
    r = int.from_bytes(der[i + 2:i + 2 + lr], "big")
    j = i + 2 + lr
    if der[j] != 0x02:
        raise ValueError("bad DER signature")
    ls = der[j + 1]
    s = int.from_bytes(der[j + 2:j + 2 + ls], "big")
    return r, s


SECP_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141


def secp_sign_digest(priv: bytes, digest32: bytes) -> tuple[int, int, int]:
    """ECDSA over a 32-byte digest. Returns (r, s, y_parity) with low-s; y_parity is the recovery id found by matching the public key."""
    pk = _ec_from_priv(priv)
    pctx = None
    try:
        want = _ec_pub_uncompressed(pk)
        pctx = _lib.EVP_PKEY_CTX_new_from_pkey(None, pk, None)
        if not pctx or _lib.EVP_PKEY_sign_init(pctx) != 1:
            raise RuntimeError("sign init failed")
        sl = ctypes.c_size_t()
        _lib.EVP_PKEY_sign(pctx, None, ctypes.byref(sl), digest32, 32)
        sig = ctypes.create_string_buffer(sl.value)
        if _lib.EVP_PKEY_sign(pctx, sig, ctypes.byref(sl), digest32, 32) != 1:
            raise RuntimeError("secp256k1 sign failed")
        r, s = _der_to_rs(sig.raw[:sl.value])
    finally:
        if pctx:
            _lib.EVP_PKEY_CTX_free(pctx)
        if pk and pk.value:
            _lib.EVP_PKEY_free(pk)
    if s > SECP_N // 2:
        s = SECP_N - s
    for recid in (0, 1):
        q = ecrecover(digest32, r, s, recid)
        if q is not None and q == want:
            return r, s, recid
    raise RuntimeError("could not determine recovery id")


# curve arithmetic for public-key recovery (affine, straightforward)
_P = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F
_G = (0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798, 0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8)


def _inv(a, m):
    return pow(a % m, -1, m)


def _add(p, q):
    if p is None:
        return q
    if q is None:
        return p
    if p[0] == q[0] and (p[1] + q[1]) % _P == 0:
        return None
    if p == q:
        lam = (3 * p[0] * p[0]) * _inv(2 * p[1], _P) % _P
    else:
        lam = (q[1] - p[1]) * _inv(q[0] - p[0], _P) % _P
    x = (lam * lam - p[0] - q[0]) % _P
    return (x, (lam * (p[0] - x) - p[1]) % _P)


def _mul(k, p):
    r = None
    while k:
        if k & 1:
            r = _add(r, p)
        p = _add(p, p)
        k >>= 1
    return r


def ecrecover(digest32: bytes, r: int, s: int, recid: int) -> bytes | None:
    """Uncompressed public key (65 bytes) recovered from an ECDSA signature, or None."""
    if not (1 <= r < SECP_N and 1 <= s < SECP_N):
        return None
    x = r + (recid // 2) * SECP_N
    if x >= _P:
        return None
    y2 = (pow(x, 3, _P) + 7) % _P
    y = pow(y2, (_P + 1) // 4, _P)
    if y * y % _P != y2:
        return None
    if (y & 1) != (recid & 1):
        y = _P - y
    R = (x, y)
    z = int.from_bytes(digest32, "big")
    rinv = _inv(r, SECP_N)
    Q = _mul(rinv, _add(_mul(s, R), _mul((-z) % SECP_N, _G)))
    if Q is None:
        return None
    return b"\x04" + Q[0].to_bytes(32, "big") + Q[1].to_bytes(32, "big")


def evm_address(pub65: bytes) -> str:
    h = keccak256(pub65[1:]).hex()[-40:]
    return to_checksum("0x" + h)


def to_checksum(addr: str) -> str:
    a = addr.lower().replace("0x", "")
    h = keccak256(a.encode()).hex()
    return "0x" + "".join(ch.upper() if int(h[i], 16) >= 8 else ch for i, ch in enumerate(a))


# ---- Stellar strkey ----------------------------------------------------------------------------------------------------------------------
_B32 = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"


def _b32encode(b: bytes) -> str:
    bits = "".join(f"{x:08b}" for x in b)
    bits += "0" * ((5 - len(bits) % 5) % 5)
    return "".join(_B32[int(bits[i:i + 5], 2)] for i in range(0, len(bits), 5))


def stellar_address(pub: bytes) -> str:
    payload = bytes([6 << 3]) + pub
    crc = crc16xmodem(payload)
    return _b32encode(payload + bytes([crc & 0xFF, crc >> 8]))


def stellar_decode(addr: str) -> bytes:
    bits = "".join(f"{_B32.index(ch):05b}" for ch in addr)
    raw = bytes(int(bits[i:i + 8], 2) for i in range(0, len(bits) - len(bits) % 8, 8))
    if len(raw) != 35 or raw[0] != 6 << 3:
        raise ValueError("not a Stellar G... account address")
    payload, crc = raw[:33], raw[33:]
    c = crc16xmodem(payload)
    if crc != bytes([c & 0xFF, c >> 8]):
        raise ValueError("bad Stellar address checksum")
    return payload[1:]


# ---- key file ----------------------------------------------------------------------------------------------------------------------------
_LOCK = threading.RLock()

# t248u (audit M-3): the testnet desk key file is encrypted at rest with zeropointEncryption (AES-256-GCM, AtRestCipher) under the local
# accounts/.zpe.key. Only a non-secret format marker and the public addresses stay in clear so the desk can be recognised; every seed / private key
# lives inside the authenticated ciphertext envelope. Legacy plaintext files are migrated in place on first load, keeping the same keypairs.
KEYS_FORMAT = "encreaze-testnet-keys-zpe-v1"
KEYS_AAD = "encreaze:testnet-keys:v1"
_SECRET_FIELDS = ("seed_b64", "priv_b64")


def _cipher(path: Path):
    from .encryption import AtRestCipher
    return AtRestCipher(path.parent)


def is_encrypted_envelope(d) -> bool:
    return isinstance(d, dict) and d.get("format") == KEYS_FORMAT and isinstance(d.get("zpe"), dict)


def _has_plaintext_secret(d) -> bool:
    if not isinstance(d, dict):
        return False
    for v in d.values():
        if isinstance(v, dict) and any(f in v for f in _SECRET_FIELDS):
            return True
    return any(f in d for f in _SECRET_FIELDS)


def _envelope(d: dict, path: Path) -> dict:
    env = {
        "format": KEYS_FORMAT,
        "label": d.get("label", LABEL),
        "at_rest": "zeropointEncryption AES-256-GCM (accounts/.zpe.key); decrypted in memory only",
        "public": {k: v["public"] for k, v in d.items() if isinstance(v, dict) and "public" in v},
        "zpe": _cipher(path).encrypt_json(d, aad=KEYS_AAD),
    }
    return env


def _write_keys(d: dict, path: Path) -> None:
    """Write the key dict ENCRYPTED (never plaintext)."""
    env = _envelope(d, path)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(env, f)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def _read_keys(path: Path) -> tuple[dict, bool]:
    """Return (decrypted key dict, was_plaintext_legacy). Never regenerates keys when a file exists but cannot be read."""
    from .encryption import EncryptionError
    raw = json.loads(path.read_text())
    if is_encrypted_envelope(raw):
        try:
            d = _cipher(path).decrypt_json(raw["zpe"], aad=KEYS_AAD)
        except (EncryptionError, KeyError, ValueError) as e:
            raise RuntimeError("testnet key file could not be decrypted (wrong .zpe.key or tampered file); refusing to overwrite it") from e
        if not isinstance(d, dict):
            raise RuntimeError("testnet key file decrypted to an unexpected shape; refusing to overwrite it")
        return d, False
    if isinstance(raw, dict) and raw.get("zpe_v") == 1:
        raise RuntimeError("unknown encrypted testnet key file format; refusing to overwrite it")
    return raw, True


def load_or_create_keys(path: Path | None = None) -> dict:
    """Load (or create once) the ephemeral testnet-only desk keys. Returns the decrypted dict for internal signing use only.
    The file on disk is always the zeropointEncryption envelope (0600)."""
    path = Path(path or KEYS_PATH)
    with _LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
        legacy = False
        if path.exists():
            d, legacy = _read_keys(path)
            os.chmod(path, 0o600)
            if not legacy and all(k in d for k in ("stellar_source", "stellar_destination", "solana_desk", "sepolia_desk")):
                return d
        else:
            d = {}
        if not isinstance(d, dict):
            raise RuntimeError("testnet key file has an unexpected shape; refusing to overwrite it")
        d.setdefault("label", LABEL)
        d.setdefault("purpose", "ephemeral testnet-only desk signers for ENCREAZE testnet smoke transactions; zero real value; never mainnet; not a user key")
        for name in ("stellar_source", "stellar_destination"):
            if name not in d:
                seed, pub = ed25519_generate()
                d[name] = {"seed_b64": base64.b64encode(seed).decode(), "public": stellar_address(pub)}
        if "solana_desk" not in d:
            seed, pub = ed25519_generate()
            d["solana_desk"] = {"seed_b64": base64.b64encode(seed).decode(), "public": b58encode(pub)}
        if "solana_recipient" not in d:
            _, pub = ed25519_generate()          # receive-only: the secret is discarded
            d["solana_recipient"] = {"public": b58encode(pub), "note": "receive-only testnet address (no secret kept)"}
        if "sepolia_desk" not in d:
            prv, pub = secp_generate()
            d["sepolia_desk"] = {"priv_b64": base64.b64encode(prv).decode(), "public": evm_address(pub)}
        if "sepolia_recipient" not in d:
            _, pub = secp_generate()
            d["sepolia_recipient"] = {"public": evm_address(pub), "note": "receive-only testnet address (no secret kept)"}
        _write_keys(d, path)
        return d


def migrate_keys_at_rest(path: Path | None = None) -> dict:
    """Encrypt a legacy plaintext key file in place (same keypairs). Returns a status dict without any secret."""
    path = Path(path or KEYS_PATH)
    before = json.loads(path.read_text()) if path.exists() else None
    was_plain = before is not None and not is_encrypted_envelope(before)
    d = load_or_create_keys(path)
    after = json.loads(path.read_text())
    return {"migrated_from_plaintext": was_plain, "encrypted_at_rest": is_encrypted_envelope(after),
            "plaintext_secret_on_disk": _has_plaintext_secret(after) or any(f in json.dumps(after) for f in _SECRET_FIELDS),
            "file_mode": oct(path.stat().st_mode & 0o777), "public": {k: v["public"] for k, v in d.items() if isinstance(v, dict) and "public" in v}}


def public_addresses(path: Path | None = None) -> dict:
    d = load_or_create_keys(path)
    return {k: v["public"] for k, v in d.items() if isinstance(v, dict) and "public" in v}


def seed_of(d: dict, name: str) -> bytes:
    return base64.b64decode(d[name]["seed_b64"])


def priv_of(d: dict, name: str) -> bytes:
    return base64.b64decode(d[name]["priv_b64"])
