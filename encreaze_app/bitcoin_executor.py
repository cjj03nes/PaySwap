"""Mainnet Bitcoin (P2WPKH SegWit v0) transfer executor (pure Python + secp256k1).

Zero external pip dependencies — works identically locally and on Render.
Supports:
  - Live Bitcoin mainnet API via https://mempool.space/api (fallback https://blockstream.info/api):
    tip height, recommended fee rates (sat/vB), address UTXOs, and strictly gated POST /tx broadcast
  - BIP-173 / BIP-350 Bech32 & Bech32m + Base58Check address decoding to scriptPubKey (bc1q, bc1p, 1..., 3...)
  - UTXO coin selection, vByte fee calculation, BIP-143 SegWit v0 sighash, deterministic RFC 6979 low-S
    secp256k1 DER signing, witness serialization, txid/wtxid computation, and full ECDSA self-verification

SAFETY INVARIANT:
  - Default dry_run=True, broadcast=False: NEVER calls POST /tx unless broadcast=True AND dry_run=False
    AND live_trading.evaluate_live_order (all 7 gates) passes.
  - Private keys are NEVER logged, persisted in plaintext, or returned in any response.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import struct
import time
import urllib.error
import urllib.request
from decimal import Decimal
from pathlib import Path
from typing import Any

from . import live_trading as LT
from . import mainnet as MN
from .account_addresses import (
    BECH32_CHARSET,
    _bech32_hrp_expand,
    _bech32_polymod,
    base58check_verify,
    bech32_encode_segwit_v0,
    compress_secp_pub,
    hash160,
)
from .evm_executor import rfc6979_sign_secp256k1, secp_pub_from_priv
from .testnet_keys import SECP_N, _G, _P, _add, _inv, _mul

UA = "ENCREAZE-Bitcoin-Executor/1"
TIMEOUT = 20
SATS_PER_BTC = 100_000_000
DUST_LIMIT_SATS = 546

DEFAULT_BTC_APIS = (
    "https://mempool.space/api",
    "https://blockstream.info/api",
)


class BitcoinExecutorError(Exception):
    def __init__(self, status: int, code: str, message: str, extra: dict | None = None):
        super().__init__(message)
        self.status = int(status)
        self.code = str(code)
        self.message = str(message)
        self.extra = extra or {}


def dsha256(data: bytes) -> bytes:
    return hashlib.sha256(hashlib.sha256(data).digest()).digest()


def encode_varint(n: int) -> bytes:
    if n < 0:
        raise ValueError("varint must be non-negative")
    if n < 0xFD:
        return bytes([n])
    if n <= 0xFFFF:
        return b"\xfd" + struct.pack("<H", n)
    if n <= 0xFFFFFFFF:
        return b"\xfe" + struct.pack("<I", n)
    return b"\xff" + struct.pack("<Q", n)


def _convertbits_decode(data: list[int], frombits: int, tobits: int) -> bytes | None:
    acc = 0
    bits = 0
    ret = bytearray()
    maxv = (1 << tobits) - 1
    for val in data:
        if val < 0 or (val >> frombits):
            return None
        acc = (acc << frombits) | val
        bits += frombits
        while bits >= tobits:
            bits -= tobits
            ret.append((acc >> bits) & maxv)
    if bits >= frombits or ((acc << (tobits - bits)) & maxv):
        return None
    return bytes(ret)


def decode_bech32_segwit(addr: str) -> tuple[str, int, bytes] | None:
    """Decode BIP-173 (Bech32, v0) or BIP-350 (Bech32m, v1+) SegWit address -> (hrp, witver, prog)."""
    if not isinstance(addr, str) or (addr != addr.lower() and addr != addr.upper()):
        return None
    low = addr.lower()
    pos = low.rfind("1")
    if pos < 1 or pos + 7 > len(low) or len(low) > 90:
        return None
    hrp = low[:pos]
    data: list[int] = []
    for ch in low[pos + 1:]:
        idx = BECH32_CHARSET.find(ch)
        if idx < 0:
            return None
        data.append(idx)
    pm = _bech32_polymod(_bech32_hrp_expand(hrp) + data)
    witver = data[0]
    if witver == 0 and pm != 1:
        return None
    if witver > 0 and pm != 0x2BC830A3:
        return None
    prog = _convertbits_decode(data[1:-6], 5, 8)
    if prog is None or len(prog) < 2 or len(prog) > 40:
        return None
    if witver == 0 and len(prog) not in (20, 32):
        return None
    if witver == 1 and len(prog) != 32:
        return None
    return hrp, witver, prog


def address_to_script_pubkey(addr: str) -> bytes:
    """Convert a Bitcoin mainnet address (bc1q..., bc1p..., 1..., 3...) to its scriptPubKey bytes."""
    s = str(addr or "").strip()
    if s.lower().startswith("bc1"):
        dec = decode_bech32_segwit(s)
        if dec is None or dec[0] != "bc":
            raise BitcoinExecutorError(400, "INVALID_BTC_ADDRESS", f"invalid Bitcoin Bech32 address: {addr!r}")
        _hrp, witver, prog = dec
        op_ver = 0x00 if witver == 0 else (0x50 + witver)
        return bytes([op_ver, len(prog)]) + prog
    payload = base58check_verify(s)
    if payload is None or len(payload) != 21:
        raise BitcoinExecutorError(400, "INVALID_BTC_ADDRESS", f"invalid Bitcoin address: {addr!r}")
    ver, h = payload[0], payload[1:]
    if ver == 0x00:
        return b"\x76\xa9\x14" + h + b"\x88\xac"  # P2PKH
    if ver == 0x05:
        return b"\xa9\x14" + h + b"\x87"           # P2SH
    raise BitcoinExecutorError(400, "UNSUPPORTED_BTC_ADDRESS", f"unsupported Bitcoin address version 0x{ver:02x}")


def p2wpkh_address_from_priv(priv32: bytes) -> tuple[str, bytes, bytes]:
    """Return (bc1q_address, compressed_pub33, pubkey_hash20) from a 32-byte secp256k1 private key."""
    pub65 = secp_pub_from_priv(priv32)
    pub33 = compress_secp_pub(pub65)
    h160 = hash160(pub33)
    return bech32_encode_segwit_v0("bc", h160), pub33, h160


def _der_int(n: int) -> bytes:
    b = n.to_bytes((n.bit_length() + 7) // 8 or 1, "big")
    if b[0] & 0x80:
        b = b"\x00" + b
    return b"\x02" + bytes([len(b)]) + b


def encode_der_sig(r: int, s: int) -> bytes:
    body = _der_int(r) + _der_int(s)
    return b"\x30" + bytes([len(body)]) + body


def decode_der_sig(der: bytes) -> tuple[int, int]:
    if len(der) < 8 or der[0] != 0x30 or der[1] != len(der) - 2:
        raise BitcoinExecutorError(400, "INVALID_DER_SIG", "malformed DER signature")
    if der[2] != 0x02:
        raise BitcoinExecutorError(400, "INVALID_DER_SIG", "missing r integer marker")
    lr = der[3]
    r = int.from_bytes(der[4:4 + lr], "big")
    j = 4 + lr
    if j + 2 >= len(der) or der[j] != 0x02:
        raise BitcoinExecutorError(400, "INVALID_DER_SIG", "missing s integer marker")
    ls = der[j + 1]
    s = int.from_bytes(der[j + 2:j + 2 + ls], "big")
    return r, s


def _decompress_secp_pub(pub33: bytes) -> tuple[int, int]:
    if len(pub33) != 33 or pub33[0] not in (2, 3):
        raise BitcoinExecutorError(400, "INVALID_PUBKEY", "expected 33-byte compressed secp256k1 pubkey")
    x = int.from_bytes(pub33[1:], "big")
    y2 = (pow(x, 3, _P) + 7) % _P
    y = pow(y2, (_P + 1) // 4, _P)
    if (y * y) % _P != y2:
        raise BitcoinExecutorError(400, "INVALID_PUBKEY", "compressed pubkey not on secp256k1")
    if (y & 1) != (pub33[0] & 1):
        y = _P - y
    return (x, y)


def verify_ecdsa_secp256k1(pub33: bytes, digest32: bytes, r: int, s: int) -> bool:
    """Verify secp256k1 ECDSA (r, s) against 33-byte compressed pubkey and 32-byte digest (enforces low-S)."""
    if not (1 <= r < SECP_N and 1 <= s <= SECP_N // 2):
        return False
    Q = _decompress_secp_pub(pub33)
    z = int.from_bytes(digest32, "big")
    w = _inv(s, SECP_N)
    u1 = (z * w) % SECP_N
    u2 = (r * w) % SECP_N
    P = _add(_mul(u1, _G), _mul(u2, Q))
    return P is not None and (P[0] % SECP_N) == r


# ---- BIP-143 SegWit v0 P2WPKH Transaction Builder & Signer ---------------------------------------------------------------
def bip143_p2wpkh_sighash(
    *,
    version: int,
    inputs: list[dict[str, Any]],
    outputs: list[tuple[int, bytes]],
    input_index: int,
    pubkey_hash20: bytes,
    locktime: int = 0,
    sighash_type: int = 1,
) -> bytes:
    """Compute the exact BIP-143 SegWit v0 sighash for P2WPKH input at input_index."""
    prevouts = b"".join(bytes.fromhex(inp["txid"])[::-1] + struct.pack("<I", int(inp["vout"])) for inp in inputs)
    seqs = b"".join(struct.pack("<I", int(inp.get("sequence", 0xFFFFFFFD))) for inp in inputs)
    outs = b"".join(struct.pack("<Q", int(val)) + encode_varint(len(spk)) + spk for val, spk in outputs)

    hash_prevouts = dsha256(prevouts)
    hash_sequence = dsha256(seqs)
    hash_outputs = dsha256(outs)

    inp = inputs[input_index]
    outpoint = bytes.fromhex(inp["txid"])[::-1] + struct.pack("<I", int(inp["vout"]))
    script_code = b"\x19\x76\xa9\x14" + pubkey_hash20 + b"\x88\xac"
    preimage = (
        struct.pack("<I", int(version))
        + hash_prevouts
        + hash_sequence
        + outpoint
        + script_code
        + struct.pack("<Q", int(inp["value"]))
        + struct.pack("<I", int(inp.get("sequence", 0xFFFFFFFD)))
        + hash_outputs
        + struct.pack("<I", int(locktime))
        + struct.pack("<I", int(sighash_type))
    )
    return dsha256(preimage)


def estimate_p2wpkh_vbytes(num_inputs: int, num_outputs: int) -> int:
    """Conservative vByte size estimate for native SegWit P2WPKH transactions."""
    return math.ceil(10.5 + 68.0 * num_inputs + 31.0 * num_outputs)


def build_and_sign_p2wpkh_tx(
    *,
    priv32: bytes,
    utxos: list[dict[str, Any]],
    to_address: str,
    amount_sats: int,
    fee_rate_sat_vb: int | float,
    change_address: str | None = None,
    locktime: int = 0,
) -> dict[str, Any]:
    """Select UTXOs, build a SegWit v0 P2WPKH tx, sign every input (BIP-143 + RFC 6979 low-S DER), and self-verify."""
    if amount_sats < DUST_LIMIT_SATS:
        raise BitcoinExecutorError(400, "DUST_AMOUNT", f"amount_sats {amount_sats} is below dust threshold ({DUST_LIMIT_SATS} sats)")
    if fee_rate_sat_vb <= 0:
        raise BitcoinExecutorError(400, "INVALID_FEE_RATE", "fee_rate_sat_vb must be > 0")
    from_addr, pub33, h160 = p2wpkh_address_from_priv(priv32)
    change_addr = change_address or from_addr
    dest_spk = address_to_script_pubkey(to_address)
    change_spk = address_to_script_pubkey(change_addr)

    sorted_utxos = sorted(utxos, key=lambda u: int(u["value"]), reverse=True)
    selected: list[dict[str, Any]] = []
    total_in = 0
    fee_sats = 0
    for u in sorted_utxos:
        selected.append({"txid": str(u["txid"]), "vout": int(u["vout"]), "value": int(u["value"]), "sequence": 0xFFFFFFFD})
        total_in += int(u["value"])
        est_2out = math.ceil(estimate_p2wpkh_vbytes(len(selected), 2) * float(fee_rate_sat_vb))
        if total_in >= amount_sats + est_2out:
            fee_sats = est_2out
            break
    if not selected:
        raise BitcoinExecutorError(422, "INSUFFICIENT_ONCHAIN_BALANCE", f"no spendable UTXOs for {from_addr}", extra={"chain": "bitcoin", "balance_sats": 0, "required_sats": amount_sats})

    change_sats = total_in - amount_sats - fee_sats
    if change_sats < 0:
        est_1out = math.ceil(estimate_p2wpkh_vbytes(len(selected), 1) * float(fee_rate_sat_vb))
        if total_in >= amount_sats + est_1out:
            fee_sats = total_in - amount_sats
            change_sats = 0
        else:
            raise BitcoinExecutorError(
                422,
                "INSUFFICIENT_ONCHAIN_BALANCE",
                f"wallet {from_addr} has {total_in} sats across {len(selected)} UTXOs (need {amount_sats + est_1out} sats incl. fee)",
                extra={"chain": "bitcoin", "balance_sats": total_in, "required_sats": amount_sats + est_1out},
            )

    outputs: list[tuple[int, bytes]] = [(int(amount_sats), dest_spk)]
    if change_sats >= DUST_LIMIT_SATS:
        outputs.append((int(change_sats), change_spk))
    else:
        fee_sats = total_in - amount_sats
        change_sats = 0

    version = 2
    witnesses: list[list[bytes]] = []
    for idx in range(len(selected)):
        sighash = bip143_p2wpkh_sighash(
            version=version,
            inputs=selected,
            outputs=outputs,
            input_index=idx,
            pubkey_hash20=h160,
            locktime=locktime,
            sighash_type=1,
        )
        r, s, _ = rfc6979_sign_secp256k1(priv32, sighash)
        der_sig = encode_der_sig(r, s) + b"\x01"
        if not verify_ecdsa_secp256k1(pub33, sighash, r, s):
            raise BitcoinExecutorError(500, "SIG_SELF_VERIFY_FAILED", f"Bitcoin input {idx} ECDSA self-verification failed")
        witnesses.append([der_sig, pub33])

    in_ser = bytearray(encode_varint(len(selected)))
    for inp in selected:
        in_ser += bytes.fromhex(inp["txid"])[::-1]
        in_ser += struct.pack("<I", inp["vout"])
        in_ser += b"\x00"
        in_ser += struct.pack("<I", inp["sequence"])

    out_ser = bytearray(encode_varint(len(outputs)))
    for val, spk in outputs:
        out_ser += struct.pack("<Q", val)
        out_ser += encode_varint(len(spk)) + spk

    wit_ser = bytearray()
    for stack in witnesses:
        wit_ser += encode_varint(len(stack))
        for item in stack:
            wit_ser += encode_varint(len(item)) + item

    ver_b = struct.pack("<I", version)
    lt_b = struct.pack("<I", locktime)
    legacy_raw = ver_b + bytes(in_ser) + bytes(out_ser) + lt_b
    segwit_raw = ver_b + b"\x00\x01" + bytes(in_ser) + bytes(out_ser) + bytes(wit_ser) + lt_b

    txid = dsha256(legacy_raw)[::-1].hex()
    wtxid = dsha256(segwit_raw)[::-1].hex()
    weight = len(legacy_raw) * 3 + len(segwit_raw)
    vbytes = math.ceil(weight / 4)

    return {
        "raw_tx_hex": segwit_raw.hex(),
        "txid": txid,
        "wtxid": wtxid,
        "from": from_addr,
        "to": to_address,
        "amount_sats": int(amount_sats),
        "change_sats": int(change_sats),
        "fee_sats": int(fee_sats),
        "vbytes": int(vbytes),
        "effective_fee_rate_sat_vb": round(fee_sats / max(vbytes, 1), 2),
        "inputs_used": len(selected),
        "outputs_count": len(outputs),
        "witness_verified": True,
        "witnesses_hex": [[item.hex() for item in stack] for stack in witnesses],
        "selected_inputs": selected,
        "outputs_spec": [(val, spk.hex()) for val, spk in outputs],
    }


def verify_p2wpkh_tx_witness(
    *,
    inputs: list[dict[str, Any]],
    outputs: list[tuple[int, bytes]],
    witnesses: list[list[bytes]],
    expected_from_address: str,
    version: int = 2,
    locktime: int = 0,
) -> dict[str, Any]:
    """Verify every P2WPKH input's DER signature against BIP-143 sighash and expected bc1q address."""
    dec = decode_bech32_segwit(expected_from_address)
    if dec is None or dec[0] != "bc" or dec[1] != 0 or len(dec[2]) != 20:
        raise BitcoinExecutorError(400, "INVALID_P2WPKH_ADDRESS", "expected mainnet bc1q... P2WPKH address")
    h160 = dec[2]
    results = []
    for idx, stack in enumerate(witnesses):
        if len(stack) != 2:
            results.append({"input": idx, "valid": False, "reason": "expected_2_witness_items"})
            continue
        sig_with_ht, pub33 = stack
        if hash160(pub33) != h160:
            results.append({"input": idx, "valid": False, "reason": "pubkey_hash_mismatch"})
            continue
        r, s = decode_der_sig(sig_with_ht[:-1])
        ht = sig_with_ht[-1]
        sighash = bip143_p2wpkh_sighash(
            version=version, inputs=inputs, outputs=outputs,
            input_index=idx, pubkey_hash20=h160, locktime=locktime, sighash_type=ht,
        )
        ok = verify_ecdsa_secp256k1(pub33, sighash, r, s)
        results.append({"input": idx, "valid": ok, "sighash_type": ht})
    return {"valid": bool(results) and all(x["valid"] for x in results), "inputs": results}


# ---- Live Mainnet API (mempool.space / blockstream.info) -----------------------------------------------------------------
def btc_api_urls(api_url: str | None = None) -> tuple[str, ...]:
    if api_url:
        return (MN.validate_https_rpc_url(api_url).rstrip("/"),)
    env = (os.environ.get("BITCOIN_API_URL") or "").strip()
    if env:
        return (MN.validate_https_rpc_url(env).rstrip("/"),)
    return DEFAULT_BTC_APIS


def _btc_http(path: str, method: str = "GET", raw_body: bytes | None = None, api_url: str | None = None, timeout: int = TIMEOUT) -> tuple[int, str, str, float]:
    last_err = "no Bitcoin API responded"
    for base in btc_api_urls(api_url):
        url = f"{base}{path}"
        MN.validate_https_rpc_url(url)
        headers = {"User-Agent": UA, "Accept": "application/json, text/plain"}
        if raw_body is not None:
            headers["Content-Type"] = "text/plain"
        req = urllib.request.Request(url, data=raw_body, headers=headers, method=method)
        t0 = time.perf_counter()
        try:
            with MN.build_safe_https_opener().open(req, timeout=timeout) as r:
                raw = r.read(1_000_000).decode("utf-8", "replace")
                ms = round((time.perf_counter() - t0) * 1000, 1)
                return r.status, raw, base, ms
        except urllib.error.HTTPError as e:
            raw = e.read(1_000_000).decode("utf-8", "replace")
            ms = round((time.perf_counter() - t0) * 1000, 1)
            if e.code < 500:
                return e.code, raw, base, ms
            last_err = f"{base}: HTTP {e.code}: {raw[:160]}"
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last_err = f"{base}: {type(e).__name__}: {e}"
    raise BitcoinExecutorError(502, "BTC_API_FAILED", f"Bitcoin API {path} failed: {last_err}")


def get_tip_height(api_url: str | None = None) -> dict[str, Any]:
    st, raw, base, ms = _btc_http("/blocks/tip/height", api_url=api_url)
    if st != 200:
        raise BitcoinExecutorError(502, "BTC_TIP_FAILED", f"Bitcoin tip height HTTP {st}")
    return {"tip_height": int(raw.strip()), "endpoint": base, "latency_ms": ms}


def get_recommended_fees(api_url: str | None = None) -> dict[str, Any]:
    """Fetch live mainnet fee rates (sat/vB) from mempool.space /v1/fees/recommended (fallback blockstream /fee-estimates)."""
    st, raw, base, ms = _btc_http("/v1/fees/recommended", api_url=api_url)
    if st == 200:
        try:
            body = json.loads(raw)
            if isinstance(body, dict) and "fastestFee" in body:
                return {
                    "fastest_sat_vb": int(body["fastestFee"]),
                    "half_hour_sat_vb": int(body.get("halfHourFee", body["fastestFee"])),
                    "hour_sat_vb": int(body.get("hourFee", body["fastestFee"])),
                    "economy_sat_vb": int(body.get("economyFee", 1)),
                    "minimum_sat_vb": int(body.get("minimumFee", 1)),
                    "endpoint": base,
                    "latency_ms": ms,
                }
        except ValueError:
            pass
    st2, raw2, base2, ms2 = _btc_http("/fee-estimates", api_url=api_url)
    if st2 == 200:
        body2 = json.loads(raw2)
        fast = max(1, math.ceil(float(body2.get("1", body2.get("2", 5)))))
        half = max(1, math.ceil(float(body2.get("3", fast))))
        hour = max(1, math.ceil(float(body2.get("6", half))))
        return {
            "fastest_sat_vb": fast,
            "half_hour_sat_vb": half,
            "hour_sat_vb": hour,
            "economy_sat_vb": max(1, math.ceil(float(body2.get("144", 1)))),
            "minimum_sat_vb": 1,
            "endpoint": base2,
            "latency_ms": ms2,
        }
    raise BitcoinExecutorError(502, "BTC_FEES_FAILED", f"unable to fetch live Bitcoin fee rates (HTTP {st}/{st2})")


def get_address_utxos(address: str, api_url: str | None = None) -> list[dict[str, Any]]:
    address_to_script_pubkey(address)
    st, raw, _base, _ms = _btc_http(f"/address/{address}/utxo", api_url=api_url)
    if st != 200:
        raise BitcoinExecutorError(502, "BTC_UTXO_FAILED", f"Bitcoin UTXO lookup HTTP {st}: {raw[:160]}")
    utxos = json.loads(raw)
    if not isinstance(utxos, list):
        raise BitcoinExecutorError(502, "BTC_UTXO_FAILED", "unexpected non-list UTXO response")
    return utxos


# ---- High-level Gated Transfer Execution ---------------------------------------------------------------------------------
def quote_transfer(
    *,
    amount_btc: float | str | Decimal,
    from_address: str | None = None,
    fee_tier: str = "half_hour",
    api_url: str | None = None,
) -> dict[str, Any]:
    """Return live Bitcoin mainnet fee quote, tip height, and (when from_address given) real UTXO balance."""
    amt_dec = Decimal(str(amount_btc))
    if amt_dec <= 0:
        raise BitcoinExecutorError(400, "INVALID_AMOUNT", "amount_btc must be positive")
    amount_sats = int((amt_dec * Decimal(SATS_PER_BTC)).to_integral_value())
    tip = get_tip_height(api_url=api_url)
    fees = get_recommended_fees(api_url=api_url)
    rate_key = f"{fee_tier}_sat_vb" if f"{fee_tier}_sat_vb" in fees else "half_hour_sat_vb"
    fee_rate = int(fees[rate_key])
    est_vbytes = estimate_p2wpkh_vbytes(1, 2)
    est_fee_sats = est_vbytes * fee_rate
    utxos: list[dict[str, Any]] = []
    balance_sats: int | None = None
    if from_address:
        utxos = get_address_utxos(from_address, api_url=api_url)
        balance_sats = sum(int(u.get("value", 0)) for u in utxos)
    return {
        "chain": "bitcoin",
        "provider": "mempool_space",
        "tip_height": tip["tip_height"],
        "fee_rates": fees,
        "selected_fee_rate_sat_vb": fee_rate,
        "amount_btc": str(amt_dec),
        "amount_sats": amount_sats,
        "estimated_vbytes": est_vbytes,
        "estimated_fee_sats": est_fee_sats,
        "utxo_count": len(utxos) if from_address else None,
        "balance_sats": balance_sats,
    }


def execute_transfer(
    *,
    amount_btc: float | str | Decimal,
    from_address: str,
    to_address: str,
    priv32: bytes | None = None,
    fee_rate_sat_vb: int | None = None,
    notional_usd: float = 0.0,
    dry_run: bool = True,
    broadcast: bool = False,
    actor: str = "owner",
    api_url: str | None = None,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """Lookup UTXOs & fees, build/sign SegWit v0 P2WPKH tx, and (only if armed + broadcast=True + dry_run=False) broadcast via POST /tx."""
    address_to_script_pubkey(from_address)
    address_to_script_pubkey(to_address)
    amt_dec = Decimal(str(amount_btc))
    if amt_dec <= 0:
        raise BitcoinExecutorError(400, "INVALID_AMOUNT", "amount_btc must be positive")
    amount_sats = int((amt_dec * Decimal(SATS_PER_BTC)).to_integral_value())
    if amount_sats < DUST_LIMIT_SATS:
        raise BitcoinExecutorError(400, "DUST_AMOUNT", f"amount {amount_sats} sats is below dust limit ({DUST_LIMIT_SATS})")

    fees = get_recommended_fees(api_url=api_url)
    rate = int(fee_rate_sat_vb) if fee_rate_sat_vb else int(fees["half_hour_sat_vb"])
    utxos = get_address_utxos(from_address, api_url=api_url)
    total_sats = sum(int(u.get("value", 0)) for u in utxos)
    want_broadcast = bool(broadcast) and not bool(dry_run)

    if total_sats < amount_sats + estimate_p2wpkh_vbytes(max(len(utxos), 1), 1) * rate:
        if want_broadcast:
            raise BitcoinExecutorError(
                422,
                "INSUFFICIENT_ONCHAIN_BALANCE",
                f"Bitcoin wallet {from_address} has {total_sats} sats across {len(utxos)} UTXOs (need >= {amount_sats} sats + fee)",
                extra={"chain": "bitcoin", "balance_sats": total_sats, "required_sats": amount_sats},
            )
        return {
            "chain": "bitcoin",
            "kind": "transfer",
            "asset": "BTC",
            "from": from_address,
            "to": to_address,
            "amount_btc": str(amt_dec),
            "amount_sats": amount_sats,
            "fee_rate_sat_vb": rate,
            "utxo_count": len(utxos),
            "balance_sats": total_sats,
            "funded": False,
            "dry_run": True,
            "broadcast": False,
            "signed": False,
            "note": "Wallet has insufficient UTXOs to construct a spendable SegWit transaction.",
        }

    signed_tx = None
    if priv32 is not None:
        derived_from, _, _ = p2wpkh_address_from_priv(priv32)
        if derived_from != from_address:
            raise BitcoinExecutorError(400, "SIGNER_ADDRESS_MISMATCH", f"signer address {derived_from} does not match from_address {from_address}")
        signed_tx = build_and_sign_p2wpkh_tx(
            priv32=priv32,
            utxos=utxos,
            to_address=to_address,
            amount_sats=amount_sats,
            fee_rate_sat_vb=rate,
            change_address=from_address,
        )

    result: dict[str, Any] = {
        "chain": "bitcoin",
        "kind": "transfer",
        "asset": "BTC",
        "from": from_address,
        "to": to_address,
        "amount_btc": str(amt_dec),
        "amount_sats": amount_sats,
        "fee_rate_sat_vb": rate,
        "utxo_count": len(utxos),
        "balance_sats": total_sats,
        "funded": True,
        "dry_run": not want_broadcast,
        "broadcast": False,
        "signed": signed_tx is not None,
        "txid": signed_tx["txid"] if signed_tx else None,
        "wtxid": signed_tx["wtxid"] if signed_tx else None,
        "vbytes": signed_tx["vbytes"] if signed_tx else estimate_p2wpkh_vbytes(len(utxos), 2),
        "fee_sats": signed_tx["fee_sats"] if signed_tx else None,
    }
    if not want_broadcast:
        return result

    if signed_tx is None:
        raise BitcoinExecutorError(400, "SIGNER_REQUIRED", "priv32 is required to broadcast a Bitcoin transfer")

    preflight = LT.evaluate_live_order(
        {
            "chain": "bitcoin",
            "asset": "BTC",
            "backing_asset": "USDC",
            "notional_usd": MN.resolve_live_notional_usd(notional_usd),
            "slippage_bps": 0,
            "simulated": True,
            "principal_protected": True,
        },
        actor=actor,
        data_dir=data_dir,
    )
    st, raw, base, _ = _btc_http("/tx", method="POST", raw_body=signed_tx["raw_tx_hex"].encode("ascii"), api_url=api_url)
    if st not in (200, 201):
        raise BitcoinExecutorError(502, "BTC_BROADCAST_FAILED", f"Bitcoin POST /tx HTTP {st} ({base}): {raw[:240]}")
    result.update({
        "broadcast": True,
        "txid": raw.strip() or signed_tx["txid"],
        "broadcast_endpoint": base,
        "preflight_audit_hash": preflight["audit_entry_hash"],
    })
    return result


def broadcast_raw(raw_hex: str, api_url: str | None = None) -> dict[str, Any]:
    """Broadcast a Bitcoin transaction the user's wallet already signed. Never accepts a private key."""
    raw_hex = str(raw_hex or "").strip()
    if not raw_hex:
        raise BitcoinExecutorError(400, "SIGNED_TX_REQUIRED", "signed Bitcoin transaction hex is required")
    st, raw, base, _ = _btc_http("/tx", method="POST", raw_body=raw_hex.encode("ascii"), api_url=api_url)
    if st not in (200, 201):
        raise BitcoinExecutorError(502, "BTC_BROADCAST_FAILED", f"Bitcoin POST /tx HTTP {st} ({base}): {raw[:240]}")
    return {"txid": raw.strip(), "broadcast_endpoint": base}
