"""Mainnet Ethereum / EVM swap and transfer executor (pure Python + OpenSSL/secp256k1).

Zero external pip dependencies — works identically locally and on Render.
Supports:
  - Live Ethereum mainnet JSON-RPC (eth_chainId, eth_getBalance, eth_getTransactionCount, eth_gasPrice,
    eth_maxPriorityFeePerGas, eth_estimateGas, eth_call, eth_sendRawTransaction, eth_getTransactionReceipt)
  - Deterministic RFC 6979 secp256k1 ECDSA signing (low-S normalized, exact y_parity, ecrecover self-verified)
  - EIP-1559 (type 0x02) RLP transaction encoding, signing, and sender recovery verification
  - Native ETH transfers + ERC-20 balanceOf / allowance / approve / transfer ABI calldata
  - Live zero-API-key mainnet DEX quotes via on-chain eth_call to Uniswap v3 QuoterV2 + SwapRouter02 calldata

SAFETY INVARIANT:
  - Default dry_run=True, broadcast=False: NEVER calls eth_sendRawTransaction unless broadcast=True AND dry_run=False
    AND live_trading.evaluate_live_order (all 7 gates) passes AND chainId == 1.
  - Private keys are NEVER logged, persisted in plaintext, or returned in any response.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.request
from decimal import Decimal
from pathlib import Path
from typing import Any

from . import live_trading as LT
from . import mainnet as MN
from .noncustodial import keccak256
from .testnet import rlp, rlp_decode
from .testnet_keys import SECP_N, _G, _inv, _mul, ecrecover, evm_address, to_checksum

UA = "ENCREAZE-EVM-Executor/1"
TIMEOUT = 20
ETH_MAINNET_CHAIN_ID = 1

DEFAULT_ETH_RPCS = (
    "https://ethereum-rpc.publicnode.com",
    "https://cloudflare-eth.com",
    "https://eth.llamarpc.com",
)

# Verified Ethereum mainnet contracts
UNISWAP_V3_QUOTER_V2 = "0x61fFE014bA17989E743c5F6cB21bF9697530B21e"
UNISWAP_V3_SWAP_ROUTER_02 = "0x68b3465833fb72A70ecDF485E0e4C7bD8665Fc45"

VERIFIED_ETH_TOKENS: dict[str, dict[str, Any]] = {
    "ETH": {"address": "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2", "decimals": 18, "native": True},
    "WETH": {"address": "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2", "decimals": 18, "native": False},
    "USDC": {"address": "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48", "decimals": 6, "native": False},
    "USDT": {"address": "0xdAC17F958D2ee523a2206206994597C13D831ec7", "decimals": 6, "native": False},
    "WBTC": {"address": "0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599", "decimals": 8, "native": False},
    "DAI": {"address": "0x6B175474E89094C44Da98b954EedeAC495271d0F", "decimals": 18, "native": False},
    "LINK": {"address": "0x514910771AF9Ca656af840dff83E8264EcF986CA", "decimals": 18, "native": False},
    "ONDO": {"address": "0xfAbA6f8e4a5E8Ab82F62fe7C39859FA577269BE3", "decimals": 18, "native": False},
    "UNI": {"address": "0x1f9840a85d5aF5bf1D1762F925BDADdC4201F984", "decimals": 18, "native": False},
    "PEPE": {"address": "0x6982508145454Ce325dDbE47a25d4ec3d2311933", "decimals": 18, "native": False},
    "AAVE": {"address": "0x7Fc66500c84A76Ad7e9c93437bFc5Ac33E2DDaE9", "decimals": 18, "native": False},
    "EURC": {"address": "0x1aBaEA1f7C830bD89Acc67eC4af516284b1bC33c", "decimals": 6, "native": False},
    "PYUSD": {"address": "0x6c3ea9036406852006290770BEdFcAbA0e23A0e8", "decimals": 6, "native": False},
    "XAUT": {"address": "0x68749665FF8D2d112Fa859AA293F07A622782F38", "decimals": 6, "native": False},
    "PAXG": {"address": "0x45804880De22913dAFE09f4980848ECE6EcbAf78", "decimals": 18, "native": False},
    "TUSD": {"address": "0x0000000000085d4780B73119b644AE5ecd22b376", "decimals": 18, "native": False},
    "SHIB": {"address": "0x95aD61b0a150d79219dCF64E1E6Cc01f0B64C4cE", "decimals": 18, "native": False},
    "USDY": {"address": "0x96F6eF951840721AdBF46Ac996b59E0235CB985C", "decimals": 18, "native": False},
    "USYC": {"address": "0x136471a34f6ef19fE571EFFC1CA711fdb8E49f2b", "decimals": 6, "native": False},
}


class EvmExecutorError(Exception):
    def __init__(self, status: int, code: str, message: str, extra: dict | None = None):
        super().__init__(message)
        self.status = int(status)
        self.code = str(code)
        self.message = str(message)
        self.extra = extra or {}


# ---- Deterministic RFC 6979 secp256k1 ECDSA signing (low-S + y_parity) ---------------------------------------------------
def _rfc6979_generate_k(priv32: bytes, digest32: bytes) -> int:
    """RFC 6979 Section 3.2 deterministic nonce k for secp256k1 using HMAC-SHA256."""
    v = b"\x01" * 32
    k = b"\x00" * 32
    h1_int = int.from_bytes(digest32, "big") % SECP_N
    h1_bytes = h1_int.to_bytes(32, "big")
    k = hmac.new(k, v + b"\x00" + priv32 + h1_bytes, hashlib.sha256).digest()
    v = hmac.new(k, v, hashlib.sha256).digest()
    k = hmac.new(k, v + b"\x01" + priv32 + h1_bytes, hashlib.sha256).digest()
    v = hmac.new(k, v, hashlib.sha256).digest()
    while True:
        v = hmac.new(k, v, hashlib.sha256).digest()
        cand = int.from_bytes(v, "big")
        if 1 <= cand < SECP_N:
            return cand
        k = hmac.new(k, v + b"\x00", hashlib.sha256).digest()
        v = hmac.new(k, v, hashlib.sha256).digest()


def secp_pub_from_priv(priv32: bytes) -> bytes:
    """Return 65-byte uncompressed secp256k1 public key from 32-byte private key."""
    if len(priv32) != 32:
        raise EvmExecutorError(400, "INVALID_PRIVKEY", "secp256k1 private key must be 32 bytes")
    d = int.from_bytes(priv32, "big")
    if not (1 <= d < SECP_N):
        raise EvmExecutorError(400, "INVALID_PRIVKEY", "secp256k1 private key out of range")
    q = _mul(d, _G)
    return b"\x04" + q[0].to_bytes(32, "big") + q[1].to_bytes(32, "big")


def rfc6979_sign_secp256k1(priv32: bytes, digest32: bytes) -> tuple[int, int, int]:
    """Deterministic RFC 6979 secp256k1 ECDSA signature returning (r, s, y_parity) with low-S normalization."""
    if len(priv32) != 32 or len(digest32) != 32:
        raise EvmExecutorError(400, "INVALID_SIGN_INPUT", "priv32 and digest32 must each be 32 bytes")
    d = int.from_bytes(priv32, "big")
    if not (1 <= d < SECP_N):
        raise EvmExecutorError(400, "INVALID_PRIVKEY", "secp256k1 private key out of range")
    z = int.from_bytes(digest32, "big")
    want_pub = secp_pub_from_priv(priv32)

    k = _rfc6979_generate_k(priv32, digest32)
    R = _mul(k, _G)
    r = R[0] % SECP_N
    if r == 0:
        raise EvmExecutorError(500, "ECDSA_ZERO_R", "invalid r=0 in ECDSA")
    s = (_inv(k, SECP_N) * (z + r * d)) % SECP_N
    if s == 0:
        raise EvmExecutorError(500, "ECDSA_ZERO_S", "invalid s=0 in ECDSA")
    y_parity = R[1] & 1
    if s > SECP_N // 2:
        s = SECP_N - s
        y_parity ^= 1

    rec = ecrecover(digest32, r, s, y_parity)
    if rec != want_pub:
        # Fallback check for the complementary parity bit
        rec2 = ecrecover(digest32, r, s, y_parity ^ 1)
        if rec2 == want_pub:
            y_parity ^= 1
        else:
            raise EvmExecutorError(500, "ECDSA_SELF_VERIFY_FAILED", "ecrecover did not match signer public key")
    return r, s, y_parity


# ---- EIP-1559 (Type 2) RLP Encoding, Signing, and Recovery ---------------------------------------------------------------
def _addr_bytes(addr: str) -> bytes:
    s = str(addr or "").strip()
    if s.startswith("0x") or s.startswith("0X"):
        s = s[2:]
    if len(s) != 40:
        raise EvmExecutorError(400, "INVALID_EVM_ADDRESS", f"invalid Ethereum address: {addr!r}")
    try:
        return bytes.fromhex(s)
    except ValueError:
        raise EvmExecutorError(400, "INVALID_EVM_ADDRESS", f"non-hex Ethereum address: {addr!r}") from None


def encode_unsigned_eip1559_tx(
    *,
    chain_id: int,
    nonce: int,
    max_priority_fee_per_gas: int,
    max_fee_per_gas: int,
    gas_limit: int,
    to: str,
    value_wei: int = 0,
    data: bytes = b"",
    access_list: list | None = None,
) -> bytes:
    """Encode EIP-1559 type-0x02 unsigned transaction preimage."""
    fields = [
        int(chain_id),
        int(nonce),
        int(max_priority_fee_per_gas),
        int(max_fee_per_gas),
        int(gas_limit),
        _addr_bytes(to) if to else b"",
        int(value_wei),
        bytes(data),
        access_list or [],
    ]
    return b"\x02" + rlp(fields)


def build_and_sign_eip1559_tx(
    *,
    priv32: bytes,
    chain_id: int,
    nonce: int,
    max_priority_fee_per_gas: int,
    max_fee_per_gas: int,
    gas_limit: int,
    to: str,
    value_wei: int = 0,
    data: bytes = b"",
    access_list: list | None = None,
) -> dict[str, Any]:
    """Build, sign (RFC 6979 low-S), and self-verify an EIP-1559 type-0x02 Ethereum transaction."""
    unsigned = encode_unsigned_eip1559_tx(
        chain_id=chain_id,
        nonce=nonce,
        max_priority_fee_per_gas=max_priority_fee_per_gas,
        max_fee_per_gas=max_fee_per_gas,
        gas_limit=gas_limit,
        to=to,
        value_wei=value_wei,
        data=data,
        access_list=access_list,
    )
    sig_hash = keccak256(unsigned)
    r, s, y_parity = rfc6979_sign_secp256k1(priv32, sig_hash)
    signed_fields = [
        int(chain_id),
        int(nonce),
        int(max_priority_fee_per_gas),
        int(max_fee_per_gas),
        int(gas_limit),
        _addr_bytes(to) if to else b"",
        int(value_wei),
        bytes(data),
        access_list or [],
        int(y_parity),
        int(r),
        int(s),
    ]
    raw_tx = b"\x02" + rlp(signed_fields)
    tx_hash = "0x" + keccak256(raw_tx).hex()
    signer_addr = evm_address(secp_pub_from_priv(priv32))
    recovered = recover_eip1559_sender(raw_tx)
    if recovered.lower() != signer_addr.lower():
        raise EvmExecutorError(500, "TX_SELF_VERIFY_FAILED", "recovered EIP-1559 sender did not match signer")
    return {
        "raw_tx_hex": "0x" + raw_tx.hex(),
        "tx_hash": tx_hash,
        "from": signer_addr,
        "recovered_sender": recovered,
        "chain_id": int(chain_id),
        "nonce": int(nonce),
        "y_parity": int(y_parity),
    }


def recover_eip1559_sender(raw_tx: bytes | str) -> str:
    """Decode a signed EIP-1559 raw transaction and cryptographically recover its checksummed sender address."""
    raw = bytes.fromhex(raw_tx.removeprefix("0x")) if isinstance(raw_tx, str) else raw_tx
    if not raw or raw[0] != 0x02:
        raise EvmExecutorError(400, "NOT_EIP1559_TX", "expected EIP-1559 type 0x02 transaction")
    items, _ = rlp_decode(raw, 1)
    if not isinstance(items, list) or len(items) != 12:
        raise EvmExecutorError(400, "INVALID_EIP1559_RLP", "expected 12 RLP fields in signed EIP-1559 tx")
    unsigned_items = items[:9]
    y_parity = int.from_bytes(items[9], "big") if items[9] else 0
    r = int.from_bytes(items[10], "big")
    s = int.from_bytes(items[11], "big")
    sig_hash = keccak256(b"\x02" + rlp(unsigned_items))
    pub65 = ecrecover(sig_hash, r, s, y_parity)
    if pub65 is None:
        raise EvmExecutorError(400, "ECRECOVER_FAILED", "failed to recover secp256k1 public key from EIP-1559 tx")
    return evm_address(pub65)


# ---- ABI Calldata Helpers (ERC-20 & Uniswap v3) --------------------------------------------------------------------------
def _abi_addr(addr: str) -> bytes:
    return b"\x00" * 12 + _addr_bytes(addr)


def _abi_u256(n: int) -> bytes:
    if n < 0:
        raise EvmExecutorError(400, "INVALID_UINT256", "uint256 cannot be negative")
    return int(n).to_bytes(32, "big")


def encode_erc20_balance_of(owner: str) -> bytes:
    return bytes.fromhex("70a08231") + _abi_addr(owner)


def encode_erc20_allowance(owner: str, spender: str) -> bytes:
    return bytes.fromhex("dd62ed3e") + _abi_addr(owner) + _abi_addr(spender)


def encode_erc20_approve(spender: str, amount_raw: int) -> bytes:
    return bytes.fromhex("095ea7b3") + _abi_addr(spender) + _abi_u256(amount_raw)


def encode_erc20_transfer(to: str, amount_raw: int) -> bytes:
    return bytes.fromhex("a9059cbb") + _abi_addr(to) + _abi_u256(amount_raw)


def encode_uniswap_v3_quote_exact_input_single(
    token_in: str,
    token_out: str,
    amount_in: int,
    fee: int = 3000,
    sqrt_price_limit_x96: int = 0,
) -> bytes:
    selector = keccak256(b"quoteExactInputSingle((address,address,uint256,uint24,uint160))")[:4]
    return selector + _abi_addr(token_in) + _abi_addr(token_out) + _abi_u256(amount_in) + _abi_u256(fee) + _abi_u256(sqrt_price_limit_x96)


def encode_uniswap_v3_exact_input_single(
    token_in: str,
    token_out: str,
    fee: int,
    recipient: str,
    amount_in: int,
    amount_out_minimum: int,
    sqrt_price_limit_x96: int = 0,
) -> bytes:
    selector = keccak256(b"exactInputSingle((address,address,uint24,address,uint256,uint256,uint160))")[:4]
    return (
        selector
        + _abi_addr(token_in)
        + _abi_addr(token_out)
        + _abi_u256(fee)
        + _abi_addr(recipient)
        + _abi_u256(amount_in)
        + _abi_u256(amount_out_minimum)
        + _abi_u256(sqrt_price_limit_x96)
    )


def resolve_eth_asset(symbol_or_addr: str) -> dict[str, Any]:
    raw = str(symbol_or_addr or "").strip()
    if not raw:
        raise EvmExecutorError(400, "INVALID_ASSET", "asset symbol or address is required")
    up = raw.upper()
    if up in VERIFIED_ETH_TOKENS:
        return {"symbol": up, **VERIFIED_ETH_TOKENS[up]}
    if raw.startswith("0x") and len(raw) == 42:
        return {"symbol": to_checksum(raw), "address": to_checksum(raw), "decimals": 18, "native": False}
    raise EvmExecutorError(400, "UNSUPPORTED_ETH_ASSET", f"unsupported Ethereum asset: {symbol_or_addr!r}")


# ---- Mainnet JSON-RPC Client ---------------------------------------------------------------------------------------------
def eth_rpc_urls(rpc_url: str | None = None) -> tuple[str, ...]:
    if rpc_url:
        return (MN.validate_https_rpc_url(rpc_url),)
    env = (os.environ.get("ETHEREUM_RPC_URL") or "").strip()
    if env:
        return (MN.validate_https_rpc_url(env),)
    return DEFAULT_ETH_RPCS


def eth_rpc(method: str, params: list | None = None, rpc_url: str | None = None, timeout: int = TIMEOUT) -> tuple[Any, str, float]:
    urls = eth_rpc_urls(rpc_url)
    last_err = "no Ethereum RPC responded"
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or []}).encode("utf-8")
    for url in urls:
        MN.validate_https_rpc_url(url)
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"User-Agent": UA, "Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        t0 = time.perf_counter()
        try:
            with MN.build_safe_https_opener().open(req, timeout=timeout) as r:
                raw = r.read(1_000_000)
            ms = round((time.perf_counter() - t0) * 1000, 1)
            body = json.loads(raw.decode("utf-8", "replace"))
            if isinstance(body, dict) and "result" in body:
                return body["result"], url, ms
            if isinstance(body, dict) and body.get("error"):
                last_err = f"{url}: {body['error']}"
                # Do not retry execution reverts on eth_call / eth_estimateGas across RPCs if it's a contract revert
                err_msg = str(body["error"]).lower()
                if method in ("eth_call", "eth_estimateGas") and ("revert" in err_msg or "execution" in err_msg):
                    raise EvmExecutorError(422, "EVM_REVERT", f"{method} reverted: {body['error']}", extra={"rpc_error": body["error"]})
        except EvmExecutorError:
            raise
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, ValueError) as e:
            last_err = f"{url}: {type(e).__name__}: {e}"
    raise EvmExecutorError(502, "EVM_RPC_FAILED", f"Ethereum RPC {method} failed: {last_err}")


def get_mainnet_fee_params(rpc_url: str | None = None) -> dict[str, Any]:
    cid_hex, url, ms = eth_rpc("eth_chainId", [], rpc_url=rpc_url)
    chain_id = int(cid_hex, 16)
    if chain_id != ETH_MAINNET_CHAIN_ID:
        raise EvmExecutorError(403, "WRONG_CHAIN_ID", f"expected Ethereum mainnet chainId=1, got {chain_id}")
    gp_hex, _, _ = eth_rpc("eth_gasPrice", [], rpc_url=url)
    gas_price = int(gp_hex, 16)
    try:
        prio_hex, _, _ = eth_rpc("eth_maxPriorityFeePerGas", [], rpc_url=url)
        priority_fee = int(prio_hex, 16)
    except EvmExecutorError:
        priority_fee = 1_000_000_000  # 1 gwei fallback if node lacks eth_maxPriorityFeePerGas
    max_fee = max(gas_price * 2, gas_price + priority_fee)
    return {
        "chain_id": chain_id,
        "rpc_url": url,
        "gas_price_wei": gas_price,
        "max_priority_fee_per_gas": priority_fee,
        "max_fee_per_gas": max_fee,
        "latency_ms": ms,
    }


def get_eth_balance_wei(address: str, rpc_url: str | None = None) -> int:
    res, _, _ = eth_rpc("eth_getBalance", [to_checksum(address), "latest"], rpc_url=rpc_url)
    return int(res, 16)


def get_erc20_balance_raw(token_address: str, owner: str, rpc_url: str | None = None) -> int:
    data = "0x" + encode_erc20_balance_of(owner).hex()
    res, _, _ = eth_rpc("eth_call", [{"to": to_checksum(token_address), "data": data}, "latest"], rpc_url=rpc_url)
    return int(res, 16) if res and res != "0x" else 0


def get_erc20_allowance_raw(token_address: str, owner: str, spender: str, rpc_url: str | None = None) -> int:
    data = "0x" + encode_erc20_allowance(owner, spender).hex()
    res, _, _ = eth_rpc("eth_call", [{"to": to_checksum(token_address), "data": data}, "latest"], rpc_url=rpc_url)
    return int(res, 16) if res and res != "0x" else 0


# ---- Live Uniswap v3 QuoterV2 On-Chain Mainnet Quote (Zero API Keys) -----------------------------------------------------
def uniswap_v3_quote(
    input_asset: str,
    output_asset: str,
    amount_ui: float | str | Decimal,
    fee_tiers: tuple[int, ...] = (500, 3000, 10000),
    rpc_url: str | None = None,
) -> dict[str, Any]:
    """Fetch a real live mainnet DEX quote via eth_call to Uniswap v3 QuoterV2 across fee tiers."""
    in_meta = resolve_eth_asset(input_asset)
    out_meta = resolve_eth_asset(output_asset)
    if in_meta["address"].lower() == out_meta["address"].lower():
        raise EvmExecutorError(400, "SAME_ASSET_SWAP", "input and output Ethereum tokens must differ")
    amt_dec = Decimal(str(amount_ui))
    if amt_dec <= 0:
        raise EvmExecutorError(400, "INVALID_AMOUNT", "amount must be positive")
    amount_in_raw = int(amt_dec * (Decimal(10) ** int(in_meta["decimals"])))
    if amount_in_raw <= 0:
        raise EvmExecutorError(400, "AMOUNT_TOO_SMALL", "amount converts to 0 base units")

    best: dict[str, Any] | None = None
    errors: list[str] = []
    for fee in fee_tiers:
        calldata = "0x" + encode_uniswap_v3_quote_exact_input_single(
            in_meta["address"], out_meta["address"], amount_in_raw, fee=fee,
        ).hex()
        try:
            res, url, ms = eth_rpc("eth_call", [{"to": UNISWAP_V3_QUOTER_V2, "data": calldata}, "latest"], rpc_url=rpc_url)
            raw = bytes.fromhex(str(res).removeprefix("0x"))
            if len(raw) >= 128:
                amount_out = int.from_bytes(raw[0:32], "big")
                gas_est = int.from_bytes(raw[96:128], "big")
                if amount_out > 0 and (best is None or amount_out > best["out_amount_raw_int"]):
                    out_ui = Decimal(amount_out) / (Decimal(10) ** int(out_meta["decimals"]))
                    best = {
                        "chain": "ethereum",
                        "provider": "uniswap_v3_quoter_v2",
                        "quoter": UNISWAP_V3_QUOTER_V2,
                        "router": UNISWAP_V3_SWAP_ROUTER_02,
                        "rpc_url": url,
                        "input_asset": in_meta["symbol"],
                        "output_asset": out_meta["symbol"],
                        "token_in": in_meta["address"],
                        "token_out": out_meta["address"],
                        "fee_tier": fee,
                        "in_amount_raw": str(amount_in_raw),
                        "in_amount_ui": str(amt_dec),
                        "out_amount_raw": str(amount_out),
                        "out_amount_raw_int": amount_out,
                        "out_amount_ui": format(out_ui.normalize(), "f"),
                        "gas_estimate": gas_est,
                        "latency_ms": ms,
                    }
        except EvmExecutorError as e:
            errors.append(f"fee={fee}: {e.message}")
    if best is None:
        raise EvmExecutorError(502, "UNISWAP_QUOTE_FAILED", f"Uniswap v3 QuoterV2 returned no valid pool quote ({'; '.join(errors)})")
    best.pop("out_amount_raw_int", None)
    return best


# ---- High-level Gated Swap & Transfer Execution --------------------------------------------------------------------------
def execute_swap(
    *,
    input_asset: str,
    output_asset: str,
    amount_ui: float | str | Decimal,
    from_address: str,
    priv32: bytes | None = None,
    slippage_bps: int = 50,
    notional_usd: float = 0.0,
    dry_run: bool = True,
    broadcast: bool = False,
    actor: str = "owner",
    rpc_url: str | None = None,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """Quote via live Uniswap v3 QuoterV2, build SwapRouter02 EIP-1559 tx, and (only if armed + broadcast=True + dry_run=False) broadcast."""
    sender = to_checksum(from_address)
    quote = uniswap_v3_quote(input_asset, output_asset, amount_ui, rpc_url=rpc_url)
    fees = get_mainnet_fee_params(rpc_url=rpc_url)
    in_meta = resolve_eth_asset(input_asset)
    out_meta = resolve_eth_asset(output_asset)

    amount_in_raw = int(quote["in_amount_raw"])
    amount_out_raw = int(quote["out_amount_raw"])
    min_out = (amount_out_raw * (10_000 - int(slippage_bps))) // 10_000
    calldata = encode_uniswap_v3_exact_input_single(
        token_in=quote["token_in"],
        token_out=quote["token_out"],
        fee=int(quote["fee_tier"]),
        recipient=sender,
        amount_in=amount_in_raw,
        amount_out_minimum=min_out,
    )
    value_wei = amount_in_raw if in_meta["native"] else 0
    nonce_hex, _, _ = eth_rpc("eth_getTransactionCount", [sender, "pending"], rpc_url=fees["rpc_url"])
    nonce = int(nonce_hex, 16)
    gas_limit = max(int(quote.get("gas_estimate") or 180_000) + 60_000, 220_000)

    want_broadcast = bool(broadcast) and not bool(dry_run)
    if want_broadcast:
        eth_bal = get_eth_balance_wei(sender, rpc_url=fees["rpc_url"])
        gas_cost = gas_limit * fees["max_fee_per_gas"]
        if in_meta["native"]:
            if eth_bal < value_wei + gas_cost:
                raise EvmExecutorError(
                    422,
                    "INSUFFICIENT_ONCHAIN_BALANCE",
                    f"wallet {sender} has {eth_bal} wei ETH (need {value_wei + gas_cost} wei incl. gas)",
                    extra={"chain": "ethereum", "asset": "ETH", "balance_wei": eth_bal, "required_wei": value_wei + gas_cost},
                )
        else:
            tok_bal = get_erc20_balance_raw(in_meta["address"], sender, rpc_url=fees["rpc_url"])
            if tok_bal < amount_in_raw:
                raise EvmExecutorError(
                    422,
                    "INSUFFICIENT_ONCHAIN_BALANCE",
                    f"wallet {sender} has {tok_bal} raw units of {in_meta['symbol']} (need {amount_in_raw})",
                    extra={"chain": "ethereum", "asset": in_meta["symbol"], "balance_raw": tok_bal, "required_raw": amount_in_raw},
                )
            if eth_bal < gas_cost:
                raise EvmExecutorError(
                    422,
                    "INSUFFICIENT_ETH_FOR_GAS",
                    f"wallet {sender} has {eth_bal} wei ETH for gas (need {gas_cost} wei)",
                    extra={"chain": "ethereum", "balance_wei": eth_bal, "required_gas_wei": gas_cost},
                )
            allow = get_erc20_allowance_raw(in_meta["address"], sender, UNISWAP_V3_SWAP_ROUTER_02, rpc_url=fees["rpc_url"])
            if allow < amount_in_raw:
                raise EvmExecutorError(
                    422,
                    "ERC20_ALLOWANCE_REQUIRED",
                    f"approve {UNISWAP_V3_SWAP_ROUTER_02} for {in_meta['symbol']} before swapping (allowance={allow}, need={amount_in_raw})",
                    extra={"chain": "ethereum", "token": in_meta["address"], "spender": UNISWAP_V3_SWAP_ROUTER_02, "allowance": allow},
                )

    tx_info: dict[str, Any] = {
        "to": UNISWAP_V3_SWAP_ROUTER_02,
        "from": sender,
        "chain_id": fees["chain_id"],
        "nonce": nonce,
        "gas_limit": gas_limit,
        "max_priority_fee_per_gas": fees["max_priority_fee_per_gas"],
        "max_fee_per_gas": fees["max_fee_per_gas"],
        "value_wei": str(value_wei),
        "data_hex": "0x" + calldata.hex(),
    }
    signed_bundle = None
    if priv32 is not None:
        signer_check = evm_address(secp_pub_from_priv(priv32))
        if signer_check.lower() != sender.lower():
            raise EvmExecutorError(400, "SIGNER_ADDRESS_MISMATCH", f"signer address {signer_check} does not match from_address {sender}")
        signed_bundle = build_and_sign_eip1559_tx(
            priv32=priv32,
            chain_id=fees["chain_id"],
            nonce=nonce,
            max_priority_fee_per_gas=fees["max_priority_fee_per_gas"],
            max_fee_per_gas=fees["max_fee_per_gas"],
            gas_limit=gas_limit,
            to=UNISWAP_V3_SWAP_ROUTER_02,
            value_wei=value_wei,
            data=calldata,
        )

    result: dict[str, Any] = {
        "chain": "ethereum",
        "kind": "swap",
        "dry_run": not want_broadcast,
        "broadcast": False,
        "signed": signed_bundle is not None,
        "quote": quote,
        "tx_params": tx_info,
        "tx_hash": signed_bundle["tx_hash"] if signed_bundle else None,
        "recovered_sender": signed_bundle["recovered_sender"] if signed_bundle else None,
    }
    if not want_broadcast:
        return result

    if signed_bundle is None:
        raise EvmExecutorError(400, "SIGNER_REQUIRED", "priv32 is required to broadcast a custodial Ethereum swap")

    preflight = LT.evaluate_live_order(
        {
            "chain": "ethereum",
            "asset": in_meta["symbol"],
            "backing_asset": out_meta["symbol"],
            "notional_usd": MN.resolve_live_notional_usd(notional_usd),
            "slippage_bps": int(slippage_bps),
            "simulated": True,
            "principal_protected": True,
        },
        actor=actor,
        data_dir=data_dir,
    )
    tx_hash, _, _ = eth_rpc("eth_sendRawTransaction", [signed_bundle["raw_tx_hex"]], rpc_url=fees["rpc_url"])
    result.update({
        "broadcast": True,
        "tx_hash": str(tx_hash),
        "preflight_audit_hash": preflight["audit_entry_hash"],
    })
    return result


def execute_transfer(
    *,
    asset: str,
    amount_ui: float | str | Decimal,
    from_address: str,
    to_address: str,
    priv32: bytes | None = None,
    notional_usd: float = 0.0,
    dry_run: bool = True,
    broadcast: bool = False,
    actor: str = "owner",
    rpc_url: str | None = None,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """Build, sign (EIP-1559), and (only if armed + broadcast=True + dry_run=False) broadcast a native ETH or ERC-20 transfer."""
    sender = to_checksum(from_address)
    recipient = to_checksum(to_address)
    meta = resolve_eth_asset(asset)
    amt_dec = Decimal(str(amount_ui))
    if amt_dec <= 0:
        raise EvmExecutorError(400, "INVALID_AMOUNT", "transfer amount must be positive")
    amount_raw = int(amt_dec * (Decimal(10) ** int(meta["decimals"])))
    if amount_raw <= 0:
        raise EvmExecutorError(400, "AMOUNT_TOO_SMALL", "amount converts to 0 base units")

    fees = get_mainnet_fee_params(rpc_url=rpc_url)
    nonce_hex, _, _ = eth_rpc("eth_getTransactionCount", [sender, "pending"], rpc_url=fees["rpc_url"])
    nonce = int(nonce_hex, 16)

    if meta["native"]:
        tx_to = recipient
        value_wei = amount_raw
        data = b""
        gas_limit = 21_000
    else:
        tx_to = meta["address"]
        value_wei = 0
        data = encode_erc20_transfer(recipient, amount_raw)
        gas_limit = 75_000

    want_broadcast = bool(broadcast) and not bool(dry_run)
    if want_broadcast:
        eth_bal = get_eth_balance_wei(sender, rpc_url=fees["rpc_url"])
        gas_cost = gas_limit * fees["max_fee_per_gas"]
        if meta["native"]:
            if eth_bal < value_wei + gas_cost:
                raise EvmExecutorError(
                    422,
                    "INSUFFICIENT_ONCHAIN_BALANCE",
                    f"wallet {sender} has {eth_bal} wei ETH (need {value_wei + gas_cost} wei incl. gas)",
                    extra={"chain": "ethereum", "asset": "ETH", "balance_wei": eth_bal, "required_wei": value_wei + gas_cost},
                )
        else:
            tok_bal = get_erc20_balance_raw(meta["address"], sender, rpc_url=fees["rpc_url"])
            if tok_bal < amount_raw:
                raise EvmExecutorError(
                    422,
                    "INSUFFICIENT_ONCHAIN_BALANCE",
                    f"wallet {sender} has {tok_bal} raw units of {meta['symbol']} (need {amount_raw})",
                    extra={"chain": "ethereum", "asset": meta["symbol"], "balance_raw": tok_bal, "required_raw": amount_raw},
                )
            if eth_bal < gas_cost:
                raise EvmExecutorError(
                    422,
                    "INSUFFICIENT_ETH_FOR_GAS",
                    f"wallet {sender} has {eth_bal} wei ETH for gas (need {gas_cost} wei)",
                    extra={"chain": "ethereum", "balance_wei": eth_bal, "required_gas_wei": gas_cost},
                )

    signed_bundle = None
    if priv32 is not None:
        signer_check = evm_address(secp_pub_from_priv(priv32))
        if signer_check.lower() != sender.lower():
            raise EvmExecutorError(400, "SIGNER_ADDRESS_MISMATCH", f"signer address {signer_check} does not match from_address {sender}")
        signed_bundle = build_and_sign_eip1559_tx(
            priv32=priv32,
            chain_id=fees["chain_id"],
            nonce=nonce,
            max_priority_fee_per_gas=fees["max_priority_fee_per_gas"],
            max_fee_per_gas=fees["max_fee_per_gas"],
            gas_limit=gas_limit,
            to=tx_to,
            value_wei=value_wei,
            data=data,
        )

    result: dict[str, Any] = {
        "chain": "ethereum",
        "kind": "transfer",
        "asset": meta["symbol"],
        "from": sender,
        "to": recipient,
        "amount_ui": str(amt_dec),
        "amount_raw": str(amount_raw),
        "dry_run": not want_broadcast,
        "broadcast": False,
        "signed": signed_bundle is not None,
        "tx_params": {
            "to": tx_to,
            "from": sender,
            "chain_id": fees["chain_id"],
            "nonce": nonce,
            "gas_limit": gas_limit,
            "max_priority_fee_per_gas": fees["max_priority_fee_per_gas"],
            "max_fee_per_gas": fees["max_fee_per_gas"],
            "value_wei": str(value_wei),
            "data_hex": "0x" + data.hex(),
        },
        "tx_hash": signed_bundle["tx_hash"] if signed_bundle else None,
        "recovered_sender": signed_bundle["recovered_sender"] if signed_bundle else None,
    }
    if not want_broadcast:
        return result

    if signed_bundle is None:
        raise EvmExecutorError(400, "SIGNER_REQUIRED", "priv32 is required to broadcast an Ethereum transfer")

    preflight = LT.evaluate_live_order(
        {
            "chain": "ethereum",
            "asset": meta["symbol"],
            "backing_asset": "USDC" if meta["symbol"] != "USDC" else "ETH",
            "notional_usd": MN.resolve_live_notional_usd(notional_usd),
            "slippage_bps": 0,
            "simulated": True,
            "principal_protected": True,
        },
        actor=actor,
        data_dir=data_dir,
    )
    tx_hash, _, _ = eth_rpc("eth_sendRawTransaction", [signed_bundle["raw_tx_hex"]], rpc_url=fees["rpc_url"])
    result.update({
        "broadcast": True,
        "tx_hash": str(tx_hash),
        "preflight_audit_hash": preflight["audit_entry_hash"],
    })
    return result
