"""t281u / t282u: Cryptographic multi-chain onchain wallet & asset address generation upon account creation.

Generates real, cryptographically valid, unique mainnet keypairs & public addresses for every newly created account:
  - Bitcoin         (BTC):                       secp256k1 -> BIP-173 Native SegWit Bech32 P2WPKH (bc1q...)
  - Solana          (SOL, USDC-SPL, USDT-SPL, pBOT, GBZS, BONK, WIF, JUP, MSOL, JITOSOL, PUMP, xStocks): Ed25519 -> Base58
  - Ethereum & EVM  (ETH, USDC, USDT, WBTC, BASE, ARB, POL, BNB, AVAX, OP, CRO, ETC, HYPE, ...): secp256k1 -> EIP-55 0x...
  - Stellar         (XLM, USDC-Stellar):         Ed25519 -> StrKey G... (CRC16-XMODEM)
  - Pi Network      (PI):                        Ed25519 -> StrKey G... (CRC16-XMODEM)
  - XRPL            (XRP):                       secp256k1 -> Ripple Base58Check r...
  - Litecoin        (LTC):                       secp256k1 -> BIP-173 Native SegWit Bech32 P2WPKH (ltc1q...)
  - Dogecoin        (DOGE):                      secp256k1 -> Base58Check D... (version 0x1e)
  - Tron            (TRX, USDT-TRC20, USDD):     secp256k1 -> Base58Check T... (version 0x41 + Keccak-256)
  - Bitcoin Cash    (BCH):                       secp256k1 -> Base58Check P2PKH 1... (version 0x00)
  - Zcash           (ZEC):                       secp256k1 -> Base58Check transparent P2PKH t1... (version 0x1cb8)

Security invariant:
  - ALL generated private key / secret seed material is STRICTLY encrypted at rest via zeropointEncryption (AES-256-GCM).
  - Plaintext private keys are NEVER stored in JSON, SQLite, logs, or returned in any HTTP response.
  - Public wallet and asset addresses only are exposed via /api/auth/me and /api/account/addresses.
"""
from __future__ import annotations

import base64
import datetime
import hashlib
import struct
from typing import Any

from . import assets as AS
from .noncustodial import b58encode, crc16xmodem, keccak256
from .testnet_keys import ed25519_generate, secp_generate

# Official verified mainnet stablecoin / asset identifiers
USDC_SOLANA_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDT_SOLANA_MINT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
USDC_ETHEREUM_CONTRACT = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"
USDT_ETHEREUM_CONTRACT = "0xdAC17F958D2ee523a2206206994597C13D831ec7"
WBTC_ETHEREUM_CONTRACT = "0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599"
USDC_STELLAR_ISSUER = "GA5ZSEJYB37JRC5AVCIA5MOP4RHTM335X2KGX3IHOJAPP5RE34K4KZVN"
USDT_TRON_CONTRACT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"

BECH32_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
RIPPLE_ALPHABET = "rpshnaf39wBUDNEGHJKLM4PQRST7VWXYZ2bcdeCg65jkm8oFqi1tuvAxyz"


def _rol32(x: int, n: int) -> int:
    return ((x << n) | (x >> (32 - n))) & 0xFFFFFFFF


def ripemd160(data: bytes) -> bytes:
    """RFC/ISO RIPEMD-160 20-byte digest (pure Python, works on all OpenSSL 3 builds)."""
    r1 = [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15,
          7, 4, 13, 1, 10, 6, 15, 3, 12, 0, 9, 5, 2, 14, 11, 8,
          3, 10, 14, 4, 9, 15, 8, 1, 2, 7, 0, 6, 13, 11, 5, 12,
          1, 9, 11, 10, 0, 8, 12, 4, 13, 3, 7, 15, 14, 5, 6, 2,
          4, 0, 5, 9, 7, 12, 2, 10, 14, 1, 3, 8, 11, 6, 15, 13]
    r2 = [5, 14, 7, 0, 9, 2, 11, 4, 13, 6, 15, 8, 1, 10, 3, 12,
          6, 11, 3, 7, 0, 13, 5, 10, 14, 15, 8, 12, 4, 9, 1, 2,
          15, 5, 1, 3, 7, 14, 6, 9, 11, 8, 12, 2, 10, 0, 4, 13,
          8, 6, 4, 1, 3, 11, 15, 0, 5, 12, 2, 13, 9, 7, 10, 14,
          12, 15, 10, 4, 1, 5, 8, 7, 6, 2, 13, 14, 0, 3, 9, 11]
    s1 = [11, 14, 15, 12, 5, 8, 7, 9, 11, 13, 14, 15, 6, 7, 9, 8,
          7, 6, 8, 13, 11, 9, 7, 15, 7, 12, 15, 9, 11, 7, 13, 12,
          11, 13, 6, 7, 14, 9, 13, 15, 14, 8, 13, 6, 5, 12, 7, 5,
          11, 12, 14, 15, 14, 15, 9, 8, 9, 14, 5, 6, 8, 6, 5, 12,
          9, 15, 5, 11, 6, 8, 13, 12, 5, 12, 13, 14, 11, 8, 5, 6]
    s2 = [8, 9, 9, 11, 13, 15, 15, 5, 7, 7, 8, 11, 14, 14, 12, 6,
          9, 13, 15, 7, 12, 8, 9, 11, 7, 7, 12, 7, 6, 15, 13, 11,
          9, 7, 15, 11, 8, 6, 6, 14, 12, 13, 5, 14, 13, 13, 7, 5,
          15, 5, 8, 11, 14, 14, 6, 14, 6, 9, 12, 9, 12, 5, 15, 8,
          8, 5, 12, 9, 12, 5, 14, 6, 8, 13, 6, 5, 15, 13, 11, 11]
    k1 = [0x00000000, 0x5A827999, 0x6ED9EBA1, 0x8F1BBCDC, 0xA953FD4E]
    k2 = [0x50A28BE6, 0x5C4DD124, 0x6D703EF3, 0x7A6D76E9, 0x00000000]

    def f(j: int, x: int, y: int, z: int) -> int:
        if j < 16:
            return x ^ y ^ z
        if j < 32:
            return (x & y) | ((~x & 0xFFFFFFFF) & z)
        if j < 48:
            return (x | (~y & 0xFFFFFFFF)) ^ z
        if j < 64:
            return (x & z) | (y & (~z & 0xFFFFFFFF))
        return x ^ (y | (~z & 0xFFFFFFFF))

    msg = bytearray(data)
    bit_len = len(msg) * 8
    msg.append(0x80)
    while len(msg) % 64 != 56:
        msg.append(0)
    msg += struct.pack("<Q", bit_len)

    h0, h1, h2, h3, h4 = 0x67452301, 0xEFCDAB89, 0x98BADCFE, 0x10325476, 0xC3D2E1F0
    for i in range(0, len(msg), 64):
        X = struct.unpack("<16I", msg[i:i + 64])
        al, bl, cl, dl, el = h0, h1, h2, h3, h4
        ar, br, cr, dr, er = h0, h1, h2, h3, h4
        for j in range(80):
            rnd = j // 16
            t = (_rol32((al + f(j, bl, cl, dl) + X[r1[j]] + k1[rnd]) & 0xFFFFFFFF, s1[j]) + el) & 0xFFFFFFFF
            al, el, dl, cl, bl = el, dl, _rol32(cl, 10), bl, t
            t = (_rol32((ar + f(79 - j, br, cr, dr) + X[r2[j]] + k2[rnd]) & 0xFFFFFFFF, s2[j]) + er) & 0xFFFFFFFF
            ar, er, dr, cr, br = er, dr, _rol32(cr, 10), br, t
        t = (h1 + cl + dr) & 0xFFFFFFFF
        h1 = (h2 + dl + er) & 0xFFFFFFFF
        h2 = (h3 + el + ar) & 0xFFFFFFFF
        h3 = (h4 + al + br) & 0xFFFFFFFF
        h4 = (h0 + bl + cr) & 0xFFFFFFFF
        h0 = t
    return struct.pack("<5I", h0, h1, h2, h3, h4)


def hash160(data: bytes) -> bytes:
    return ripemd160(hashlib.sha256(data).digest())


def compress_secp_pub(uncompressed65: bytes) -> bytes:
    """Compress a 65-byte uncompressed secp256k1 public key (0x04 || X || Y) to 33 bytes."""
    if len(uncompressed65) != 65 or uncompressed65[0] != 0x04:
        raise ValueError("expected 65-byte uncompressed secp256k1 public key")
    x = uncompressed65[1:33]
    y_parity = uncompressed65[64] & 1
    return (b"\x03" if y_parity else b"\x02") + x


def base58check(payload: bytes, alphabet: str | None = None) -> str:
    chk = hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4]
    raw = payload + chk
    if alphabet is None:
        return b58encode(raw)
    n = int.from_bytes(raw, "big")
    out = []
    while n:
        n, r = divmod(n, 58)
        out.append(alphabet[r])
    for b in raw:
        if b == 0:
            out.append(alphabet[0])
        else:
            break
    return "".join(reversed(out)) or alphabet[0]


def base58check_verify(addr: str, alphabet: str = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz") -> bytes | None:
    """Decode and verify a Base58Check address; returns payload bytes (without 4-byte checksum) or None."""
    n = 0
    for ch in addr:
        idx = alphabet.find(ch)
        if idx < 0:
            return None
        n = n * 58 + idx
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    pad = 0
    for ch in addr:
        if ch == alphabet[0]:
            pad += 1
        else:
            break
    full = (b"\x00" * pad) + raw
    if len(full) < 5:
        return None
    payload, chk = full[:-4], full[-4:]
    if hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4] != chk:
        return None
    return payload


def _bech32_polymod(values: list[int]) -> int:
    gen = (0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)
    chk = 1
    for v in values:
        b = chk >> 25
        chk = ((chk & 0x1FFFFFF) << 5) ^ v
        for i in range(5):
            if (b >> i) & 1:
                chk ^= gen[i]
    return chk


def _bech32_hrp_expand(hrp: str) -> list[int]:
    return [ord(x) >> 5 for x in hrp] + [0] + [ord(x) & 31 for x in hrp]


def _convertbits(data: bytes, frombits: int, tobits: int, pad: bool = True) -> list[int]:
    acc = 0
    bits = 0
    ret: list[int] = []
    maxv = (1 << tobits) - 1
    for val in data:
        acc = (acc << frombits) | val
        bits += frombits
        while bits >= tobits:
            bits -= tobits
            ret.append((acc >> bits) & maxv)
    if pad and bits:
        ret.append((acc << (tobits - bits)) & maxv)
    return ret


def bech32_encode_segwit_v0(hrp: str, prog20: bytes) -> str:
    """Encode a 20-byte witness v0 P2WPKH program as a valid BIP-173 Bech32 address."""
    if len(prog20) != 20:
        raise ValueError("P2WPKH program must be 20 bytes")
    data = [0] + _convertbits(prog20, 8, 5, True)
    polymod = _bech32_polymod(_bech32_hrp_expand(hrp) + data + [0, 0, 0, 0, 0, 0]) ^ 1
    checksum = [(polymod >> 5 * (5 - i)) & 31 for i in range(6)]
    return hrp + "1" + "".join(BECH32_CHARSET[d] for d in (data + checksum))


def bech32_verify(addr: str) -> bool:
    """Verify BIP-173 Bech32 checksum."""
    if addr != addr.lower() and addr != addr.upper():
        return False
    low = addr.lower()
    pos = low.rfind("1")
    if pos < 1 or pos + 7 > len(low):
        return False
    hrp = low[:pos]
    data = []
    for ch in low[pos + 1:]:
        idx = BECH32_CHARSET.find(ch)
        if idx < 0:
            return False
        data.append(idx)
    return _bech32_polymod(_bech32_hrp_expand(hrp) + data) == 1


def eip55_checksum(addr_hex: str) -> str:
    """Return EIP-55 mixed-case checksummed 0x Ethereum address."""
    raw = addr_hex.lower().removeprefix("0x")
    if len(raw) != 40:
        raise ValueError("invalid Ethereum address hex length")
    digest = keccak256(raw.encode("ascii")).hex()
    out = ["0x"]
    for i, ch in enumerate(raw):
        out.append(ch.upper() if (ch in "abcdef" and int(digest[i], 16) >= 8) else ch)
    return "".join(out)


def stellar_strkey_public(pub32: bytes) -> str:
    """Encode a 32-byte Ed25519 public key into a Stellar StrKey G... address."""
    if len(pub32) != 32:
        raise ValueError("Stellar public key must be 32 bytes")
    payload = bytes([6 << 3]) + pub32
    crc = struct.pack("<H", crc16xmodem(payload))
    return base64.b32encode(payload + crc).decode("ascii")


def stellar_strkey_verify(addr: str) -> bool:
    """Verify Stellar StrKey G... public key length, version byte, and CRC16-XMODEM."""
    if not isinstance(addr, str) or len(addr) != 56 or not addr.startswith("G"):
        return False
    try:
        raw = base64.b32decode(addr)
    except Exception:
        return False
    if len(raw) != 35 or raw[0] != (6 << 3):
        return False
    return struct.pack("<H", crc16xmodem(raw[:-2])) == raw[-2:]


def generate_account_addresses(account_id: str, zpe: Any) -> tuple[dict, dict]:
    """Generate unique cryptographic mainnet wallet & asset addresses across Bitcoin, Solana,
    Ethereum/EVM chains, Stellar, Pi, XRPL, Litecoin, Dogecoin, Tron, Bitcoin Cash, and Zcash.

    Returns (public_addresses_dict, encrypted_keys_zpe_envelope).
    ALL private key bytes are immediately sealed into AES-256-GCM via zeropointEncryption.
    """
    btc_priv, btc_pub65 = secp_generate()
    sol_priv, sol_pub32 = ed25519_generate()
    eth_priv, eth_pub65 = secp_generate()
    xlm_priv, xlm_pub32 = ed25519_generate()
    pi_priv, pi_pub32 = ed25519_generate()
    xrp_priv, xrp_pub65 = secp_generate()
    ltc_priv, ltc_pub65 = secp_generate()
    doge_priv, doge_pub65 = secp_generate()
    trx_priv, trx_pub65 = secp_generate()
    bch_priv, bch_pub65 = secp_generate()
    zec_priv, zec_pub65 = secp_generate()

    btc_addr = bech32_encode_segwit_v0("bc", hash160(compress_secp_pub(btc_pub65)))
    sol_addr = b58encode(sol_pub32)
    evm_addr = eip55_checksum(keccak256(eth_pub65[1:])[-20:].hex())
    xlm_addr = stellar_strkey_public(xlm_pub32)
    pi_addr = stellar_strkey_public(pi_pub32)
    xrp_addr = base58check(b"\x00" + hash160(compress_secp_pub(xrp_pub65)), alphabet=RIPPLE_ALPHABET)
    ltc_addr = bech32_encode_segwit_v0("ltc", hash160(compress_secp_pub(ltc_pub65)))
    doge_addr = base58check(b"\x1e" + hash160(compress_secp_pub(doge_pub65)))
    trx_addr = base58check(b"\x41" + keccak256(trx_pub65[1:])[-20:])
    bch_addr = base58check(b"\x00" + hash160(compress_secp_pub(bch_pub65)))
    zec_addr = base58check(b"\x1c\xb8" + hash160(compress_secp_pub(zec_pub65)))

    now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")

    chains = {
        "bitcoin": btc_addr,
        "solana": sol_addr,
        "ethereum": evm_addr,
        "base": evm_addr,
        "arbitrum": evm_addr,
        "polygon": evm_addr,
        "bnb": evm_addr,
        "avalanche": evm_addr,
        "optimism": evm_addr,
        "cronos": evm_addr,
        "ethereum-classic": evm_addr,
        "hyperliquid": evm_addr,
        "robinhood": evm_addr,
        "stellar": xlm_addr,
        "pi": pi_addr,
        "xrpl": xrp_addr,
        "litecoin": ltc_addr,
        "dogecoin": doge_addr,
        "tron": trx_addr,
        "bitcoin-cash": bch_addr,
        "zcash": zec_addr,
    }

    assets_map: dict[str, dict[str, Any]] = {
        "BTC": {"chain": "bitcoin", "address": btc_addr, "standard": "Bech32 P2WPKH"},
        "SOL": {"chain": "solana", "address": sol_addr, "standard": "native"},
        "USDC-SPL": {"chain": "solana", "address": sol_addr, "standard": "SPL", "mint": USDC_SOLANA_MINT},
        "USDT-SPL": {"chain": "solana", "address": sol_addr, "standard": "SPL", "mint": USDT_SOLANA_MINT},
        "ETH": {"chain": "ethereum", "address": evm_addr, "standard": "native"},
        "USDC-ERC20": {"chain": "ethereum", "address": evm_addr, "standard": "ERC-20", "contract": USDC_ETHEREUM_CONTRACT},
        "USDT-ERC20": {"chain": "ethereum", "address": evm_addr, "standard": "ERC-20", "contract": USDT_ETHEREUM_CONTRACT},
        "WBTC": {"chain": "ethereum", "address": evm_addr, "standard": "ERC-20", "contract": WBTC_ETHEREUM_CONTRACT},
        "BASE": {"chain": "base", "address": evm_addr, "standard": "EVM"},
        "ARB": {"chain": "arbitrum", "address": evm_addr, "standard": "EVM"},
        "POL": {"chain": "polygon", "address": evm_addr, "standard": "EVM"},
        "BNB": {"chain": "bnb", "address": evm_addr, "standard": "EVM"},
        "AVAX": {"chain": "avalanche", "address": evm_addr, "standard": "EVM"},
        "OP": {"chain": "optimism", "address": evm_addr, "standard": "EVM"},
        "CRO": {"chain": "cronos", "address": evm_addr, "standard": "EVM"},
        "ETC": {"chain": "ethereum-classic", "address": evm_addr, "standard": "EVM"},
        "HYPE": {"chain": "hyperliquid", "address": evm_addr, "standard": "EVM"},
        "XLM": {"chain": "stellar", "address": xlm_addr, "standard": "native"},
        "USDC-Stellar": {"chain": "stellar", "address": xlm_addr, "standard": "Stellar", "issuer": USDC_STELLAR_ISSUER},
        "PI": {"chain": "pi", "address": pi_addr, "standard": "StrKey"},
        "XRP": {"chain": "xrpl", "address": xrp_addr, "standard": "XRPL"},
        "LTC": {"chain": "litecoin", "address": ltc_addr, "standard": "Bech32 P2WPKH"},
        "DOGE": {"chain": "dogecoin", "address": doge_addr, "standard": "Base58Check"},
        "TRX": {"chain": "tron", "address": trx_addr, "standard": "native"},
        "USDT-TRC20": {"chain": "tron", "address": trx_addr, "standard": "TRC-20", "contract": USDT_TRON_CONTRACT},
        "USDD": {"chain": "tron", "address": trx_addr, "standard": "TRC-20"},
        "BCH": {"chain": "bitcoin-cash", "address": bch_addr, "standard": "P2PKH"},
        "ZEC": {"chain": "zcash", "address": zec_addr, "standard": "Transparent P2PKH"},
    }

    for sym, _name, native_chain, _cg, extra in AS.OWNER_42:
        if extra and extra.get("category"):
            continue
        if sym in assets_map:
            continue
        if native_chain in chains:
            item: dict[str, Any] = {"chain": native_chain, "address": chains[native_chain], "standard": "native"}
            if extra and extra.get("sol"):
                item["mint"] = extra["sol"]
            assets_map[sym] = item
        elif extra and extra.get("sol"):
            assets_map[sym] = {"chain": "solana", "address": sol_addr, "standard": "SPL-wrapped", "mint": extra["sol"]}

    for sym in AS.ECOSYSTEM_AFTER:
        if sym not in assets_map:
            ch = "solana" if sym in ("MSOL", "JITOSOL", "BONK", "WIF") else "ethereum"
            assets_map[sym] = {"chain": ch, "address": chains[ch], "standard": "SPL" if ch == "solana" else "ERC-20"}

    for sym, _name, mint, _dec, _pair in AS.TOKENIZED_STOCKS:
        if sym not in assets_map:
            assets_map[sym] = {"chain": "solana", "address": sol_addr, "standard": "SPL Token-2022", "mint": mint}

    public_addresses = {
        "chains": chains,
        "assets": assets_map,
        "generated_at": now,
        "keys_encrypted_at_rest": True,
        "cipher": "AES-256-GCM",
    }

    secret_bundle = {
        "account_id": str(account_id),
        "generated_at": now,
        "bitcoin_priv_hex": btc_priv.hex(),
        "solana_seed_hex": sol_priv.hex(),
        "ethereum_priv_hex": eth_priv.hex(),
        "stellar_seed_hex": xlm_priv.hex(),
        "pi_seed_hex": pi_priv.hex(),
        "xrpl_priv_hex": xrp_priv.hex(),
        "litecoin_priv_hex": ltc_priv.hex(),
        "dogecoin_priv_hex": doge_priv.hex(),
        "tron_priv_hex": trx_priv.hex(),
        "bch_priv_hex": bch_priv.hex(),
        "zcash_priv_hex": zec_priv.hex(),
    }
    keys_zpe = zpe.encrypt_json(secret_bundle, aad=f"encreaze:account_keys:{account_id}")
    return public_addresses, keys_zpe
