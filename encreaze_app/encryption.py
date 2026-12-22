"""t240u: zeropointEncryption — authenticated encryption at rest (AES-256-GCM via OpenSSL libcrypto.so.3).

Strictly noncustodial: ENCREAZE never creates, receives or stores wallet private keys or seed phrases.
zeropointEncryption protects local account/wallet metadata records on disk with a 256-bit key stored at
<accounts_dir>/.zpe.key (mode 0600, never printed, logged, echoed or included in manifests/backups).
Passwords remain PBKDF2-HMAC-SHA256 hashed in auth.py."""
from __future__ import annotations

import base64
import ctypes
import ctypes.util
import json
import os
import threading
from pathlib import Path

KEY_FILENAME = ".zpe.key"
NONCE_LEN = 12
TAG_LEN = 16
KEY_LEN = 32
EVP_CTRL_GCM_SET_IVLEN = 0x9
EVP_CTRL_GCM_GET_TAG = 0x10
EVP_CTRL_GCM_SET_TAG = 0x11


class EncryptionError(Exception):
    pass


def _load_libcrypto():
    name = ctypes.util.find_library("crypto") or "libcrypto.so.3"
    lib = ctypes.CDLL(name)
    lib.EVP_CIPHER_CTX_new.restype = ctypes.c_void_p
    lib.EVP_CIPHER_CTX_free.argtypes = [ctypes.c_void_p]
    lib.EVP_aes_256_gcm.restype = ctypes.c_void_p

    lib.EVP_EncryptInit_ex.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
    lib.EVP_EncryptInit_ex.restype = ctypes.c_int
    lib.EVP_EncryptUpdate.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_int), ctypes.c_char_p, ctypes.c_int]
    lib.EVP_EncryptUpdate.restype = ctypes.c_int
    lib.EVP_EncryptFinal_ex.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_int)]
    lib.EVP_EncryptFinal_ex.restype = ctypes.c_int

    lib.EVP_DecryptInit_ex.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
    lib.EVP_DecryptInit_ex.restype = ctypes.c_int
    lib.EVP_DecryptUpdate.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_int), ctypes.c_char_p, ctypes.c_int]
    lib.EVP_DecryptUpdate.restype = ctypes.c_int
    lib.EVP_DecryptFinal_ex.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_int)]
    lib.EVP_DecryptFinal_ex.restype = ctypes.c_int

    lib.EVP_CIPHER_CTX_ctrl.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
    lib.EVP_CIPHER_CTX_ctrl.restype = ctypes.c_int
    return lib


_LIB = _load_libcrypto()


def aes_gcm_encrypt(key: bytes, plaintext: bytes, aad: bytes = b"") -> tuple[bytes, bytes, bytes]:
    """Encrypt plaintext with AES-256-GCM. Returns (nonce, ciphertext, tag)."""
    if len(key) != KEY_LEN:
        raise EncryptionError("key must be 32 bytes")
    nonce = os.urandom(NONCE_LEN)
    ctx = _LIB.EVP_CIPHER_CTX_new()
    if not ctx:
        raise EncryptionError("EVP_CIPHER_CTX_new failed")
    try:
        if _LIB.EVP_EncryptInit_ex(ctx, _LIB.EVP_aes_256_gcm(), None, None, None) != 1:
            raise EncryptionError("EVP_EncryptInit_ex cipher failed")
        if _LIB.EVP_CIPHER_CTX_ctrl(ctx, EVP_CTRL_GCM_SET_IVLEN, NONCE_LEN, None) != 1:
            raise EncryptionError("EVP_CTRL_GCM_SET_IVLEN failed")
        if _LIB.EVP_EncryptInit_ex(ctx, None, None, key, nonce) != 1:
            raise EncryptionError("EVP_EncryptInit_ex key/iv failed")
        out_len = ctypes.c_int(0)
        if aad:
            if _LIB.EVP_EncryptUpdate(ctx, None, ctypes.byref(out_len), aad, len(aad)) != 1:
                raise EncryptionError("EVP_EncryptUpdate aad failed")
        out_buf = ctypes.create_string_buffer(len(plaintext) + 16)
        if plaintext:
            if _LIB.EVP_EncryptUpdate(ctx, out_buf, ctypes.byref(out_len), plaintext, len(plaintext)) != 1:
                raise EncryptionError("EVP_EncryptUpdate plaintext failed")
        written = out_len.value
        final_len = ctypes.c_int(0)
        tail = ctypes.create_string_buffer(16)
        if _LIB.EVP_EncryptFinal_ex(ctx, tail, ctypes.byref(final_len)) != 1:
            raise EncryptionError("EVP_EncryptFinal_ex failed")
        ct = out_buf.raw[:written] + tail.raw[:final_len.value]
        tag_buf = ctypes.create_string_buffer(TAG_LEN)
        if _LIB.EVP_CIPHER_CTX_ctrl(ctx, EVP_CTRL_GCM_GET_TAG, TAG_LEN, tag_buf) != 1:
            raise EncryptionError("EVP_CTRL_GCM_GET_TAG failed")
        return nonce, ct, tag_buf.raw
    finally:
        _LIB.EVP_CIPHER_CTX_free(ctx)


def aes_gcm_decrypt(key: bytes, nonce: bytes, ciphertext: bytes, tag: bytes, aad: bytes = b"") -> bytes:
    """Decrypt and authenticate AES-256-GCM ciphertext. Raises EncryptionError on tamper/mismatch."""
    if len(key) != KEY_LEN or len(nonce) != NONCE_LEN or len(tag) != TAG_LEN:
        raise EncryptionError("invalid key, nonce, or tag length")
    ctx = _LIB.EVP_CIPHER_CTX_new()
    if not ctx:
        raise EncryptionError("EVP_CIPHER_CTX_new failed")
    try:
        if _LIB.EVP_DecryptInit_ex(ctx, _LIB.EVP_aes_256_gcm(), None, None, None) != 1:
            raise EncryptionError("EVP_DecryptInit_ex cipher failed")
        if _LIB.EVP_CIPHER_CTX_ctrl(ctx, EVP_CTRL_GCM_SET_IVLEN, NONCE_LEN, None) != 1:
            raise EncryptionError("EVP_CTRL_GCM_SET_IVLEN failed")
        if _LIB.EVP_DecryptInit_ex(ctx, None, None, key, nonce) != 1:
            raise EncryptionError("EVP_DecryptInit_ex key/iv failed")
        out_len = ctypes.c_int(0)
        if aad:
            if _LIB.EVP_DecryptUpdate(ctx, None, ctypes.byref(out_len), aad, len(aad)) != 1:
                raise EncryptionError("EVP_DecryptUpdate aad failed")
        out_buf = ctypes.create_string_buffer(len(ciphertext) + 16)
        if ciphertext:
            if _LIB.EVP_DecryptUpdate(ctx, out_buf, ctypes.byref(out_len), ciphertext, len(ciphertext)) != 1:
                raise EncryptionError("EVP_DecryptUpdate ciphertext failed")
        written = out_len.value
        tag_buf = ctypes.create_string_buffer(tag, TAG_LEN)
        if _LIB.EVP_CIPHER_CTX_ctrl(ctx, EVP_CTRL_GCM_SET_TAG, TAG_LEN, tag_buf) != 1:
            raise EncryptionError("EVP_CTRL_GCM_SET_TAG failed")
        final_len = ctypes.c_int(0)
        tail = ctypes.create_string_buffer(16)
        if _LIB.EVP_DecryptFinal_ex(ctx, tail, ctypes.byref(final_len)) != 1:
            raise EncryptionError("authentication tag verification failed")
        return out_buf.raw[:written] + tail.raw[:final_len.value]
    finally:
        _LIB.EVP_CIPHER_CTX_free(ctx)


class ZeroPointEncryption:
    """Local AES-256-GCM at-rest encryption manager with 0600 key file in accounts/."""

    def __init__(self, key_dir: Path | str):
        self.dir = Path(key_dir)
        self.key_path = self.dir / KEY_FILENAME
        self._lock = threading.Lock()
        self._key: bytes | None = None
        self._key_source: str = "env" if os.environ.get("ENCREAZE_ZPE_KEY", "").strip() else "file"

    @staticmethod
    def _decode_env_key(raw_str: str) -> bytes:
        raw = raw_str.strip().encode("ascii")
        padded = raw + b"=" * (-len(raw) % 4)
        try:
            key = base64.urlsafe_b64decode(padded)
        except Exception as e:
            raise EncryptionError("ENCREAZE_ZPE_KEY is not valid base64") from e
        if len(key) != KEY_LEN:
            raise EncryptionError("ENCREAZE_ZPE_KEY must decode to exactly 32 bytes")
        return key

    def _write_key_file(self, key: bytes) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.dir, 0o700)
        except OSError:
            pass
        encoded = base64.urlsafe_b64encode(key)
        tmp = self.key_path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(encoded)
        os.replace(tmp, self.key_path)
        try:
            os.chmod(self.key_path, 0o600)
        except OSError:
            pass

    def _ensure_key(self) -> bytes:
        with self._lock:
            env_raw = os.environ.get("ENCREAZE_ZPE_KEY", "").strip()
            if env_raw:
                key = self._decode_env_key(env_raw)
                self._key = key
                self._key_source = "env"
                # Best-effort sync to 0600 key file so local helpers stay consistent on restarts
                try:
                    existing = self.key_path.read_bytes().strip() if self.key_path.exists() else b""
                    if existing != base64.urlsafe_b64encode(key):
                        self._write_key_file(key)
                    else:
                        os.chmod(self.key_path, 0o600)
                except OSError:
                    pass
                return key
            if self._key is not None:
                return self._key
            self.dir.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(self.dir, 0o700)
            except OSError:
                pass
            if self.key_path.exists():
                raw = self.key_path.read_bytes().strip()
                key = base64.urlsafe_b64decode(raw + b"=" * (-len(raw) % 4))
                if len(key) != KEY_LEN:
                    raise EncryptionError("corrupt local encryption key")
                try:
                    os.chmod(self.key_path, 0o600)
                except OSError:
                    pass
                self._key = key
                self._key_source = "file"
                return key
            key = os.urandom(KEY_LEN)
            self._write_key_file(key)
            self._key = key
            self._key_source = "file"
            return key

    def encrypt_json(self, obj, aad: str = "encreaze:zpe:v1") -> dict:
        key = self._ensure_key()
        pt = json.dumps(obj, separators=(",", ":"), sort_keys=True).encode("utf-8")
        nonce, ct, tag = aes_gcm_encrypt(key, pt, aad.encode("utf-8"))
        return {
            "zpe_v": 1,
            "alg": "AES-256-GCM",
            "n": base64.b64encode(nonce).decode("ascii"),
            "c": base64.b64encode(ct).decode("ascii"),
            "t": base64.b64encode(tag).decode("ascii"),
        }

    def decrypt_json(self, env: dict, aad: str = "encreaze:zpe:v1"):
        if not isinstance(env, dict) or env.get("zpe_v") != 1 or env.get("alg") != "AES-256-GCM":
            raise EncryptionError("invalid zeropointEncryption envelope")
        key = self._ensure_key()
        nonce = base64.b64decode(env["n"])
        ct = base64.b64decode(env["c"])
        tag = base64.b64decode(env["t"])
        pt = aes_gcm_decrypt(key, nonce, ct, tag, aad.encode("utf-8"))
        return json.loads(pt.decode("utf-8"))

    def status(self) -> dict:
        env_set = bool(os.environ.get("ENCREAZE_ZPE_KEY", "").strip())
        exists = self.key_path.exists()
        mode = oct(self.key_path.stat().st_mode & 0o777) if exists else None
        return {
            "enabled": True,
            "name": "zeropointEncryption",
            "algorithm": "AES-256-GCM (OpenSSL EVP)",
            "key_present": exists or env_set,
            "key_source": "env" if env_set else "file",
            "survives_ephemeral_restart": env_set,
            "key_mode": mode,
            "key_mode_ok": (mode == "0o600") if exists else True,
            "noncustodial": True,
            "stores_wallet_keys": False,
            "passwords_hashed": "PBKDF2-HMAC-SHA256 (600,000 iterations)",
        }


AtRestCipher = ZeroPointEncryption
