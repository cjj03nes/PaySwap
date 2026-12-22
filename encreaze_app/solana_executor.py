"""Mainnet Solana swap and transfer executor (pure Python + OpenSSL libcrypto via ctypes).

Zero external pip dependencies — works identically locally and on Render.
Supports:
  - Live Jupiter v1 swap quote & transaction builder (lite-api.jup.ag/swap/v1, fallback api.jup.ag/swap/v1)
  - Real Ed25519 signing & verification via OpenSSL libcrypto (legacy & v0 versioned transactions)
  - Native SOL SystemProgram.Transfer + SPL Token / Token-2022 TransferChecked (with ATA derivation & optional idempotent ATA creation)
  - Live mainnet RPC reads, simulateTransaction dry-run, and strictly gated sendTransaction + confirmation polling
  - Noncustodial unsigned transaction output (base64) for browser wallets (Phantom / Solflare)

SAFETY INVARIANT:
  - Default dry_run=True, broadcast=False: NEVER calls sendTransaction unless broadcast=True AND dry_run=False
    AND live_trading.evaluate_live_order (all 7 gates: kill-switch off, LIVE mode, mainnet armed, solana armed,
    caps, slippage, simulation passed, audit logged) succeeds.
  - Private key material is NEVER logged, persisted in plaintext, or returned in any response.
"""
from __future__ import annotations

import base64
import ctypes
import ctypes.util
import hashlib
import json
import os
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal
from pathlib import Path
from typing import Any

from . import assets as AS
from . import live_trading as LT
from . import mainnet as MN
from .noncustodial import b58decode, b58encode
from .testnet_keys import ed25519_public, ed25519_sign

UA = "ENCREAZE-Solana-Executor/1"
TIMEOUT = 20

SYSTEM_PROGRAM_ID = b58decode("11111111111111111111111111111111")
TOKEN_PROGRAM_ID = b58decode("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA")
TOKEN_2022_PROGRAM_ID = b58decode("TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb")
ASSOCIATED_TOKEN_PROGRAM_ID = b58decode("ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL")

JUPITER_QUOTE_URLS = (
    "https://lite-api.jup.ag/swap/v1/quote",
    "https://api.jup.ag/swap/v1/quote",
)
JUPITER_SWAP_URLS = (
    "https://lite-api.jup.ag/swap/v1/swap",
    "https://api.jup.ag/swap/v1/swap",
)

# Verified Solana mainnet mints (matches encreaze_app/assets.py)
VERIFIED_SOLANA_MINTS: dict[str, dict[str, Any]] = {
    "SOL": {"mint": "So11111111111111111111111111111111111111112", "decimals": 9, "program": "native"},
    "WSOL": {"mint": "So11111111111111111111111111111111111111112", "decimals": 9, "program": "spl"},
    "USDC": {"mint": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "decimals": 6, "program": "spl"},
    "USDT": {"mint": "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB", "decimals": 6, "program": "spl"},
    "GBZS": {"mint": "C5cGHzFBVpVtdER8ap5hbQUtsURBC5MEzVqvzAEZn3T2", "decimals": 6, "program": "token2022"},
    "JUP": {"mint": "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN", "decimals": 6, "program": "spl"},
    "MSOL": {"mint": "mSoLzYCxHdYgdzU16g5QSh3i5K3z3KZK7ytfqcJm7So", "decimals": 9, "program": "spl"},
    "JITOSOL": {"mint": "J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn", "decimals": 9, "program": "spl"},
    "BONK": {"mint": "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263", "decimals": 5, "program": "spl"},
    "WIF": {"mint": "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm", "decimals": 6, "program": "spl"},
    "USDY": {"mint": "A1KLoBrKBde8Ty9qtNQUtq3C2ortoC3u7twggz7sEto6", "decimals": 6, "program": "spl"},
}


class SolanaExecutorError(Exception):
    def __init__(self, status: int, code: str, message: str, extra: dict | None = None):
        super().__init__(message)
        self.status = int(status)
        self.code = str(code)
        self.message = str(message)
        self.extra = extra or {}


# ---- OpenSSL Ed25519 signature verification ------------------------------------------------------------------------------
_lib = ctypes.CDLL(ctypes.util.find_library("crypto") or "libcrypto.so.3")
_lib.EVP_PKEY_new_raw_public_key.restype = ctypes.c_void_p
_lib.EVP_PKEY_new_raw_public_key.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t]
_lib.EVP_MD_CTX_new.restype = ctypes.c_void_p
_lib.EVP_MD_CTX_free.argtypes = [ctypes.c_void_p]
_lib.EVP_PKEY_free.argtypes = [ctypes.c_void_p]
_lib.EVP_DigestVerifyInit.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
_lib.EVP_DigestVerify.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p, ctypes.c_size_t]


def ed25519_verify(pub32: bytes, msg: bytes, sig64: bytes) -> bool:
    """Verify a 64-byte Ed25519 signature against a 32-byte public key and message using OpenSSL libcrypto."""
    if len(pub32) != 32 or len(sig64) != 64:
        return False
    pk = _lib.EVP_PKEY_new_raw_public_key(1087, None, pub32, 32)  # EVP_PKEY_ED25519
    ctx = _lib.EVP_MD_CTX_new()
    try:
        if not pk or not ctx:
            return False
        if _lib.EVP_DigestVerifyInit(ctx, None, None, None, pk) != 1:
            return False
        return _lib.EVP_DigestVerify(ctx, sig64, 64, msg, len(msg)) == 1
    finally:
        if ctx:
            _lib.EVP_MD_CTX_free(ctx)
        if pk:
            _lib.EVP_PKEY_free(pk)


# ---- Ed25519 curve check & PDA / ATA derivation --------------------------------------------------------------------------
_ED_P = (1 << 255) - 19
_ED_D = (-121665 * pow(121666, _ED_P - 2, _ED_P)) % _ED_P
_ED_I = pow(2, (_ED_P - 1) // 4, _ED_P)


def _is_on_ed25519_curve(b32: bytes) -> bool:
    """Return True iff 32-byte compressed point decodes to a valid point on Edwards25519."""
    if len(b32) != 32:
        return False
    y_int = int.from_bytes(b32, "little")
    sign = (y_int >> 255) & 1
    y = y_int & ((1 << 255) - 1)
    if y >= _ED_P:
        return False
    y2 = (y * y) % _ED_P
    u = (y2 - 1) % _ED_P
    v = (_ED_D * y2 + 1) % _ED_P
    x2 = (u * pow(v, _ED_P - 2, _ED_P)) % _ED_P
    if x2 == 0:
        return sign == 0
    x = pow(x2, (_ED_P + 3) // 8, _ED_P)
    if (x * x - x2) % _ED_P != 0:
        x = (x * _ED_I) % _ED_P
    return (x * x - x2) % _ED_P == 0


def find_program_address(seeds: list[bytes], program_id: bytes) -> tuple[bytes, int]:
    """Derive a Solana Program Derived Address (off-curve Ed25519 point)."""
    for bump in range(255, -1, -1):
        h = hashlib.sha256(b"".join(seeds) + bytes([bump]) + program_id + b"ProgramDerivedAddress").digest()
        if not _is_on_ed25519_curve(h):
            return h, bump
    raise SolanaExecutorError(500, "PDA_DERIVATION_FAILED", "unable to find valid off-curve PDA")


def derive_ata(owner: str | bytes, mint: str | bytes, token_program: str | bytes = TOKEN_PROGRAM_ID) -> bytes:
    """Derive the Associated Token Account (ATA) 32-byte address for owner + mint + token program."""
    owner_b = b58decode(owner) if isinstance(owner, str) else owner
    mint_b = b58decode(mint) if isinstance(mint, str) else mint
    prog_b = b58decode(token_program) if isinstance(token_program, str) else token_program
    if len(owner_b) != 32 or len(mint_b) != 32 or len(prog_b) != 32:
        raise SolanaExecutorError(400, "INVALID_PUBKEY", "Solana public keys must be 32 bytes")
    pda, _ = find_program_address([owner_b, prog_b, mint_b], ASSOCIATED_TOKEN_PROGRAM_ID)
    return pda


# ---- Asset / mint lookup -------------------------------------------------------------------------------------------------
def resolve_solana_asset(symbol_or_mint: str) -> dict[str, Any]:
    """Resolve a symbol (SOL, USDC, USDT, GBZS, pBOT, xStocks, ...) or base58 mint to {symbol, mint, decimals, program}."""
    raw = str(symbol_or_mint or "").strip()
    if not raw:
        raise SolanaExecutorError(400, "INVALID_ASSET", "asset symbol or mint is required")
    up = raw.upper()
    if up == "PBOT":
        pbot_mint = (os.environ.get("PBOT_SOLANA_MINT") or "").strip()
        if pbot_mint:
            pbot_dec = int(os.environ.get("PBOT_SOLANA_DECIMALS") or "9")
            pbot_prog = (os.environ.get("PBOT_SOLANA_PROGRAM") or "token2022").strip().lower()
            return {"symbol": "pBOT", "mint": pbot_mint, "decimals": pbot_dec, "program": pbot_prog}
        raise SolanaExecutorError(400, "PBOT_NOT_DEPLOYED_YET", "$pBOT has no deployed Solana mint yet; run POST /api/mainnet/mint/plan to prepare deployment")
    if up in VERIFIED_SOLANA_MINTS:
        return {"symbol": up, **VERIFIED_SOLANA_MINTS[up]}
    for gsym, gm in AS.GIVEN_MINTS.items():
        if gsym.upper() == up:
            if not gm.get("verified") or gm.get("decimals") is None:
                raise SolanaExecutorError(
                    400,
                    "UNVERIFIED_ONCHAIN_MINT",
                    f"{gsym} ({gm.get('mint')}) is not verified on Solana mainnet (no on-chain mint account found)",
                )
            prog = "token2022" if str(gm.get("program") or "").lower().replace("-", "") == "token2022" else "spl"
            return {"symbol": gsym, "mint": str(gm["mint"]), "decimals": int(gm["decimals"]), "program": prog}
    for sym, _name, _chain, _cg, extra in AS.OWNER_42:
        if sym.upper() == up and extra and extra.get("sol"):
            raw_dec = extra.get("decimals")
            if raw_dec is None:
                raise SolanaExecutorError(400, "UNVERIFIED_ONCHAIN_MINT", f"{sym} has no verified on-chain decimals on Solana mainnet")
            dec = int(raw_dec)
            prog = "token2022" if extra.get("token2022") else "spl"
            return {"symbol": sym.upper(), "mint": str(extra["sol"]), "decimals": dec, "program": prog}
    for sym, _name, mint, dec, _pair in AS.TOKENIZED_STOCKS:
        if sym.upper() == up:
            return {"symbol": sym.upper(), "mint": str(mint), "decimals": int(dec), "program": "token2022"}
    try:
        dec_b = b58decode(raw)
        if len(dec_b) == 32:
            return {"symbol": raw, "mint": raw, "decimals": 6, "program": "spl"}
    except Exception:
        pass
    raise SolanaExecutorError(400, "UNSUPPORTED_SOLANA_ASSET", f"unsupported Solana asset: {symbol_or_mint!r}")


# ---- Compact-u16 & Solana Transaction Serialization / Signing ------------------------------------------------------------
def encode_compact_u16(n: int) -> bytes:
    if n < 0 or n > 0xFFFF:
        raise ValueError("compact-u16 out of range")
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def decode_compact_u16(buf: bytes, offset: int = 0) -> tuple[int, int]:
    val = 0
    shift = 0
    i = offset
    while True:
        if i >= len(buf):
            raise ValueError("truncated compact-u16")
        b = buf[i]
        i += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, i
        shift += 7
        if shift > 14:
            raise ValueError("invalid compact-u16")


def parse_solana_tx(tx_bytes: bytes) -> dict[str, Any]:
    """Parse a legacy or v0 versioned Solana wire transaction into signatures, message, version, and static keys."""
    if not tx_bytes or len(tx_bytes) < 68:
        raise SolanaExecutorError(400, "INVALID_TX", "Solana transaction bytes too short")
    sig_count, off = decode_compact_u16(tx_bytes, 0)
    sigs_end = off + 64 * sig_count
    if sigs_end >= len(tx_bytes):
        raise SolanaExecutorError(400, "INVALID_TX", "truncated signature section")
    sigs = [tx_bytes[off + 64 * i:off + 64 * (i + 1)] for i in range(sig_count)]
    msg = tx_bytes[sigs_end:]
    first = msg[0]
    if first & 0x80:
        version: int | str = first & 0x7F
        hdr_off = 1
    else:
        version = "legacy"
        hdr_off = 0
    if len(msg) < hdr_off + 4:
        raise SolanaExecutorError(400, "INVALID_TX", "truncated Solana message header")
    num_req_sigs = msg[hdr_off]
    num_ro_signed = msg[hdr_off + 1]
    num_ro_unsigned = msg[hdr_off + 2]
    key_count, k_off = decode_compact_u16(msg, hdr_off + 3)
    keys_end = k_off + 32 * key_count
    if keys_end > len(msg):
        raise SolanaExecutorError(400, "INVALID_TX", "truncated static account keys")
    keys = [msg[k_off + 32 * i:k_off + 32 * (i + 1)] for i in range(key_count)]
    return {
        "version": version,
        "sig_offset": off,
        "sig_count": sig_count,
        "signatures": sigs,
        "message": msg,
        "num_required_signatures": num_req_sigs,
        "num_readonly_signed": num_ro_signed,
        "num_readonly_unsigned": num_ro_unsigned,
        "static_account_keys": keys,
    }


def sign_solana_transaction(tx_bytes: bytes, signer_seed32: bytes) -> tuple[bytes, str]:
    """Sign a legacy or v0 versioned Solana transaction with signer_seed32 (Ed25519)."""
    if len(signer_seed32) != 32:
        raise SolanaExecutorError(400, "INVALID_SIGNER_KEY", "Solana Ed25519 seed must be 32 bytes")
    pub32 = ed25519_public(signer_seed32)
    parsed = parse_solana_tx(tx_bytes)
    req_keys = parsed["static_account_keys"][:parsed["num_required_signatures"]]
    try:
        idx = req_keys.index(pub32)
    except ValueError:
        raise SolanaExecutorError(400, "SIGNER_NOT_IN_TX", "signer public key is not a required signer on this transaction") from None
    sig = ed25519_sign(signer_seed32, parsed["message"])
    if not ed25519_verify(pub32, parsed["message"], sig):
        raise SolanaExecutorError(500, "SIG_SELF_VERIFY_FAILED", "Ed25519 signature self-verification failed")
    out = bytearray(tx_bytes)
    start = parsed["sig_offset"] + 64 * idx
    out[start:start + 64] = sig
    return bytes(out), b58encode(sig)


def verify_solana_transaction_signature(tx_bytes: bytes, signer_pubkey: str | bytes | None = None) -> dict[str, Any]:
    """Verify signer signature(s) embedded in a signed Solana transaction."""
    parsed = parse_solana_tx(tx_bytes)
    req = parsed["num_required_signatures"]
    results = []
    for i in range(min(req, parsed["sig_count"])):
        pub = parsed["static_account_keys"][i]
        sig = parsed["signatures"][i]
        if signer_pubkey is not None:
            want = b58decode(signer_pubkey) if isinstance(signer_pubkey, str) else signer_pubkey
            if pub != want:
                continue
        ok = ed25519_verify(pub, parsed["message"], sig)
        results.append({"pubkey": b58encode(pub), "signature": b58encode(sig), "valid": ok})
    return {
        "version": parsed["version"],
        "valid": bool(results) and all(r["valid"] for r in results),
        "signers": results,
    }


def _compile_legacy_tx(
    payer_pub32: bytes,
    recent_blockhash: str,
    instructions: list[tuple[bytes, list[tuple[bytes, bool, bool]], bytes]],
) -> bytes:
    """Compile a legacy unsigned Solana transaction (with 64-byte zero signature placeholders)."""
    bh = b58decode(recent_blockhash)
    if len(bh) != 32:
        raise SolanaExecutorError(400, "INVALID_BLOCKHASH", "recent_blockhash must decode to 32 bytes")

    meta: dict[bytes, list[bool]] = {payer_pub32: [True, True]}
    for prog_id, accts, _data in instructions:
        for pk, is_sig, is_wr in accts:
            cur = meta.get(pk)
            if cur is None:
                meta[pk] = [bool(is_sig), bool(is_wr)]
            else:
                cur[0] = cur[0] or bool(is_sig)
                cur[1] = cur[1] or bool(is_wr)
        if prog_id not in meta:
            meta[prog_id] = [False, False]

    w_signers = [payer_pub32] + [k for k, v in meta.items() if k != payer_pub32 and v[0] and v[1]]
    ro_signers = [k for k, v in meta.items() if v[0] and not v[1]]
    w_non = [k for k, v in meta.items() if not v[0] and v[1]]
    ro_non = [k for k, v in meta.items() if not v[0] and not v[1]]
    ordered = w_signers + ro_signers + w_non + ro_non
    key_index = {k: i for i, k in enumerate(ordered)}

    num_req_sigs = len(w_signers) + len(ro_signers)
    msg = bytearray()
    msg += bytes([num_req_sigs, len(ro_signers), len(ro_non)])
    msg += encode_compact_u16(len(ordered))
    for k in ordered:
        msg += k
    msg += bh
    msg += encode_compact_u16(len(instructions))
    for prog_id, accts, data in instructions:
        msg.append(key_index[prog_id])
        msg += encode_compact_u16(len(accts))
        for pk, _s, _w in accts:
            msg.append(key_index[pk])
        msg += encode_compact_u16(len(data))
        msg += data

    return encode_compact_u16(num_req_sigs) + (b"\x00" * 64 * num_req_sigs) + bytes(msg)


def build_sol_transfer_tx(from_pubkey: str, to_pubkey: str, lamports: int, recent_blockhash: str) -> bytes:
    """Build an unsigned native SOL SystemProgram.Transfer transaction."""
    if lamports <= 0:
        raise SolanaExecutorError(400, "INVALID_AMOUNT", "lamports must be > 0")
    src = b58decode(from_pubkey)
    dst = b58decode(to_pubkey)
    if len(src) != 32 or len(dst) != 32:
        raise SolanaExecutorError(400, "INVALID_ADDRESS", "Solana addresses must be 32-byte base58 public keys")
    data = struct.pack("<IQ", 2, int(lamports))
    ix = (SYSTEM_PROGRAM_ID, [(src, True, True), (dst, False, True)], data)
    return _compile_legacy_tx(src, recent_blockhash, [ix])


def build_spl_transfer_tx(
    from_owner: str,
    to_owner: str,
    mint: str,
    amount_raw: int,
    decimals: int,
    recent_blockhash: str,
    token_program: str = "spl",
    create_destination_ata: bool = True,
) -> bytes:
    """Build an unsigned SPL Token / Token-2022 TransferChecked transaction (with optional idempotent ATA creation)."""
    if amount_raw <= 0:
        raise SolanaExecutorError(400, "INVALID_AMOUNT", "amount_raw must be > 0")
    src_owner = b58decode(from_owner)
    dst_owner = b58decode(to_owner)
    mint_b = b58decode(mint)
    if len(src_owner) != 32 or len(dst_owner) != 32 or len(mint_b) != 32:
        raise SolanaExecutorError(400, "INVALID_ADDRESS", "invalid Solana base58 pubkey")
    prog_b = TOKEN_2022_PROGRAM_ID if token_program == "token2022" else TOKEN_PROGRAM_ID
    src_ata = derive_ata(src_owner, mint_b, prog_b)
    dst_ata = derive_ata(dst_owner, mint_b, prog_b)

    ixs: list[tuple[bytes, list[tuple[bytes, bool, bool]], bytes]] = []
    if create_destination_ata:
        ixs.append((
            ASSOCIATED_TOKEN_PROGRAM_ID,
            [
                (src_owner, True, True),
                (dst_ata, False, True),
                (dst_owner, False, False),
                (mint_b, False, False),
                (SYSTEM_PROGRAM_ID, False, False),
                (prog_b, False, False),
            ],
            bytes([1]),
        ))
    xfer_data = struct.pack("<BQB", 12, int(amount_raw), int(decimals))
    ixs.append((
        prog_b,
        [
            (src_ata, False, True),
            (mint_b, False, False),
            (dst_ata, False, True),
            (src_owner, True, False),
        ],
        xfer_data,
    ))
    return _compile_legacy_tx(src_owner, recent_blockhash, ixs)


# ---- HTTP / RPC helpers --------------------------------------------------------------------------------------------------
def solana_rpc_url() -> str:
    url = (os.environ.get("SOLANA_RPC_URL") or "").strip() or MN.DEFAULT_MAINNET_RPCS["solana"][0]
    return MN.validate_https_rpc_url(url)


def _http_json(url: str, method: str = "GET", payload: dict | None = None, timeout: int = TIMEOUT) -> tuple[int, Any, float]:
    MN.validate_https_rpc_url(url)
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"User-Agent": UA, "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    t0 = time.perf_counter()
    try:
        with MN.build_safe_https_opener().open(req, timeout=timeout) as r:
            raw = r.read(2_000_000)
            status = r.status
    except urllib.error.HTTPError as e:
        raw = e.read(2_000_000)
        status = e.code
    ms = round((time.perf_counter() - t0) * 1000, 1)
    try:
        body = json.loads(raw.decode("utf-8", "replace")) if raw else None
    except ValueError:
        body = raw.decode("utf-8", "replace")[:500]
    return status, body, ms


def solana_rpc(method: str, params: list | None = None, rpc_url: str | None = None, timeout: int = TIMEOUT) -> tuple[dict, float]:
    url = MN.validate_https_rpc_url(rpc_url) if rpc_url else solana_rpc_url()
    status, body, ms = _http_json(url, "POST", {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or []}, timeout=timeout)
    if not isinstance(body, dict):
        raise SolanaExecutorError(502, "SOLANA_RPC_ERROR", f"HTTP {status} non-JSON response from Solana RPC")
    if "error" in body and body["error"]:
        raise SolanaExecutorError(502, "SOLANA_RPC_ERROR", f"Solana RPC {method} error: {body['error']}", extra={"rpc_error": body["error"]})
    return body, ms


def get_latest_blockhash(rpc_url: str | None = None) -> dict[str, Any]:
    res, ms = solana_rpc("getLatestBlockhash", [{"commitment": "finalized"}], rpc_url=rpc_url)
    val = (res.get("result") or {}).get("value") or {}
    bh = val.get("blockhash")
    if not bh:
        raise SolanaExecutorError(502, "SOLANA_BLOCKHASH_MISSING", "Solana RPC returned no blockhash")
    return {"blockhash": bh, "last_valid_block_height": val.get("lastValidBlockHeight"), "latency_ms": ms}


def get_sol_balance_lamports(address: str, rpc_url: str | None = None) -> int:
    res, _ = solana_rpc("getBalance", [address, {"commitment": "confirmed"}], rpc_url=rpc_url)
    return int(((res.get("result") or {}).get("value")) or 0)


def get_spl_balance_raw(owner: str, mint: str, rpc_url: str | None = None) -> int:
    res, _ = solana_rpc(
        "getTokenAccountsByOwner",
        [owner, {"mint": mint}, {"encoding": "jsonParsed", "commitment": "confirmed"}],
        rpc_url=rpc_url,
    )
    total = 0
    for acct in ((res.get("result") or {}).get("value") or []):
        info = (((acct.get("account") or {}).get("data") or {}).get("parsed") or {}).get("info") or {}
        amt = (info.get("tokenAmount") or {}).get("amount")
        if amt is not None:
            total += int(amt)
    return total


def simulate_transaction(tx_bytes: bytes, rpc_url: str | None = None, sig_verify: bool = False) -> dict[str, Any]:
    b64 = base64.b64encode(tx_bytes).decode("ascii")
    res, ms = solana_rpc(
        "simulateTransaction",
        [b64, {"encoding": "base64", "sigVerify": bool(sig_verify), "replaceRecentBlockhash": not sig_verify, "commitment": "processed"}],
        rpc_url=rpc_url,
    )
    val = (res.get("result") or {}).get("value") or {}
    return {
        "ok": val.get("err") is None,
        "err": val.get("err"),
        "units_consumed": val.get("unitsConsumed"),
        "logs": (val.get("logs") or [])[:20],
        "latency_ms": ms,
    }


def poll_confirmation(signature: str, rpc_url: str | None = None, timeout_s: float = 30.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        res, _ = solana_rpc("getSignatureStatuses", [[signature], {"searchTransactionHistory": True}], rpc_url=rpc_url)
        statuses = ((res.get("result") or {}).get("value")) or []
        st = statuses[0] if statuses else None
        if isinstance(st, dict):
            if st.get("err") is not None:
                return {"confirmed": False, "status": "failed", "err": st.get("err"), "slot": st.get("slot")}
            conf = st.get("confirmationStatus")
            if conf in ("confirmed", "finalized"):
                return {"confirmed": True, "status": conf, "slot": st.get("slot")}
        time.sleep(1.5)
    return {"confirmed": False, "status": "timeout", "signature": signature}


# ---- Live Jupiter v1 Quote & Swap Transaction ----------------------------------------------------------------------------
def jupiter_quote(
    input_asset: str,
    output_asset: str,
    amount_ui: float | str | Decimal,
    slippage_bps: int = 50,
) -> dict[str, Any]:
    """Fetch a live Solana mainnet swap quote from Jupiter v1 (lite-api.jup.ag with fallback to api.jup.ag)."""
    in_meta = resolve_solana_asset(input_asset)
    out_meta = resolve_solana_asset(output_asset)
    if in_meta["mint"] == out_meta["mint"]:
        raise SolanaExecutorError(400, "SAME_ASSET_SWAP", "input and output Solana assets must differ")
    amt_dec = Decimal(str(amount_ui))
    if amt_dec <= 0:
        raise SolanaExecutorError(400, "INVALID_AMOUNT", "amount must be positive")
    amount_raw = int(amt_dec * (Decimal(10) ** int(in_meta["decimals"])))
    if amount_raw <= 0:
        raise SolanaExecutorError(400, "AMOUNT_TOO_SMALL", "amount converts to 0 base units")

    qs = urllib.parse.urlencode({
        "inputMint": in_meta["mint"],
        "outputMint": out_meta["mint"],
        "amount": str(amount_raw),
        "slippageBps": str(int(slippage_bps)),
    })
    last_err = "no Jupiter endpoint responded"
    for base_url in JUPITER_QUOTE_URLS:
        url = f"{base_url}?{qs}"
        try:
            status, body, ms = _http_json(url, "GET")
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last_err = f"{type(e).__name__}: {e}"
            continue
        if status == 200 and isinstance(body, dict) and body.get("outAmount"):
            out_raw = int(body["outAmount"])
            out_ui = Decimal(out_raw) / (Decimal(10) ** int(out_meta["decimals"]))
            return {
                "chain": "solana",
                "provider": "jupiter_v1",
                "endpoint": base_url,
                "input_asset": in_meta["symbol"],
                "output_asset": out_meta["symbol"],
                "input_mint": in_meta["mint"],
                "output_mint": out_meta["mint"],
                "in_amount_raw": str(amount_raw),
                "in_amount_ui": str(amt_dec),
                "out_amount_raw": str(out_raw),
                "out_amount_ui": format(out_ui.normalize(), "f"),
                "other_amount_threshold": str(body.get("otherAmountThreshold") or ""),
                "price_impact_pct": str(body.get("priceImpactPct") or "0"),
                "slippage_bps": int(body.get("slippageBps", slippage_bps)),
                "route_legs": len(body.get("routePlan") or []),
                "latency_ms": ms,
                "quote_response": body,
            }
        last_err = f"HTTP {status}: {str(body)[:200]}"
    raise SolanaExecutorError(502, "JUPITER_QUOTE_FAILED", f"Jupiter v1 quote unavailable: {last_err}")


def jupiter_build_swap_tx(quote_response: dict, user_public_key: str, wrap_and_unwrap_sol: bool = True) -> dict[str, Any]:
    """Request an unsigned mainnet swap transaction from Jupiter v1 /swap/v1/swap."""
    payload = {
        "quoteResponse": quote_response,
        "userPublicKey": user_public_key,
        "wrapAndUnwrapSol": bool(wrap_and_unwrap_sol),
        "dynamicComputeUnitLimit": True,
    }
    last_err = "no Jupiter swap endpoint responded"
    for url in JUPITER_SWAP_URLS:
        try:
            status, body, ms = _http_json(url, "POST", payload)
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last_err = f"{type(e).__name__}: {e}"
            continue
        if status == 200 and isinstance(body, dict) and body.get("swapTransaction"):
            return {
                "endpoint": url,
                "swap_transaction_b64": body["swapTransaction"],
                "last_valid_block_height": body.get("lastValidBlockHeight"),
                "latency_ms": ms,
            }
        last_err = f"HTTP {status}: {str(body)[:200]}"
    raise SolanaExecutorError(502, "JUPITER_SWAP_BUILD_FAILED", f"Jupiter v1 swap build failed: {last_err}")


# ---- High-level Gated Swap & Transfer Execution --------------------------------------------------------------------------
def execute_swap(
    *,
    input_asset: str,
    output_asset: str,
    amount_ui: float | str | Decimal,
    user_pubkey: str,
    signer_seed32: bytes | None = None,
    slippage_bps: int = 50,
    notional_usd: float = 0.0,
    dry_run: bool = True,
    broadcast: bool = False,
    actor: str = "owner",
    rpc_url: str | None = None,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """Quote, build, optionally sign & simulate, and (only when armed + broadcast=True + dry_run=False) broadcast a Solana swap."""
    quote = jupiter_quote(input_asset, output_asset, amount_ui, slippage_bps=slippage_bps)
    want_broadcast = bool(broadcast) and not bool(dry_run)

    in_meta = resolve_solana_asset(input_asset)
    needed_raw = int(quote["in_amount_raw"])
    if want_broadcast:
        if in_meta["program"] == "native":
            bal = get_sol_balance_lamports(user_pubkey, rpc_url=rpc_url)
        else:
            bal = get_spl_balance_raw(user_pubkey, in_meta["mint"], rpc_url=rpc_url)
        if bal < needed_raw:
            raise SolanaExecutorError(
                422,
                "INSUFFICIENT_ONCHAIN_BALANCE",
                f"wallet {user_pubkey} has {bal} raw units of {in_meta['symbol']} (need {needed_raw})",
                extra={"chain": "solana", "asset": in_meta["symbol"], "balance_raw": bal, "required_raw": needed_raw},
            )

    built = jupiter_build_swap_tx(quote["quote_response"], user_public_key=user_pubkey)
    tx_bytes = base64.b64decode(built["swap_transaction_b64"])
    sig_b58: str | None = None
    signed = False
    if signer_seed32 is not None:
        tx_bytes, sig_b58 = sign_solana_transaction(tx_bytes, signer_seed32)
        signed = True

    sim = simulate_transaction(tx_bytes, rpc_url=rpc_url, sig_verify=signed)
    result: dict[str, Any] = {
        "chain": "solana",
        "kind": "swap",
        "dry_run": not want_broadcast,
        "broadcast": False,
        "signed": signed,
        "noncustodial_unsigned_tx_b64": None if signed else built["swap_transaction_b64"],
        "quote": {k: v for k, v in quote.items() if k != "quote_response"},
        "simulation": sim,
        "signature": sig_b58,
    }
    if not want_broadcast:
        return result

    if not signed:
        raise SolanaExecutorError(400, "SIGNER_REQUIRED", "signer_seed32 is required to broadcast a custodial Solana swap")
    if not sim["ok"]:
        raise SolanaExecutorError(422, "SIMULATION_FAILED", f"Solana pre-broadcast simulation failed: {sim.get('err')}", extra={"simulation": sim})

    preflight = LT.evaluate_live_order(
        {
            "chain": "solana",
            "asset": in_meta["symbol"],
            "backing_asset": resolve_solana_asset(output_asset)["symbol"],
            "notional_usd": MN.resolve_live_notional_usd(notional_usd),
            "slippage_bps": int(slippage_bps),
            "simulated": True,
            "principal_protected": True,
        },
        actor=actor,
        data_dir=data_dir,
    )
    b64_signed = base64.b64encode(tx_bytes).decode("ascii")
    send_res, _ = solana_rpc(
        "sendTransaction",
        [b64_signed, {"encoding": "base64", "skipPreflight": False, "preflightCommitment": "confirmed"}],
        rpc_url=rpc_url,
    )
    tx_sig = str(send_res.get("result") or sig_b58 or "")
    conf = poll_confirmation(tx_sig, rpc_url=rpc_url)
    result.update({
        "broadcast": True,
        "signature": tx_sig,
        "confirmation": conf,
        "preflight_audit_hash": preflight["audit_entry_hash"],
    })
    return result


def execute_transfer(
    *,
    asset: str,
    amount_ui: float | str | Decimal,
    from_pubkey: str,
    to_pubkey: str,
    signer_seed32: bytes | None = None,
    notional_usd: float = 0.0,
    dry_run: bool = True,
    broadcast: bool = False,
    actor: str = "owner",
    rpc_url: str | None = None,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """Build, sign/simulate, and (only when armed + broadcast=True + dry_run=False) broadcast a native SOL or SPL/Token-2022 transfer."""
    meta = resolve_solana_asset(asset)
    amt_dec = Decimal(str(amount_ui))
    if amt_dec <= 0:
        raise SolanaExecutorError(400, "INVALID_AMOUNT", "transfer amount must be positive")
    amount_raw = int(amt_dec * (Decimal(10) ** int(meta["decimals"])))
    if amount_raw <= 0:
        raise SolanaExecutorError(400, "AMOUNT_TOO_SMALL", "amount converts to 0 base units")

    want_broadcast = bool(broadcast) and not bool(dry_run)
    if want_broadcast:
        if meta["program"] == "native":
            bal = get_sol_balance_lamports(from_pubkey, rpc_url=rpc_url)
            need = amount_raw + 5000
        else:
            bal = get_spl_balance_raw(from_pubkey, meta["mint"], rpc_url=rpc_url)
            need = amount_raw
        if bal < need:
            raise SolanaExecutorError(
                422,
                "INSUFFICIENT_ONCHAIN_BALANCE",
                f"wallet {from_pubkey} has {bal} raw units of {meta['symbol']} (need {need})",
                extra={"chain": "solana", "asset": meta["symbol"], "balance_raw": bal, "required_raw": need},
            )

    bh = get_latest_blockhash(rpc_url=rpc_url)
    if meta["program"] == "native":
        unsigned = build_sol_transfer_tx(from_pubkey, to_pubkey, amount_raw, bh["blockhash"])
    else:
        unsigned = build_spl_transfer_tx(
            from_pubkey, to_pubkey, meta["mint"], amount_raw, int(meta["decimals"]),
            bh["blockhash"], token_program=meta["program"], create_destination_ata=True,
        )

    signed = False
    sig_b58: str | None = None
    tx_bytes = unsigned
    if signer_seed32 is not None:
        tx_bytes, sig_b58 = sign_solana_transaction(unsigned, signer_seed32)
        signed = True

    sim = simulate_transaction(tx_bytes, rpc_url=rpc_url, sig_verify=signed)
    result: dict[str, Any] = {
        "chain": "solana",
        "kind": "transfer",
        "asset": meta["symbol"],
        "mint": meta["mint"],
        "from": from_pubkey,
        "to": to_pubkey,
        "amount_ui": str(amt_dec),
        "amount_raw": str(amount_raw),
        "blockhash": bh["blockhash"],
        "dry_run": not want_broadcast,
        "broadcast": False,
        "signed": signed,
        "noncustodial_unsigned_tx_b64": None if signed else base64.b64encode(unsigned).decode("ascii"),
        "simulation": sim,
        "signature": sig_b58,
    }
    if not want_broadcast:
        return result

    if not signed:
        raise SolanaExecutorError(400, "SIGNER_REQUIRED", "signer_seed32 is required to broadcast a Solana transfer")
    if not sim["ok"]:
        raise SolanaExecutorError(422, "SIMULATION_FAILED", f"Solana transfer simulation failed: {sim.get('err')}", extra={"simulation": sim})

    preflight = LT.evaluate_live_order(
        {
            "chain": "solana",
            "asset": meta["symbol"],
            "backing_asset": "USDC" if meta["symbol"] != "USDC" else "SOL",
            "notional_usd": MN.resolve_live_notional_usd(notional_usd),
            "slippage_bps": 0,
            "simulated": True,
            "principal_protected": True,
        },
        actor=actor,
        data_dir=data_dir,
    )
    b64_signed = base64.b64encode(tx_bytes).decode("ascii")
    send_res, _ = solana_rpc(
        "sendTransaction",
        [b64_signed, {"encoding": "base64", "skipPreflight": False, "preflightCommitment": "confirmed"}],
        rpc_url=rpc_url,
    )
    tx_sig = str(send_res.get("result") or sig_b58 or "")
    conf = poll_confirmation(tx_sig, rpc_url=rpc_url)
    result.update({
        "broadcast": True,
        "signature": tx_sig,
        "confirmation": conf,
        "preflight_audit_hash": preflight["audit_entry_hash"],
    })
    return result


# ---- Unsigned Solana SPL / Token-2022 Custom Token Deployment Planner (t298u) --------------------------------------------
U64_MAX = (1 << 64) - 1
MINT_ACCOUNT_SIZE = 82
ATA_ACCOUNT_SIZE = 165
BASE_FEE_PER_SIG_LAMPORTS = 5_000


def build_solana_token_deploy_plan(
    *,
    symbol: str = "pBOT",
    name: str = "Prediction Market Optimizer",
    max_supply: int = 100_000_000,
    requested_decimals: int = 18,
    starting_price_usd: float = 5.0,
    payer_pubkey: str,
    mint_pubkey: str | None = None,
    program: str = "token2022",
    decimals_override: int | None = None,
    rpc_url: str | None = None,
) -> dict[str, Any]:
    """Build an UNSIGNED Solana custom token deployment plan + transaction (CreateAccount + InitializeMint2 +
    CreateATAIdempotent + MintTo) using live mainnet rent-exemption and blockhash.
    NEVER signs, NEVER broadcasts, NEVER spends SOL.
    """
    payer_b = b58decode(payer_pubkey)
    if len(payer_b) != 32:
        raise SolanaExecutorError(400, "INVALID_PAYER", "payer_pubkey must be a valid 32-byte Solana address")
    if max_supply <= 0:
        raise SolanaExecutorError(400, "INVALID_SUPPLY", "max_supply must be positive")
    if requested_decimals < 0 or requested_decimals > 18:
        raise SolanaExecutorError(400, "INVALID_DECIMALS", "requested_decimals must be between 0 and 18")

    # Compute maximum decimals that fit max_supply inside Solana's u64 raw amount limit
    max_u64_decimals = 0
    for d in range(19):
        if max_supply * (10 ** d) <= U64_MAX:
            max_u64_decimals = d
    u64_overflow = (max_supply * (10 ** requested_decimals)) > U64_MAX

    if decimals_override is not None:
        effective_decimals = int(decimals_override)
        if effective_decimals < 0 or (max_supply * (10 ** effective_decimals)) > U64_MAX:
            raise SolanaExecutorError(
                400,
                "U64_SUPPLY_OVERFLOW",
                f"max_supply={max_supply} at decimals={effective_decimals} overflows Solana SPL u64::MAX ({U64_MAX}); max decimals for this supply is {max_u64_decimals}",
            )
    else:
        effective_decimals = min(requested_decimals, 9) if u64_overflow else requested_decimals

    raw_supply = max_supply * (10 ** effective_decimals)
    prog_id = TOKEN_2022_PROGRAM_ID if str(program or "token2022").lower().replace("-", "") == "token2022" else TOKEN_PROGRAM_ID
    prog_label = "Token-2022" if prog_id == TOKEN_2022_PROGRAM_ID else "SPL Token"

    # Use provided mint_pubkey or generate a fresh ephemeral placeholder pubkey (private key immediately discarded; unsigned plan only)
    if mint_pubkey:
        mint_b = b58decode(mint_pubkey)
        if len(mint_b) != 32:
            raise SolanaExecutorError(400, "INVALID_MINT_PUBKEY", "mint_pubkey must be a valid 32-byte Solana address")
        mint_b58 = mint_pubkey
        mint_ephemeral = False
    else:
        mint_seed = os.urandom(32)
        mint_b = ed25519_public(mint_seed)
        del mint_seed
        mint_b58 = b58encode(mint_b)
        mint_ephemeral = True

    ata_b = derive_ata(payer_b, mint_b, prog_id)
    ata_b58 = b58encode(ata_b)

    # Live mainnet rent exemption + blockhash + payer balance
    r_mint, _ = solana_rpc("getMinimumBalanceForRentExemption", [MINT_ACCOUNT_SIZE], rpc_url=rpc_url)
    r_ata, _ = solana_rpc("getMinimumBalanceForRentExemption", [ATA_ACCOUNT_SIZE], rpc_url=rpc_url)
    rent_mint = int(r_mint["result"])
    rent_ata = int(r_ata["result"])
    bh = get_latest_blockhash(rpc_url=rpc_url)
    payer_bal_lamports = get_sol_balance_lamports(payer_pubkey, rpc_url=rpc_url)

    # Instruction 1: SystemProgram::CreateAccount (index 0: u32=0, u64 lamports, u64 space, 32-byte owner)
    ix_create = (
        SYSTEM_PROGRAM_ID,
        [(payer_b, True, True), (mint_b, True, True)],
        struct.pack("<IQQ", 0, rent_mint, MINT_ACCOUNT_SIZE) + prog_id,
    )
    # Instruction 2: TokenProgram::InitializeMint2 (opcode 20: u8=20, u8 decimals, 32B mint_authority, u8 has_freeze=0)
    ix_init_mint = (
        prog_id,
        [(mint_b, False, True)],
        bytes([20, effective_decimals]) + payer_b + bytes([0]),
    )
    # Instruction 3: AssociatedTokenProgram::CreateIdempotent (opcode 1)
    ix_create_ata = (
        ASSOCIATED_TOKEN_PROGRAM_ID,
        [
            (payer_b, True, True),
            (ata_b, False, True),
            (payer_b, False, False),
            (mint_b, False, False),
            (SYSTEM_PROGRAM_ID, False, False),
            (prog_id, False, False),
        ],
        bytes([1]),
    )
    # Instruction 4: TokenProgram::MintTo (opcode 7: u8=7, u64 raw_supply)
    ix_mint_to = (
        prog_id,
        [(mint_b, False, True), (ata_b, False, True), (payer_b, True, False)],
        bytes([7]) + struct.pack("<Q", raw_supply),
    )

    unsigned_tx = _compile_legacy_tx(payer_b, bh["blockhash"], [ix_create, ix_init_mint, ix_create_ata, ix_mint_to])
    base_fee_lamports = 2 * BASE_FEE_PER_SIG_LAMPORTS  # 2 required signers: payer + mint keypair
    total_min_lamports = rent_mint + rent_ata + base_fee_lamports
    recommended_lamports = max(total_min_lamports + 5_000_000, 10_000_000)  # >= 0.01 SOL buffer

    return {
        "chain": "solana",
        "kind": "custom_token_deploy_plan",
        "signed": False,
        "broadcast": False,
        "dry_run": True,
        "non_pumpfun_custom_mint": True,
        "token": {
            "symbol": symbol,
            "name": name,
            "program": prog_label,
            "program_id": b58encode(prog_id),
            "max_supply": max_supply,
            "starting_price_usd": float(starting_price_usd),
            "requested_decimals": requested_decimals,
            "effective_decimals_in_tx": effective_decimals,
            "raw_supply_u64": raw_supply,
            "u64_max": U64_MAX,
            "u64_overflow_at_requested_decimals": u64_overflow,
            "max_decimals_for_supply_u64": max_u64_decimals,
            "decimals_note": (
                f"Solana SPL/Token-2022 uses u64 raw supply (max {U64_MAX}). "
                f"{max_supply:,} tokens at {requested_decimals} decimals = 10^{len(str(max_supply * (10 ** requested_decimals))) - 1} > u64::MAX. "
                f"Unsigned tx built at {effective_decimals} decimals (max possible for {max_supply:,} supply is {max_u64_decimals} decimals)."
                if u64_overflow else "Fits within Solana u64 raw supply limit."
            ),
        },
        "accounts": {
            "payer_pubkey": payer_pubkey,
            "mint_pubkey_placeholder": mint_b58,
            "mint_pubkey_is_ephemeral_placeholder": mint_ephemeral,
            "recipient_ata": ata_b58,
            "mint_authority": payer_pubkey,
            "freeze_authority": None,
        },
        "fees_and_rent_live": {
            "mint_account_bytes": MINT_ACCOUNT_SIZE,
            "mint_rent_lamports": rent_mint,
            "ata_account_bytes": ATA_ACCOUNT_SIZE,
            "ata_rent_lamports": rent_ata,
            "base_tx_fee_lamports": base_fee_lamports,
            "total_min_lamports": total_min_lamports,
            "total_min_sol": round(total_min_lamports / 1e9, 9),
            "recommended_sol": round(recommended_lamports / 1e9, 9),
            "payer_balance_lamports": payer_bal_lamports,
            "payer_balance_sol": round(payer_bal_lamports / 1e9, 9),
            "payer_funded_enough": payer_bal_lamports >= total_min_lamports,
            "shortfall_lamports": max(0, total_min_lamports - payer_bal_lamports),
            "shortfall_sol": round(max(0, total_min_lamports - payer_bal_lamports) / 1e9, 9),
        },
        "blockhash": bh["blockhash"],
        "instruction_count": 4,
        "instructions": [
            "SystemProgram::CreateAccount (82 bytes mint)",
            f"{prog_label}::InitializeMint2 (decimals={effective_decimals}, mint_authority=payer, freeze_authority=None)",
            "AssociatedTokenProgram::CreateIdempotent (payer ATA)",
            f"{prog_label}::MintTo (amount={raw_supply} raw = {max_supply:,} {symbol})",
        ],
        "unsigned_tx_b64": base64.b64encode(unsigned_tx).decode("ascii"),
        "unsigned_tx_bytes": len(unsigned_tx),
    }
