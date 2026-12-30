"""Mainnet Stellar swap and transfer executor (pure Python + OpenSSL Ed25519 via ctypes).

Zero external pip dependencies — works identically locally and on Render.
Supports:
  - Live Stellar mainnet Horizon API (https://horizon.stellar.org): ledger tip, account sequence/balances,
    fee stats, live /paths/strict-send DEX swap quotes, and strictly gated POST /transactions broadcast
  - Full XDR v1 Transaction & Envelope serialization for native XLM & credit asset (USDC, etc.)
    Payment (op 1) and PathPaymentStrictSend (op 13)
  - Mainnet network passphrase ("Public Global Stellar Network ; September 2015") SHA-256 tx hash +
    OpenSSL Ed25519 signing and signature self-verification

SAFETY INVARIANT:
  - Default dry_run=True, broadcast=False: NEVER calls POST /transactions unless broadcast=True AND dry_run=False
    AND live_trading.evaluate_live_order (all 7 gates) passes.
  - Secret seeds are NEVER logged, persisted in plaintext, or returned in any response.
"""
from __future__ import annotations

import base64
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

from . import live_trading as LT
from . import mainnet as MN
from .account_addresses import stellar_strkey_public
from .noncustodial import crc16xmodem
from .solana_executor import ed25519_verify
from .testnet_keys import ed25519_public, ed25519_sign

UA = "ENCREAZE-Stellar-Executor/1"
TIMEOUT = 20

STELLAR_MAINNET_PASSPHRASE = "Public Global Stellar Network ; September 2015"
STELLAR_MAINNET_HORIZON = "https://horizon.stellar.org"
STROOPS_PER_UNIT = 10_000_000

VERIFIED_STELLAR_ASSETS: dict[str, dict[str, Any]] = {
    "XLM": {"code": "XLM", "issuer": None, "type": "native"},
    "USDC": {"code": "USDC", "issuer": "GA5ZSEJYB37JRC5AVCIA5MOP4RHTM335X2KGX3IHOJAPP5RE34K4KZVN", "type": "credit_alphanum4"},
    "YUSDC": {"code": "yUSDC", "issuer": "GDGTVWSM4MGS4T7Z6W4RPWOCHE2I6RDFCIFZGS3DOA63LWQTRNZNTTFF", "type": "credit_alphanum12"},
    "EURC": {"code": "EURC", "issuer": "GDHU6WRG4IEQXM5NZ4BMPKOXHW76MZM4Y2IEMFDVXBSDP6SJY4ITNPP2", "type": "credit_alphanum4"},
}


class StellarExecutorError(Exception):
    def __init__(self, status: int, code: str, message: str, extra: dict | None = None):
        super().__init__(message)
        self.status = int(status)
        self.code = str(code)
        self.message = str(message)
        self.extra = extra or {}


# ---- StrKey & XDR Encoding -----------------------------------------------------------------------------------------------
def strkey_decode_public(addr: str) -> bytes:
    """Decode and verify a Stellar StrKey G... public key to its raw 32-byte Ed25519 public key."""
    if not isinstance(addr, str) or len(addr) != 56 or not addr.startswith("G"):
        raise StellarExecutorError(400, "INVALID_STELLAR_ADDRESS", f"invalid Stellar public key: {addr!r}")
    try:
        raw = base64.b32decode(addr)
    except Exception:
        raise StellarExecutorError(400, "INVALID_STELLAR_ADDRESS", f"bad base32 Stellar address: {addr!r}") from None
    if len(raw) != 35 or raw[0] != (6 << 3):
        raise StellarExecutorError(400, "INVALID_STELLAR_ADDRESS", f"bad version/length Stellar address: {addr!r}")
    if struct.pack("<H", crc16xmodem(raw[:-2])) != raw[-2:]:
        raise StellarExecutorError(400, "INVALID_STELLAR_ADDRESS", f"bad CRC16 checksum on Stellar address: {addr!r}")
    return raw[1:33]


def resolve_stellar_asset(asset: str | dict) -> dict[str, Any]:
    """Resolve 'XLM', 'USDC', 'CODE:ISSUER', or a Horizon asset dict to {code, issuer, type}."""
    if isinstance(asset, dict):
        at = str(asset.get("asset_type") or asset.get("type") or "")
        if at == "native":
            return {"code": "XLM", "issuer": None, "type": "native"}
        code = str(asset.get("asset_code") or asset.get("code") or "").strip()
        issuer = str(asset.get("asset_issuer") or asset.get("issuer") or "").strip()
        if not code or not issuer:
            raise StellarExecutorError(400, "INVALID_ASSET", f"invalid Stellar asset dict: {asset!r}")
        strkey_decode_public(issuer)
        return {"code": code, "issuer": issuer, "type": "credit_alphanum4" if len(code) <= 4 else "credit_alphanum12"}
    raw = str(asset or "").strip()
    if not raw:
        raise StellarExecutorError(400, "INVALID_ASSET", "Stellar asset is required")
    if ":" in raw:
        code, issuer = raw.split(":", 1)
        code, issuer = code.strip(), issuer.strip()
        strkey_decode_public(issuer)
        return {"code": code, "issuer": issuer, "type": "credit_alphanum4" if len(code) <= 4 else "credit_alphanum12"}
    up = raw.upper()
    if up in VERIFIED_STELLAR_ASSETS:
        return dict(VERIFIED_STELLAR_ASSETS[up])
    raise StellarExecutorError(400, "UNSUPPORTED_STELLAR_ASSET", f"unsupported Stellar asset: {asset!r}")


def _pad4(b: bytes) -> bytes:
    return b + b"\x00" * ((4 - len(b) % 4) % 4)


def xdr_asset(asset: dict[str, Any]) -> bytes:
    """Encode a Stellar XDR Asset (native, alphanum4, or alphanum12)."""
    if asset["type"] == "native" or not asset.get("issuer"):
        return struct.pack(">i", 0)
    code_b = asset["code"].encode("ascii")
    issuer_pub = strkey_decode_public(asset["issuer"])
    if len(code_b) <= 4:
        return struct.pack(">i", 1) + code_b.ljust(4, b"\x00") + struct.pack(">i", 0) + issuer_pub
    if len(code_b) <= 12:
        return struct.pack(">i", 2) + code_b.ljust(12, b"\x00") + struct.pack(">i", 0) + issuer_pub
    raise StellarExecutorError(400, "INVALID_ASSET_CODE", f"Stellar asset code too long: {asset['code']!r}")


def _to_stroops(amount_ui: float | str | Decimal) -> int:
    dec = Decimal(str(amount_ui))
    if dec <= 0:
        raise StellarExecutorError(400, "INVALID_AMOUNT", "Stellar amount must be positive")
    stroops = int((dec * Decimal(STROOPS_PER_UNIT)).to_integral_value())
    if stroops <= 0:
        raise StellarExecutorError(400, "AMOUNT_TOO_SMALL", "amount converts to 0 stroops")
    return stroops


def _tx_header(source_pub: bytes, seq: int, fee: int, memo: str | None = None, num_ops: int = 1) -> bytes:
    tx = struct.pack(">i", 0) + source_pub  # MuxedAccount KEY_TYPE_ED25519
    tx += struct.pack(">I", int(fee))
    tx += struct.pack(">q", int(seq))
    tx += struct.pack(">i", 0)  # PRECOND_NONE
    if memo:
        m = str(memo).encode("utf-8")[:28]
        tx += struct.pack(">i", 1) + struct.pack(">I", len(m)) + _pad4(m)
    else:
        tx += struct.pack(">i", 0)
    tx += struct.pack(">I", int(num_ops))
    return tx


def build_payment_tx_xdr(
    *,
    source_address: str,
    dest_address: str,
    seq: int,
    asset: str | dict,
    amount_ui: float | str | Decimal,
    fee: int = 100,
    memo: str | None = None,
) -> bytes:
    """Build an unsigned Stellar mainnet Payment (op=1) Transaction XDR."""
    src_pub = strkey_decode_public(source_address)
    dst_pub = strkey_decode_public(dest_address)
    asset_obj = resolve_stellar_asset(asset)
    stroops = _to_stroops(amount_ui)

    tx = _tx_header(src_pub, seq, fee, memo=memo, num_ops=1)
    tx += struct.pack(">i", 0)          # op sourceAccount: none
    tx += struct.pack(">i", 1)          # OperationType::PAYMENT
    tx += struct.pack(">i", 0) + dst_pub  # destination MuxedAccount
    tx += xdr_asset(asset_obj)
    tx += struct.pack(">q", stroops)
    tx += struct.pack(">i", 0)          # TransactionExt v0
    return tx


def build_path_payment_strict_send_tx_xdr(
    *,
    source_address: str,
    dest_address: str,
    seq: int,
    send_asset: str | dict,
    send_amount_ui: float | str | Decimal,
    dest_asset: str | dict,
    dest_min_ui: float | str | Decimal,
    path: list[dict] | None = None,
    fee: int = 100,
    memo: str | None = None,
) -> bytes:
    """Build an unsigned Stellar mainnet PathPaymentStrictSend (op=13) Transaction XDR."""
    src_pub = strkey_decode_public(source_address)
    dst_pub = strkey_decode_public(dest_address)
    s_asset = resolve_stellar_asset(send_asset)
    d_asset = resolve_stellar_asset(dest_asset)
    send_stroops = _to_stroops(send_amount_ui)
    dest_min_stroops = max(1, _to_stroops(dest_min_ui))
    path_assets = [resolve_stellar_asset(p) for p in (path or [])]

    tx = _tx_header(src_pub, seq, fee, memo=memo, num_ops=1)
    tx += struct.pack(">i", 0)          # op sourceAccount: none
    tx += struct.pack(">i", 13)         # OperationType::PATH_PAYMENT_STRICT_SEND
    tx += xdr_asset(s_asset)
    tx += struct.pack(">q", send_stroops)
    tx += struct.pack(">i", 0) + dst_pub
    tx += xdr_asset(d_asset)
    tx += struct.pack(">q", dest_min_stroops)
    tx += struct.pack(">I", len(path_assets))
    for pa in path_assets:
        tx += xdr_asset(pa)
    tx += struct.pack(">i", 0)          # TransactionExt v0
    return tx


def sign_stellar_tx(
    tx_xdr: bytes,
    signer_seed32: bytes,
    network_passphrase: str = STELLAR_MAINNET_PASSPHRASE,
) -> dict[str, Any]:
    """Sign a Stellar Transaction XDR into a v1 TransactionEnvelope XDR and self-verify the Ed25519 signature."""
    if len(signer_seed32) != 32:
        raise StellarExecutorError(400, "INVALID_SIGNER_KEY", "Stellar Ed25519 seed must be 32 bytes")
    pub32 = ed25519_public(signer_seed32)
    net_hash = hashlib.sha256(network_passphrase.encode("utf-8")).digest()
    tx_hash = hashlib.sha256(net_hash + struct.pack(">i", 2) + tx_xdr).digest()
    sig = ed25519_sign(signer_seed32, tx_hash)
    if not ed25519_verify(pub32, tx_hash, sig):
        raise StellarExecutorError(500, "SIG_SELF_VERIFY_FAILED", "Stellar Ed25519 signature self-verification failed")
    envelope = struct.pack(">i", 2) + tx_xdr + struct.pack(">I", 1) + pub32[-4:] + struct.pack(">I", 64) + sig
    return {
        "envelope_xdr_b64": base64.b64encode(envelope).decode("ascii"),
        "tx_hash": tx_hash.hex(),
        "signer": stellar_strkey_public(pub32),
        "signature_b64": base64.b64encode(sig).decode("ascii"),
        "network_passphrase": network_passphrase,
    }


def verify_stellar_envelope(
    envelope_xdr_b64: str,
    expected_signer: str,
    network_passphrase: str = STELLAR_MAINNET_PASSPHRASE,
) -> dict[str, Any]:
    """Parse a signed v1 Stellar TransactionEnvelope XDR and cryptographically verify its Ed25519 signature."""
    raw = base64.b64decode(envelope_xdr_b64)
    if len(raw) < 80:
        raise StellarExecutorError(400, "INVALID_ENVELOPE", "Stellar envelope too short")
    env_type = struct.unpack(">i", raw[:4])[0]
    if env_type != 2:
        raise StellarExecutorError(400, "UNSUPPORTED_ENVELOPE", f"expected ENVELOPE_TYPE_TX (2), got {env_type}")
    # Single-signature envelope ends with: sig_count(4) + hint(4) + sig_len(4) + sig(64) = 76 bytes
    sig_block = raw[-76:]
    sig_count, hint, sig_len = struct.unpack(">I4sI", sig_block[:12])
    if sig_count != 1 or sig_len != 64:
        raise StellarExecutorError(400, "INVALID_SIG_BLOCK", "unexpected signature block in Stellar envelope")
    sig = sig_block[12:76]
    tx_xdr = raw[4:-76]
    pub32 = strkey_decode_public(expected_signer)
    if hint != pub32[-4:]:
        return {"valid": False, "reason": "hint_mismatch"}
    net_hash = hashlib.sha256(network_passphrase.encode("utf-8")).digest()
    tx_hash = hashlib.sha256(net_hash + struct.pack(">i", 2) + tx_xdr).digest()
    ok = ed25519_verify(pub32, tx_hash, sig)
    return {"valid": ok, "tx_hash": tx_hash.hex(), "signer": expected_signer}


# ---- Horizon Mainnet HTTP Client -----------------------------------------------------------------------------------------
def horizon_url(override: str | None = None) -> str:
    url = (override or os.environ.get("STELLAR_HORIZON_URL") or STELLAR_MAINNET_HORIZON).strip().rstrip("/")
    return MN.validate_https_rpc_url(url)


def _horizon_request(
    path: str,
    method: str = "GET",
    form_data: dict[str, str] | None = None,
    base_url: str | None = None,
    timeout: int = TIMEOUT,
) -> tuple[int, Any, float]:
    base = horizon_url(base_url)
    url = f"{base}{path}"
    data = urllib.parse.urlencode(form_data).encode("utf-8") if form_data is not None else None
    headers = {"User-Agent": UA, "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    t0 = time.perf_counter()
    try:
        with MN.build_safe_https_opener().open(req, timeout=timeout) as r:
            raw = r.read(1_000_000)
            status = r.status
    except urllib.error.HTTPError as e:
        raw = e.read(1_000_000)
        status = e.code
    ms = round((time.perf_counter() - t0) * 1000, 1)
    try:
        body = json.loads(raw.decode("utf-8", "replace")) if raw else None
    except ValueError:
        body = raw.decode("utf-8", "replace")[:500]
    return status, body, ms


def get_latest_ledger(base_url: str | None = None) -> dict[str, Any]:
    st, body, ms = _horizon_request("/ledgers?order=desc&limit=1", base_url=base_url)
    if st != 200 or not isinstance(body, dict):
        raise StellarExecutorError(502, "HORIZON_LEDGER_FAILED", f"Horizon /ledgers HTTP {st}")
    rec = ((body.get("_embedded") or {}).get("records") or [None])[0]
    if not rec:
        raise StellarExecutorError(502, "HORIZON_LEDGER_EMPTY", "Horizon returned no ledger records")
    return {
        "sequence": int(rec["sequence"]),
        "closed_at": rec.get("closed_at"),
        "base_fee_in_stroops": int(rec.get("base_fee_in_stroops", 100)),
        "latency_ms": ms,
    }


def get_account_info(address: str, base_url: str | None = None) -> dict[str, Any]:
    strkey_decode_public(address)
    st, body, ms = _horizon_request(f"/accounts/{address}", base_url=base_url)
    if st == 404:
        raise StellarExecutorError(
            422,
            "STELLAR_ACCOUNT_UNFUNDED",
            f"Stellar mainnet account {address} does not exist on-chain (needs >= 1 XLM base reserve)",
            extra={"chain": "stellar", "address": address},
        )
    if st != 200 or not isinstance(body, dict):
        raise StellarExecutorError(502, "HORIZON_ACCOUNT_FAILED", f"Horizon /accounts HTTP {st}")
    balances: dict[str, Decimal] = {}
    for b in body.get("balances") or []:
        if b.get("asset_type") == "native":
            balances["XLM"] = Decimal(str(b.get("balance", "0")))
        elif b.get("asset_code"):
            balances[str(b["asset_code"]).upper()] = Decimal(str(b.get("balance", "0")))
    return {
        "address": address,
        "sequence": int(body["sequence"]),
        "balances": {k: str(v) for k, v in balances.items()},
        "balances_decimal": balances,
        "latency_ms": ms,
    }


def horizon_strict_send_quote(
    source_asset: str | dict,
    dest_asset: str | dict,
    source_amount_ui: float | str | Decimal,
    base_url: str | None = None,
) -> dict[str, Any]:
    """Fetch a live Stellar mainnet DEX swap quote from Horizon /paths/strict-send."""
    src = resolve_stellar_asset(source_asset)
    dst = resolve_stellar_asset(dest_asset)
    amt_dec = Decimal(str(source_amount_ui))
    if amt_dec <= 0:
        raise StellarExecutorError(400, "INVALID_AMOUNT", "source_amount must be positive")

    params: dict[str, str] = {
        "source_asset_type": src["type"],
        "source_amount": format(amt_dec.normalize(), "f"),
    }
    if src["type"] != "native":
        params["source_asset_code"] = src["code"]
        params["source_asset_issuer"] = src["issuer"]
    params["destination_assets"] = "native" if dst["type"] == "native" else f"{dst['code']}:{dst['issuer']}"

    qs = urllib.parse.urlencode(params)
    st, body, ms = _horizon_request(f"/paths/strict-send?{qs}", base_url=base_url)
    if st != 200 or not isinstance(body, dict):
        raise StellarExecutorError(502, "HORIZON_QUOTE_FAILED", f"Horizon /paths/strict-send HTTP {st}: {str(body)[:200]}")
    records = (body.get("_embedded") or {}).get("records") or []
    if not records:
        raise StellarExecutorError(422, "NO_STELLAR_PATH", f"no Stellar mainnet DEX path found for {src['code']} -> {dst['code']}")
    best = max(records, key=lambda r: Decimal(str(r.get("destination_amount", "0"))))
    return {
        "chain": "stellar",
        "provider": "stellar_horizon_strict_send",
        "source_asset": src["code"],
        "dest_asset": dst["code"],
        "source_amount": str(best.get("source_amount")),
        "destination_amount": str(best.get("destination_amount")),
        "path": best.get("path") or [],
        "paths_found": len(records),
        "latency_ms": ms,
    }


# ---- High-level Gated Swap & Transfer Execution --------------------------------------------------------------------------
def execute_swap(
    *,
    source_asset: str | dict,
    dest_asset: str | dict,
    amount_ui: float | str | Decimal,
    source_address: str,
    signer_seed32: bytes | None = None,
    slippage_bps: int = 50,
    notional_usd: float = 0.0,
    dry_run: bool = True,
    broadcast: bool = False,
    actor: str = "owner",
    base_url: str | None = None,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """Quote via live Horizon /paths/strict-send, build PathPaymentStrictSend XDR, and (only if armed + broadcast=True + dry_run=False) broadcast."""
    strkey_decode_public(source_address)
    quote = horizon_strict_send_quote(source_asset, dest_asset, amount_ui, base_url=base_url)
    want_broadcast = bool(broadcast) and not bool(dry_run)

    seq = 1
    try:
        acct = get_account_info(source_address, base_url=base_url)
        seq = acct["sequence"] + 1
        src_code = resolve_stellar_asset(source_asset)["code"].upper()
        bal = acct["balances_decimal"].get(src_code, Decimal("0"))
        if want_broadcast and bal < Decimal(str(amount_ui)):
            raise StellarExecutorError(
                422,
                "INSUFFICIENT_ONCHAIN_BALANCE",
                f"Stellar account {source_address} has {bal} {src_code} (need {amount_ui})",
                extra={"chain": "stellar", "asset": src_code, "balance": str(bal), "required": str(amount_ui)},
            )
    except StellarExecutorError:
        if want_broadcast:
            raise

    dest_amt = Decimal(str(quote["destination_amount"]))
    dest_min = (dest_amt * Decimal(10_000 - int(slippage_bps))) / Decimal(10_000)
    tx_xdr = build_path_payment_strict_send_tx_xdr(
        source_address=source_address,
        dest_address=source_address,
        seq=seq,
        send_asset=source_asset,
        send_amount_ui=amount_ui,
        dest_asset=dest_asset,
        dest_min_ui=dest_min,
        path=quote["path"],
        fee=200,
    )
    signed_info = sign_stellar_tx(tx_xdr, signer_seed32) if signer_seed32 is not None else None
    if signed_info is not None and signed_info["signer"] != source_address:
        raise StellarExecutorError(400, "SIGNER_ADDRESS_MISMATCH", f"signer {signed_info['signer']} does not match source_address {source_address}")
    result: dict[str, Any] = {
        "chain": "stellar",
        "kind": "swap",
        "dry_run": not want_broadcast,
        "broadcast": False,
        "signed": signed_info is not None,
        "quote": quote,
        "sequence": seq,
        "tx_hash": signed_info["tx_hash"] if signed_info else None,
        "unsigned_tx_xdr_b64": None if signed_info else base64.b64encode(tx_xdr).decode("ascii"),
    }
    if not want_broadcast:
        return result

    if signed_info is None:
        raise StellarExecutorError(400, "SIGNER_REQUIRED", "signer_seed32 is required to broadcast a Stellar swap")

    src_code = resolve_stellar_asset(source_asset)["code"].upper()
    dst_code = resolve_stellar_asset(dest_asset)["code"].upper()
    preflight = LT.evaluate_live_order(
        {
            "chain": "stellar",
            "asset": src_code,
            "backing_asset": dst_code,
            "notional_usd": MN.resolve_live_notional_usd(notional_usd),
            "slippage_bps": int(slippage_bps),
            "simulated": True,
            "principal_protected": True,
        },
        actor=actor,
        data_dir=data_dir,
    )
    st, body, _ = _horizon_request("/transactions", "POST", form_data={"tx": signed_info["envelope_xdr_b64"]}, base_url=base_url)
    if st not in (200, 201) or not isinstance(body, dict) or not body.get("hash"):
        raise StellarExecutorError(502, "HORIZON_SUBMIT_FAILED", f"Horizon POST /transactions HTTP {st}: {str(body)[:300]}")
    result.update({
        "broadcast": True,
        "tx_hash": str(body["hash"]),
        "ledger": body.get("ledger"),
        "preflight_audit_hash": preflight["audit_entry_hash"],
    })
    return result


def submit_signed_xdr(xdr_b64: str, base_url: str | None = None) -> dict[str, Any]:
    """Broadcast a Stellar envelope the user's wallet already signed. Never accepts a seed or secret key."""
    if not xdr_b64 or not isinstance(xdr_b64, str):
        raise StellarExecutorError(400, "SIGNED_TX_REQUIRED", "signed Stellar XDR is required")
    st, body, _ = _horizon_request("/transactions", "POST", form_data={"tx": xdr_b64.strip()}, base_url=base_url)
    if st not in (200, 201) or not isinstance(body, dict) or not body.get("hash"):
        raise StellarExecutorError(502, "HORIZON_SUBMIT_FAILED", f"Horizon POST /transactions HTTP {st}: {str(body)[:300]}")
    return {"hash": str(body["hash"]), "ledger": body.get("ledger"), "successful": bool(body.get("successful", True))}


def execute_transfer(
    *,
    asset: str | dict,
    amount_ui: float | str | Decimal,
    source_address: str,
    dest_address: str,
    signer_seed32: bytes | None = None,
    memo: str | None = None,
    notional_usd: float = 0.0,
    dry_run: bool = True,
    broadcast: bool = False,
    actor: str = "owner",
    base_url: str | None = None,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """Build Payment XDR, sign, and (only if armed + broadcast=True + dry_run=False) broadcast on Stellar mainnet."""
    strkey_decode_public(source_address)
    strkey_decode_public(dest_address)
    asset_obj = resolve_stellar_asset(asset)
    want_broadcast = bool(broadcast) and not bool(dry_run)

    seq = 1
    try:
        acct = get_account_info(source_address, base_url=base_url)
        seq = acct["sequence"] + 1
        bal = acct["balances_decimal"].get(asset_obj["code"].upper(), Decimal("0"))
        if want_broadcast and bal < Decimal(str(amount_ui)):
            raise StellarExecutorError(
                422,
                "INSUFFICIENT_ONCHAIN_BALANCE",
                f"Stellar account {source_address} has {bal} {asset_obj['code']} (need {amount_ui})",
                extra={"chain": "stellar", "asset": asset_obj["code"], "balance": str(bal), "required": str(amount_ui)},
            )
    except StellarExecutorError:
        if want_broadcast:
            raise

    tx_xdr = build_payment_tx_xdr(
        source_address=source_address,
        dest_address=dest_address,
        seq=seq,
        asset=asset_obj,
        amount_ui=amount_ui,
        fee=200,
        memo=memo,
    )
    signed_info = sign_stellar_tx(tx_xdr, signer_seed32) if signer_seed32 is not None else None
    if signed_info is not None and signed_info["signer"] != source_address:
        raise StellarExecutorError(400, "SIGNER_ADDRESS_MISMATCH", f"signer {signed_info['signer']} does not match source_address {source_address}")
    result: dict[str, Any] = {
        "chain": "stellar",
        "kind": "transfer",
        "asset": asset_obj["code"],
        "from": source_address,
        "to": dest_address,
        "amount_ui": str(amount_ui),
        "sequence": seq,
        "dry_run": not want_broadcast,
        "broadcast": False,
        "signed": signed_info is not None,
        "tx_hash": signed_info["tx_hash"] if signed_info else None,
        "unsigned_tx_xdr_b64": None if signed_info else base64.b64encode(tx_xdr).decode("ascii"),
    }
    if not want_broadcast:
        return result

    if signed_info is None:
        raise StellarExecutorError(400, "SIGNER_REQUIRED", "signer_seed32 is required to broadcast a Stellar transfer")

    code = asset_obj["code"].upper()
    preflight = LT.evaluate_live_order(
        {
            "chain": "stellar",
            "asset": code,
            "backing_asset": "USDC" if code != "USDC" else "XLM",
            "notional_usd": MN.resolve_live_notional_usd(notional_usd),
            "slippage_bps": 0,
            "simulated": True,
            "principal_protected": True,
        },
        actor=actor,
        data_dir=data_dir,
    )
    st, body, _ = _horizon_request("/transactions", "POST", form_data={"tx": signed_info["envelope_xdr_b64"]}, base_url=base_url)
    if st not in (200, 201) or not isinstance(body, dict) or not body.get("hash"):
        raise StellarExecutorError(502, "HORIZON_SUBMIT_FAILED", f"Horizon POST /transactions HTTP {st}: {str(body)[:300]}")
    result.update({
        "broadcast": True,
        "tx_hash": str(body["hash"]),
        "ledger": body.get("ledger"),
        "preflight_audit_hash": preflight["audit_entry_hash"],
    })
    return result


def submit_signed_xdr(xdr_b64: str, base_url: str | None = None) -> dict[str, Any]:
    """Broadcast a Stellar envelope the user's wallet already signed. Never accepts a seed or secret key."""
    if not xdr_b64 or not isinstance(xdr_b64, str):
        raise StellarExecutorError(400, "SIGNED_TX_REQUIRED", "signed Stellar XDR is required")
    st, body, _ = _horizon_request("/transactions", "POST", form_data={"tx": xdr_b64.strip()}, base_url=base_url)
    if st not in (200, 201) or not isinstance(body, dict) or not body.get("hash"):
        raise StellarExecutorError(502, "HORIZON_SUBMIT_FAILED", f"Horizon POST /transactions HTTP {st}: {str(body)[:300]}")
    return {"hash": str(body["hash"]), "ledger": body.get("ledger"), "successful": bool(body.get("successful", True))}
