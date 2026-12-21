"""t228u: ENCREAZE is a NONCUSTODIAL wallet. The server never creates, receives, stores, logs or returns a private key, seed, recovery phrase or wallet
master secret. It stores PUBLIC addresses only.

  * Keys are created in the wallet owner's browser (web/static/ncwallet.js: crypto.getRandomValues -> 64-byte HD seed -> BIP32/BIP44 secp256k1 and
    SLIP-0010 ed25519 at the public paths from hdwallet.specs()). The seed stays in the browser; the owner keeps an encrypted backup file that the
    browser encrypts (PBKDF2-SHA256 600k -> AES-256-GCM) and downloads. Nothing about the backup is uploaded.
  * Registration: the browser sends {addresses: [{id, address}], proof: {chain: "solana", address, signature, alg: "ed25519"}}. The server
      - refuses the whole request (400 SECRET_REFUSED, nothing stored or echoed) when any field name or value looks like key material,
      - accepts only the exact address ids it lists, and fills kind / path / chain / role from ITS OWN public spec (client paths are ignored),
      - checks every address's format (Solana base58 32 bytes, EVM 0x + 40 hex, Bitcoin P2PKH base58check, Stellar/Pi strkey with CRC16),
      - refuses repeats (inside the wallet, against every address any account ever registered, the owner / desk / project addresses and every
        connected wallet), and
      - verifies an ed25519 signature by the Solana chain address over a one-time, account-bound, 10-minute challenge (proof that the browser
        holding the key controls that address).
    The server cannot prove that the other addresses come from the same seed (it never sees the seed); they are the browser's own derivation.
  * t231u (closes the t230u address-squatting finding): EVERY other address must also carry its own signature over the same one-time challenge,
    made in the browser with that address's own key: ed25519 for Stellar / Pi (verified against the strkey's public key), secp256k1 ECDSA over
    SHA-256(challenge) for EVM and Bitcoin (the browser sends the compressed PUBLIC key; the server checks the signature, then that keccak-256 /
    hash160 of that public key IS the registered address). Only public keys and signatures are sent; a key is never sent or stored. Without a
    valid signature for every address, nothing is stored (400 ADDRESS_PROOFS_REQUIRED / BAD_ADDRESS_PROOF), so nobody can register a public address
    whose key they do not hold.
  * Legacy (t208u-t227u) server-generated wallets: a pre-t228u accounts/wallets.json holding AES-256-GCM ciphertext is never read for key material,
    never decrypted and never exported by this module; it is reported (count only) and left unused. The live accounts folder was empty at t228u.
PAPER mode: nothing here signs, sends or broadcasts. zeropointLuck is never key material."""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from . import config as C
from . import interop as I

# ---- key-material refusal ------------------------------------------------------------------------------------------------------------
SECRET_NAME = re.compile(r"seed|mnemonic|recovery|private|priv_?key|secret|xprv|keystore|keypair|passphrase|wif|master_?key|signing_?key|backup", re.I)
MAX_DEPTH = 6


class NCError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def find_secret(obj, depth: int = 0, names: bool = True) -> str | None:
    """Why a request body looks like it carries key material (None when it does not). Field NAMES and every string VALUE are checked.
    The reason never contains the input."""
    if depth > MAX_DEPTH:
        return "nested too deeply"
    if isinstance(obj, dict):
        for k, v in obj.items():
            if names and SECRET_NAME.search(str(k)):
                return "has a field named like key material (" + ("seed / recovery phrase" if re.search(r"seed|mnemonic|recovery", str(k), re.I) else "private key / secret") + ")"
            why = find_secret(v, depth + 1, names)
            if why:
                return why
    elif isinstance(obj, (list, tuple)):
        if len(obj) >= 32 and all(isinstance(x, int) and 0 <= x <= 255 for x in obj):
            return "looks like a key byte array"
        for v in obj:
            why = find_secret(v, depth + 1, names)
            if why:
                return why
    elif isinstance(obj, str):
        return I.looks_secret(obj)
    return None


def refuse_secrets(body, names: bool = True) -> None:
    """Raise NCError(400, SECRET_REFUSED) when find_secret finds key material in a request body; the value is never logged or echoed."""
    why = find_secret(body, names=names)
    if why:
        raise NCError(400, "SECRET_REFUSED", f"refused and not stored: the request {why}. ENCREAZE is noncustodial: your keys stay in your browser. "
                                             "Never send a seed phrase, private key or backup file to the server.")


# ---- public address checks -----------------------------------------------------------------------------------------------------------
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
B32 = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"


def b58decode(s: str) -> bytes | None:
    """Bitcoin/Solana base58 decode; None for an empty or non-base58 string."""
    if not s or any(ch not in B58 for ch in s):
        return None
    n = 0
    for ch in s:
        n = n * 58 + B58.index(ch)
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    return b"\x00" * (len(s) - len(s.lstrip("1"))) + raw


def b58encode(b: bytes) -> str:
    """Bitcoin/Solana base58 encode (leading zero bytes become '1')."""
    n, out = int.from_bytes(b, "big"), ""
    while n:
        n, r = divmod(n, 58)
        out = B58[r] + out
    return "1" * (len(b) - len(b.lstrip(b"\x00"))) + out


def crc16xmodem(b: bytes) -> int:
    """CRC16-XModem, the checksum of a Stellar / Pi strkey address."""
    crc = 0
    for x in b:
        crc ^= x << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def solana_pub(a: str) -> bytes | None:
    """The 32 public-key bytes of a Solana address, or None when it is not a valid address."""
    raw = b58decode(a) if isinstance(a, str) and 32 <= len(a) <= 44 else None
    return raw if raw and len(raw) == 32 else None


def valid_address(kind: str, a) -> bool:
    """Format check of a PUBLIC address for its kind (evm, bitcoin, solana, stellar). Never accepts key material."""
    if not isinstance(a, str) or len(a) > 64:
        return False
    if kind == "solana":
        return solana_pub(a) is not None
    if kind == "evm":
        return bool(re.fullmatch(r"0x[0-9a-fA-F]{40}", a))
    if kind == "bitcoin":
        raw = b58decode(a) if 25 <= len(a) <= 35 and a.startswith("1") else None
        return bool(raw and len(raw) == 25 and raw[0] == 0 and hashlib.sha256(hashlib.sha256(raw[:21]).digest()).digest()[:4] == raw[21:])
    if kind == "stellar":
        if not re.fullmatch(r"G[A-Z2-7]{55}", a):
            return False
        bits, val, out = 0, 0, bytearray()
        for ch in a:
            val = (val << 5) | B32.index(ch)
            bits += 5
            if bits >= 8:
                out.append((val >> (bits - 8)) & 0xFF)
                bits -= 8
        if len(out) != 35 or out[0] != 6 << 3:
            return False
        c = crc16xmodem(bytes(out[:33]))
        return out[33] == (c & 0xFF) and out[34] == (c >> 8)
    return False


def norm(addr) -> str:
    """Normalized form of an address for uniqueness checks (EVM lower-case, others as given)."""
    a = str(addr or "").strip()
    return a.lower() if a.lower().startswith("0x") else a


# ---- ed25519 signature verification (RFC 8032, pure Python; public data only) ----------------------------------------------------------
_P = 2 ** 255 - 19
_L = 2 ** 252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, _P - 2, _P) % _P
_I = pow(2, (_P - 1) // 4, _P)
_BY = 4 * pow(5, _P - 2, _P) % _P


def _recover_x(y: int, sign: int):
    if y >= _P:
        return None
    x2 = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P:
        x = x * _I % _P
    if (x * x - x2) % _P:
        return None
    if (x & 1) != sign:
        x = _P - x
    return x


_BX = _recover_x(_BY, 0)
_B = (_BX, _BY, 1, _BX * _BY % _P)


def _add(p, q):
    a = (p[1] - p[0]) * (q[1] - q[0]) % _P
    b = (p[1] + p[0]) * (q[1] + q[0]) % _P
    c = 2 * p[3] * q[3] * _D % _P
    d = 2 * p[2] * q[2] % _P
    e, f, g, h = b - a, d - c, d + c, b + a
    return (e * f % _P, g * h % _P, f * g % _P, e * h % _P)


def _mul(s: int, p):
    q = (0, 1, 1, 0)
    while s:
        if s & 1:
            q = _add(q, p)
        p = _add(p, p)
        s >>= 1
    return q


def _eq(p, q) -> bool:
    return (p[0] * q[2] - q[0] * p[2]) % _P == 0 and (p[1] * q[2] - q[1] * p[2]) % _P == 0


def _decompress(b: bytes):
    if len(b) != 32:
        return None
    y = int.from_bytes(b, "little")
    sign = y >> 255
    y &= (1 << 255) - 1
    x = _recover_x(y, sign)
    return None if x is None else (x, y, 1, x * y % _P)


def ed25519_verify(pub: bytes, msg: bytes, sig: bytes) -> bool:
    """RFC 8032 ed25519 signature check in pure Python: True only when sig is pub's signature of msg."""
    if len(sig) != 64:
        return False
    a, r = _decompress(pub), _decompress(sig[:32])
    s = int.from_bytes(sig[32:], "little")
    if a is None or r is None or s >= _L:
        return False
    h = int.from_bytes(hashlib.sha512(sig[:32] + pub + msg).digest(), "little") % _L
    return _eq(_mul(s, _B), _add(r, _mul(h, a)))


# ---- the public-only registry ----------------------------------------------------------------------------------------------------------
# ---- t231u: secp256k1 ECDSA verification + keccak-256 (pure Python; public data only) ------------------------------------------------------
_SP = 2 ** 256 - 2 ** 32 - 977
_SN = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
_SG = (0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798, 0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8)


def _jdouble(P):
    if P is None or P[1] == 0:
        return None
    X, Y, Z = P
    A, B = X * X % _SP, Y * Y % _SP
    Cq = B * B % _SP
    D = 2 * ((X + B) ** 2 - A - Cq) % _SP
    E = 3 * A % _SP
    X3 = (E * E - 2 * D) % _SP
    return (X3, (E * (D - X3) - 8 * Cq) % _SP, 2 * Y * Z % _SP)


def _jadd(P, Q):
    if P is None:
        return Q
    if Q is None:
        return P
    X1, Y1, Z1 = P
    X2, Y2, Z2 = Q
    Z1Z1, Z2Z2 = Z1 * Z1 % _SP, Z2 * Z2 % _SP
    U1, U2 = X1 * Z2Z2 % _SP, X2 * Z1Z1 % _SP
    S1, S2 = Y1 * Z2 * Z2Z2 % _SP, Y2 * Z1 * Z1Z1 % _SP
    if U1 == U2:
        return _jdouble(P) if S1 == S2 else None
    H, R = (U2 - U1) % _SP, (S2 - S1) % _SP
    H2 = H * H % _SP
    H3, U1H2 = H * H2 % _SP, U1 * H2 % _SP
    X3 = (R * R - H3 - 2 * U1H2) % _SP
    return (X3, (R * (U1H2 - X3) - S1 * H3) % _SP, H * Z1 * Z2 % _SP)


def _jmul(k: int, P):
    R, Q = None, P
    while k:
        if k & 1:
            R = _jadd(R, Q)
        Q = _jdouble(Q)
        k >>= 1
    return R


def secp_decompress(pub: bytes):
    """33-byte compressed secp256k1 public key -> (x, y), or None when it is not a point on the curve."""
    if len(pub) != 33 or pub[0] not in (2, 3):
        return None
    x = int.from_bytes(pub[1:], "big")
    if x >= _SP:
        return None
    y2 = (pow(x, 3, _SP) + 7) % _SP
    y = pow(y2, (_SP + 1) // 4, _SP)
    if y * y % _SP != y2:
        return None
    if (y & 1) != (pub[0] & 1):
        y = _SP - y
    return (x, y)


def secp_verify(pub33: bytes, msg: bytes, sig64: bytes) -> bool:
    """ECDSA secp256k1 over SHA-256(msg). sig64 = r || s (32 bytes each). True only for a valid signature by that public key."""
    Q = secp_decompress(pub33)
    if Q is None or len(sig64) != 64:
        return False
    r, s = int.from_bytes(sig64[:32], "big"), int.from_bytes(sig64[32:], "big")
    if not (1 <= r < _SN and 1 <= s < _SN):
        return False
    z = int.from_bytes(hashlib.sha256(msg).digest(), "big") % _SN
    w = pow(s, _SN - 2, _SN)
    P = _jadd(_jmul(z * w % _SN, (_SG[0], _SG[1], 1)), _jmul(r * w % _SN, (Q[0], Q[1], 1)))
    if P is None:
        return False
    zi = pow(P[2], _SP - 2, _SP)
    return (P[0] * zi * zi % _SP) % _SN == r


_KRC = [0x0000000000000001, 0x0000000000008082, 0x800000000000808A, 0x8000000080008000, 0x000000000000808B, 0x0000000080000001, 0x8000000080008081,
        0x8000000000008009, 0x000000000000008A, 0x0000000000000088, 0x0000000080008009, 0x000000008000000A, 0x000000008000808B, 0x800000000000008B,
        0x8000000000008089, 0x8000000000008003, 0x8000000000008002, 0x8000000000000080, 0x000000000000800A, 0x800000008000000A, 0x8000000080008081,
        0x8000000000008080, 0x0000000080000001, 0x8000000080008008]
_KROT = [[0, 36, 3, 41, 18], [1, 44, 10, 45, 2], [62, 6, 43, 15, 61], [28, 55, 25, 21, 56], [27, 20, 39, 8, 14]]
_M64 = (1 << 64) - 1


def keccak256(data: bytes) -> bytes:
    """Keccak-256 (the Ethereum hash; not NIST SHA3-256, which pads differently)."""
    rate = 136
    p = bytearray(data) + b"\x01" + b"\x00" * ((rate - (len(data) + 1) % rate) % rate)
    p[-1] |= 0x80
    A = [0] * 25
    rot = lambda v, n: ((v << n) | (v >> (64 - n))) & _M64 if n else v
    for off in range(0, len(p), rate):
        for i in range(rate // 8):
            A[i] ^= int.from_bytes(p[off + 8 * i: off + 8 * i + 8], "little")
        for rnd in range(24):
            Cc = [A[x] ^ A[x + 5] ^ A[x + 10] ^ A[x + 15] ^ A[x + 20] for x in range(5)]
            for x in range(5):
                D = Cc[(x + 4) % 5] ^ rot(Cc[(x + 1) % 5], 1)
                for y in range(5):
                    A[x + 5 * y] ^= D
            B = [0] * 25
            for x in range(5):
                for y in range(5):
                    B[y + 5 * ((2 * x + 3 * y) % 5)] = rot(A[x + 5 * y], _KROT[x][y])
            for x in range(5):
                for y in range(5):
                    A[x + 5 * y] = B[x + 5 * y] ^ ((~B[(x + 1) % 5 + 5 * y] & _M64) & B[(x + 2) % 5 + 5 * y])
            A[0] ^= _KRC[rnd]
    return b"".join(A[i].to_bytes(8, "little") for i in range(4))


def evm_address_of(pub33: bytes) -> str | None:
    """0x-address (lower case) of a compressed secp256k1 public key."""
    Q = secp_decompress(pub33)
    if Q is None:
        return None
    return "0x" + keccak256(Q[0].to_bytes(32, "big") + Q[1].to_bytes(32, "big"))[12:].hex()


def btc_p2pkh_of(pub33: bytes) -> str | None:
    """Bitcoin P2PKH address of a compressed public key (base58check of 0x00 + RIPEMD160(SHA256(pub)))."""
    if secp_decompress(pub33) is None:
        return None
    h = hashlib.new("ripemd160", hashlib.sha256(pub33).digest()).digest()
    payload = b"\x00" + h
    return b58encode(payload + hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4])


def stellar_pub(a: str) -> bytes | None:
    """The 32 ed25519 public-key bytes inside a valid Stellar / Pi G... address."""
    if not valid_address("stellar", a):
        return None
    bits, val, out = 0, 0, bytearray()
    for ch in a:
        val = (val << 5) | B32.index(ch)
        bits += 5
        if bits >= 8:
            out.append((val >> (bits - 8)) & 0xFF)
            bits -= 8
    return bytes(out[1:33])


def address_proof_ok(kind: str, address: str, proof, message: bytes) -> bool:
    """t231u: one address's ownership signature over the challenge. ed25519 for solana / stellar kinds (public key = the address itself);
    secp256k1 for evm / bitcoin (the sent compressed public key must hash to the address, then verify)."""
    if not isinstance(proof, dict):
        return False
    sig = str(proof.get("signature") or "")
    if not re.fullmatch(r"[0-9a-f]{128}", sig):
        return False
    if kind in ("solana", "stellar"):
        pub = solana_pub(address) if kind == "solana" else stellar_pub(address)
        return proof.get("alg") == "ed25519" and pub is not None and ed25519_verify(pub, message, bytes.fromhex(sig))
    if kind in ("evm", "bitcoin"):
        pk = str(proof.get("pubkey") or "")
        if proof.get("alg") != "secp256k1" or not re.fullmatch(r"0[23][0-9a-f]{64}", pk):
            return False
        pub = bytes.fromhex(pk)
        derived = evm_address_of(pub) if kind == "evm" else btc_p2pkh_of(pub)
        return derived is not None and norm(derived) == norm(address) and secp_verify(pub, message, bytes.fromhex(sig))
    return False


CHALLENGE_TTL = 600
CUSTODY = ("noncustodial: created in your browser; you hold the keys. ENCREAZE stores these public addresses only and never had the seed, "
           "the private keys or your backup file")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def challenge_message(account_id: str, nonce: str) -> str:
    """The one-time, account-bound text the browser signs with the Solana chain key to prove it holds the wallet."""
    return ("ENCREAZE noncustodial wallet ownership v1\naccount: " + account_id + "\nnonce: " + nonce +
            "\nPAPER mode: signing this proves you control the address. It moves nothing.")


def make_checker():
    """Default key-free on-chain lookup of public addresses (record only). Tests replace this with an offline fake."""
    from .onchain import ChainUsage
    return ChainUsage()


class PublicWalletRegistry:
    """Per-account PUBLIC addresses (accounts/public-wallets.json, 0600) + every address ever registered (accounts/registered-addresses.json).
    There is no master key, no secrets directory and no ciphertext."""

    STORED_FIELDS = {"id", "kind", "path", "role", "chain", "symbol", "address"}

    def __init__(self, accounts_dir, chain_check=None, clock=time.time):
        self.dir = Path(accounts_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "public-wallets.json"
        self.issued_path = self.dir / "registered-addresses.json"
        self.legacy_path = self.dir / "wallets.json"            # pre-t228u server-generated wallets (never read for key material)
        self.lock = threading.RLock()
        self.clock = clock
        self.challenges: dict = {}                               # account id -> {"nonce", "exp"} (memory only, single use)
        self.checker = make_checker() if chain_check is None else chain_check     # False -> not run (recorded as such)
        self._project = None

    # files
    @staticmethod
    def _read(p: Path, empty):
        if not p.exists():
            return empty
        return json.loads(p.read_text() or json.dumps(empty))

    @staticmethod
    def _write(p: Path, obj) -> None:
        tmp = p.with_name(p.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(obj, f, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
        os.chmod(p, 0o600)

    def _wallets(self) -> dict:
        return self._read(self.path, {"wallets": {}})

    def issued(self) -> set:
        """Every public address this registry has ever accepted (current and retired), for uniqueness checks."""
        return set(self._read(self.issued_path, {"addresses": []})["addresses"])

    def all_addresses(self) -> set:
        """Current public addresses of every registered wallet."""
        out = set()
        for w in self._wallets()["wallets"].values():
            out.update(norm(a["address"]) for a in w["addresses"])
        return out

    def issued_contains(self, addr: str) -> bool:
        """True when addr is (or was) a registered ENCREAZE wallet address."""
        return norm(addr) in self.issued() or norm(addr) in self.all_addresses()

    def legacy_report(self) -> dict:
        """Counts only. The legacy file's ciphertext is never parsed for, decrypted into, or exported as key material."""
        n = 0
        if self.legacy_path.exists():
            try:
                n = len((json.loads(self.legacy_path.read_text() or "{}").get("wallets") or {}))
            except (ValueError, OSError):
                n = -1
        secrets_dirs = [str(p) for p in (C.ROOT / "secrets", self.dir / "secrets") if p.exists()]
        return {"legacy_server_wallets": n, "legacy_secrets_dirs": secrets_dirs,
                "handling": "left unused: never decrypted, never exported, never shown; new wallets are created in the browser"}

    # specs + challenge
    @staticmethod
    def specs() -> list:
        """The public derivation specs (ids, chains, paths) the browser derives addresses for; no key material."""
        from . import hdwallet as H
        return H.specs()

    def challenge(self, account_id: str) -> dict:
        """Issue a fresh one-time challenge (10 minutes, bound to this account) for the ownership signature."""
        nonce = secrets.token_hex(16)
        with self.lock:
            self.challenges[account_id] = {"nonce": nonce, "exp": self.clock() + CHALLENGE_TTL}
        return {"nonce": nonce, "message": challenge_message(account_id, nonce), "expires_in_s": CHALLENGE_TTL, "sign_with": "your Solana chain address (ed25519)"}

    def _peek_challenge(self, account_id: str) -> dict | None:
        """t231u: the current challenge without consuming it (the per-address proofs are checked against it before the locked pass)."""
        with self.lock:
            ch = self.challenges.get(account_id)
        return dict(ch) if ch and self.clock() <= ch["exp"] else None

    def _check_address_proofs(self, account_id: str, nonce: str, got: dict, spec: dict, proofs) -> list:
        """t231u: every address other than the Solana chain address needs its own signature over the same challenge."""
        need = [sid for sid in spec if sid != "chain:solana"]
        if not isinstance(proofs, list):
            raise NCError(400, "ADDRESS_PROOFS_REQUIRED", f"sign the challenge with each of the {len(need)} other addresses in your browser (only signatures and public keys are sent)")
        by_id = {}
        for p in proofs:
            if not isinstance(p, dict) or set(p) - {"id", "alg", "signature", "pubkey"} or p.get("id") not in spec or p["id"] in by_id:
                raise NCError(400, "BAD_ADDRESS_PROOF", "each address proof must be {id, alg, signature, pubkey?} for a listed id, once")
            by_id[p["id"]] = p
        missing = [sid for sid in need if sid not in by_id]
        if missing:
            raise NCError(400, "ADDRESS_PROOFS_REQUIRED", f"{len(missing)} address(es) have no ownership signature; nothing was stored")
        msg = challenge_message(account_id, nonce).encode()
        bad = [sid for sid in need if not address_proof_ok(spec[sid]["kind"], got[sid], by_id[sid], msg)]
        if bad:
            with self.lock:                                           # single use, success or not: a failed signature check uses the challenge up
                if (self.challenges.get(account_id) or {}).get("nonce") == nonce:
                    self.challenges.pop(account_id, None)
            raise NCError(400, "BAD_ADDRESS_PROOF", f"{len(bad)} address signature(s) did not verify against their own address; nothing was stored")
        return need

    def _check_proof(self, account_id: str, proof, solana_addr: str, expect_nonce: str | None = None) -> dict:
        if not isinstance(proof, dict):
            raise NCError(400, "PROOF_REQUIRED", "sign the ownership challenge with your Solana chain address in your browser")
        with self.lock:
            ch = self.challenges.pop(account_id, None)               # single use, success or not
        if not ch or self.clock() > ch["exp"] or (expect_nonce is not None and ch["nonce"] != expect_nonce):
            raise NCError(400, "CHALLENGE_EXPIRED", "the ownership challenge expired or was already used; ask for a new one")
        sig_hex = str(proof.get("signature") or "")
        if proof.get("alg") not in (None, "ed25519") or proof.get("chain") not in (None, "solana") or not re.fullmatch(r"[0-9a-f]{128}", sig_hex):
            raise NCError(400, "BAD_PROOF", "the ownership proof must be a 64-byte ed25519 signature (hex)")
        if norm(proof.get("address")) != norm(solana_addr):
            raise NCError(400, "BAD_PROOF", "the proof must be signed by this wallet's Solana chain address")
        pub = solana_pub(solana_addr)
        if not pub or not ed25519_verify(pub, challenge_message(account_id, ch["nonce"]).encode(), bytes.fromhex(sig_hex)):
            raise NCError(400, "BAD_PROOF", "the ownership signature did not verify; nothing was stored")
        return {"alg": "ed25519", "address": solana_addr, "verified_at": _now(), "statement": "browser signed a one-time challenge with the Solana chain key"}

    # registration
    def _taken(self, d: dict, issued: set, account_id: str, taken_extra=()) -> set:
        from .reserved import project_addresses, reserved_addresses
        if self._project is None:
            self._project = project_addresses()
        own = {norm(a["address"]) for a in (d["wallets"].get(account_id) or {}).get("addresses", [])}
        others = set()
        for aid, w in d["wallets"].items():
            if aid != account_id:
                others.update(norm(a["address"]) for a in w["addresses"])
        return ((issued - own) | others | reserved_addresses() | self._project | {norm(x) for x in taken_extra if x}) - set()

    def register(self, account_id: str, body, taken_extra=(), replace: bool = False) -> dict:
        """Store an account's PUBLIC addresses after checking the exact field set, every format, uniqueness and the Solana ownership signature. Never receives or stores a key."""
        refuse_secrets(body)
        if not isinstance(body, dict):
            raise NCError(400, "BAD_REQUEST", "send a JSON object")
        extra = set(body) - {"addresses", "proof", "proofs", "replace", "client"}
        if extra:
            raise NCError(400, "UNKNOWN_FIELDS", "only addresses, proof, proofs, replace and client are accepted (public data only)")
        items = body.get("addresses")
        spec = {s["id"]: s for s in self.specs()}
        if not isinstance(items, list) or len(items) != len(spec):
            raise NCError(400, "BAD_ADDRESSES", f"send exactly {len(spec)} public addresses, one per listed id (GET /api/wallet/specs)")
        got = {}
        for it in items:
            if not isinstance(it, dict) or set(it) - {"id", "address", "kind", "path"} or it.get("id") not in spec or it["id"] in got:
                raise NCError(400, "BAD_ADDRESSES", "each item must be {id, address} for a listed id, once")
            s = spec[it["id"]]
            if (it.get("kind") not in (None, s["kind"])) or (it.get("path") not in (None, s["path"])):
                raise NCError(400, "BAD_ADDRESSES", f"{it['id']}: kind / path differ from the public spec")
            if not valid_address(s["kind"], it.get("address")):
                raise NCError(400, "BAD_ADDRESS", f"{it['id']}: not a valid {s['kind']} public address")
            got[it["id"]] = it["address"].strip()
        normed = [norm(a) for a in got.values()]
        if len(set(normed)) != len(normed):
            raise NCError(400, "REPEATED_ADDRESS", "every chain and asset address must be different")
        if not isinstance(body.get("proof"), dict):
            raise NCError(400, "PROOF_REQUIRED", "sign the ownership challenge with your Solana chain address in your browser")
        # t231u: per-address ownership signatures, checked against the current challenge (outside the registry lock: pure-Python verification)
        ch = self._peek_challenge(account_id)
        if not ch:
            raise NCError(400, "CHALLENGE_EXPIRED", "the ownership challenge expired or was already used; ask for a new one")
        proved = self._check_address_proofs(account_id, ch["nonce"], got, spec, body.get("proofs"))
        with self.lock:
            d = self._wallets()
            issued = self.issued()
            existing = d["wallets"].get(account_id)
            if existing and not replace:
                same = {a["id"]: norm(a["address"]) for a in existing["addresses"]} == {k: norm(v) for k, v in got.items()}
                if not same:
                    raise NCError(409, "WALLET_EXISTS", "this account already has a wallet; use Replace (with your backup file) to switch")
            taken = self._taken(d, issued, account_id, taken_extra)
            if existing:
                taken -= {norm(a["address"]) for a in existing["addresses"]}
            hit = [k for k, v in got.items() if norm(v) in taken]
            if hit:
                raise NCError(409, "ADDRESS_TAKEN", "an address in this wallet is already registered or reserved elsewhere; create a new wallet")
            proof = self._check_proof(account_id, body.get("proof"), got["chain:solana"], expect_nonce=ch["nonce"])
            proof["addresses_proved"] = 1 + len(proved)
            proof["statement"] = "browser signed a one-time challenge with the Solana chain key and with every other address's own key (t231u)"
        rows = []
        for sid, s in spec.items():
            r = {k: s[k] for k in ("id", "kind", "path", "role", "chain") if k in s}
            if s.get("symbol"):
                r["symbol"] = s["symbol"]
            r["address"] = got[sid]
            rows.append(r)
        onchain = self._onchain(rows)       # t230u: outside the lock (it can take many seconds of outbound lookups; other accounts are not stalled)
        with self.lock:                     # t230u: re-read and re-check under the lock: another registration may have finished meanwhile
            d = self._wallets()
            issued = self.issued()
            existing = d["wallets"].get(account_id)
            if existing and not replace:
                same = {a["id"]: norm(a["address"]) for a in existing["addresses"]} == {k: norm(v) for k, v in got.items()}
                if not same:
                    raise NCError(409, "WALLET_EXISTS", "this account already has a wallet; use Replace (with your backup file) to switch")
            taken = self._taken(d, issued, account_id, taken_extra)
            if existing:
                taken -= {norm(a["address"]) for a in existing["addresses"]}
            if any(norm(v) in taken for v in got.values()):
                raise NCError(409, "ADDRESS_TAKEN", "an address in this wallet is already registered or reserved elsewhere; create a new wallet")
            rec = {"account": account_id, "created": (existing or {}).get("created") if (existing and not replace) else _now(),
                   "registered": _now(), "source": "browser", "custody": "noncustodial", "proof": proof, "addresses": rows, "onchain": onchain}
            if existing and replace:
                rec["replaced"] = _now()
            d["wallets"][account_id] = rec
            self._write(self.path, d)
            self._write(self.issued_path, {"addresses": sorted(issued | {norm(a) for a in got.values()}),
                                           "note": "every public address ever registered here; never reused by another account"})
        return self.public(account_id)

    def verify(self, account_id: str, body) -> dict:
        """Proves control again (signature over a fresh challenge) without storing anything new except the verification time."""
        refuse_secrets(body)
        with self.lock:
            d = self._wallets()
            w = d["wallets"].get(account_id)
        if not w:
            raise NCError(404, "NO_WALLET", "create your wallet in your browser first")
        sol = [a["address"] for a in w["addresses"] if a["id"] == "chain:solana"][0]
        proof = self._check_proof(account_id, (body or {}).get("proof"), sol)
        with self.lock:
            d = self._wallets()
            d["wallets"][account_id]["proof"] = proof
            self._write(self.path, d)
        return {"verified": True, "address": sol, "verified_at": proof["verified_at"]}

    def _onchain(self, rows: list) -> dict:
        """Optional key-free lookup of the registered addresses (record only; a used address is allowed: it may be your restored wallet)."""
        if not self.checker or not hasattr(self.checker, "check_list"):
            return {"status": "not_run", "scope": "on-chain lookup not run (nothing is marked unused)"}
        try:
            return self.checker.check_list([{"id": a["id"], "chain": a["chain"], "address": a["address"]} for a in rows if a["role"] == "chain"])
        except Exception as e:  # noqa: BLE001
            return {"status": "partial", "failed_sources": [{"chain": "all", "source": "checker", "reason": type(e).__name__}], "scope": "checker error: nothing confirmed"}

    def public(self, account_id: str) -> dict | None:
        """The stored public wallet view of an account (addresses, paths, proof time, chain checks), or None."""
        from . import hdwallet as H
        w = self._wallets()["wallets"].get(account_id)
        if not w:
            return None
        by = {a["id"]: a for a in w["addresses"]}
        res = {r.get("id"): r for r in (w.get("onchain") or {}).get("results", []) if isinstance(r, dict)}
        chains = [{"chain": a["chain"], "name": H.CHAIN[a["chain"]]["name"], "address": a["address"], "path": a["path"], "kind": a["kind"],
                   "onchain": (res.get(a["id"]) or {}).get("status")} for a in w["addresses"] if a["role"] == "chain"]
        by_sym = {x["symbol"]: x for x in C.SUPPORTED}
        assets = [{"symbol": a["symbol"], "chain": a["chain"], "chain_name": H.CHAIN[a["chain"]]["name"], "address": a["address"], "path": a["path"],
                   "note": H.asset_note(by_sym[a["symbol"]], a["chain"]) if a["symbol"] in by_sym else ""} for a in w["addresses"] if a["role"] == "asset"]
        return {"account": account_id, "solana": by["chain:solana"]["address"], "evm": by["chain:ethereum"]["address"], "bitcoin": by["chain:bitcoin"]["address"],
                "created": w["created"], "custody": CUSTODY, "noncustodial": True, "source": "browser", "proof": w.get("proof"),
                "chain_addresses": chains, "asset_addresses": assets,
                "hd": {"created": w["created"], "seed": "created and kept in your browser; never sent to ENCREAZE (backup: your encrypted file)",
                       "derivation": "BIP32/BIP44 (secp256k1: EVM, Bitcoin) and SLIP-0010 (ed25519: Solana, Stellar, Pi), computed in your browser. Chain address = "
                                     "index 0; asset address = index <asset order>. Each EVM chain is its own account index.",
                       "custody": CUSTODY, "skipped_chains": H.SKIPPED_CHAINS, "assets_without_native_address": H.skipped_assets(),
                       "counts": {"chain_addresses": len(chains), "asset_addresses": len(assets), "assets_with_address": len({a["symbol"] for a in assets})}}}
