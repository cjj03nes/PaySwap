"""Unified multi-chain mainnet executor facade for ENCREAZE (Solana, Ethereum/EVM, Stellar, Bitcoin).

Routes live mainnet quotes, swaps, and transfers to:
  - encreaze_app.solana_executor  (Jupiter v1 + native SOL / SPL / Token-2022 + OpenSSL Ed25519)
  - encreaze_app.evm_executor     (Uniswap v3 QuoterV2 eth_call + EIP-1559 + RFC 6979 secp256k1)
  - encreaze_app.stellar_executor (Horizon /paths/strict-send + Payment/PathPaymentStrictSend XDR + Ed25519)
  - encreaze_app.bitcoin_executor (mempool.space/blockstream + BIP-143 SegWit v0 P2WPKH + RFC 6979 DER)

SAFETY INVARIANT:
  - Default dry_run=True, broadcast=False on every execution method.
  - Real mainnet broadcasts require LIVE mode + ENCREAZE_MAINNET_ARMED=1 + chain arm flag + kill-switch OFF +
    caps/UNLIMITED + passing simulation + explicit broadcast=True and dry_run=False.
  - Private keys are unsealed in memory only for signing and NEVER logged or returned.
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from . import bitcoin_executor as BTC
from . import evm_executor as EVM
from . import mainnet as MN
from . import solana_executor as SOL
from . import stellar_executor as XLM


class MainnetExecutorError(Exception):
    def __init__(self, status: int, code: str, message: str, extra: dict | None = None):
        super().__init__(message)
        self.status = int(status)
        self.code = str(code)
        self.message = str(message)
        self.extra = extra or {}


def _parse_slippage_bps(raw: Any, default: int = 50) -> int:
    val = default if raw is None else raw
    if isinstance(val, bool):
        raise MainnetExecutorError(400, "INVALID_SLIPPAGE_BPS", "slippage_bps must be an integer between 0 and 5000")
    try:
        bps = int(val)
    except (TypeError, ValueError):
        raise MainnetExecutorError(400, "INVALID_SLIPPAGE_BPS", "slippage_bps must be an integer between 0 and 5000") from None
    if bps < 0 or bps > 5000:
        raise MainnetExecutorError(400, "INVALID_SLIPPAGE_BPS", "slippage_bps must be between 0 and 5000 (0%-50%)")
    return bps


def _parse_notional_usd(raw: Any) -> float:
    if raw is None or raw == "":
        return 0.0
    if isinstance(raw, bool):
        raise MainnetExecutorError(400, "INVALID_NOTIONAL_USD", "notional_usd must be a finite non-negative number")
    try:
        val = float(raw)
    except (TypeError, ValueError):
        raise MainnetExecutorError(400, "INVALID_NOTIONAL_USD", "notional_usd must be a finite non-negative number") from None
    if not math.isfinite(val) or val < 0:
        raise MainnetExecutorError(400, "INVALID_NOTIONAL_USD", "notional_usd must be a finite non-negative number")
    return val


def _wrap(fn):
    try:
        return fn()
    except (SOL.SolanaExecutorError, EVM.EvmExecutorError, XLM.StellarExecutorError, BTC.BitcoinExecutorError, MN.MainnetError) as e:
        raise MainnetExecutorError(e.status, e.code, e.message, getattr(e, "extra", None)) from None


def executors_status() -> dict[str, Any]:
    """Return non-secret capability matrix for all 4 real mainnet executors."""
    return {
        "solana": {
            "ready": True,
            "swap_provider": "jupiter_v1",
            "transfers": ["SOL", "SPL", "Token-2022"],
            "signing": "openssl_ed25519",
            "noncustodial_unsigned_tx": True,
        },
        "ethereum": {
            "ready": True,
            "swap_provider": "uniswap_v3_quoter_v2",
            "transfers": ["ETH", "ERC-20"],
            "signing": "rfc6979_secp256k1_eip1559",
            "noncustodial_unsigned_tx": True,
        },
        "stellar": {
            "ready": True,
            "swap_provider": "horizon_paths_strict_send",
            "transfers": ["XLM", "Stellar Credit Assets (USDC, ...)"],
            "signing": "openssl_ed25519_xdr_v1",
            "noncustodial_unsigned_tx": True,
        },
        "bitcoin": {
            "ready": True,
            "swap_provider": None,
            "transfers": ["BTC (SegWit v0 P2WPKH bc1q...)"],
            "signing": "rfc6979_secp256k1_bip143_der",
            "noncustodial_unsigned_tx": True,
        },
    }


def quote_mainnet(payload: dict[str, Any]) -> dict[str, Any]:
    """Fetch a live read-only mainnet quote for Solana, Ethereum, Stellar, or Bitcoin. Never broadcasts."""
    chain = _wrap(lambda: MN.normalize_chain(str(payload.get("chain") or "solana")))
    if chain == "solana":
        return _wrap(lambda: {
            k: v for k, v in SOL.jupiter_quote(
                input_asset=str(payload.get("input_asset") or payload.get("from_asset") or "SOL"),
                output_asset=str(payload.get("output_asset") or payload.get("to_asset") or "USDC"),
                amount_ui=payload.get("amount", "0.1"),
                slippage_bps=_parse_slippage_bps(payload.get("slippage_bps", 50)),
            ).items() if k != "quote_response"
        })
    if chain == "ethereum":
        return _wrap(lambda: EVM.uniswap_v3_quote(
            input_asset=str(payload.get("input_asset") or payload.get("from_asset") or "ETH"),
            output_asset=str(payload.get("output_asset") or payload.get("to_asset") or "USDC"),
            amount_ui=payload.get("amount", "0.1"),
        ))
    if chain == "stellar":
        return _wrap(lambda: XLM.horizon_strict_send_quote(
            source_asset=str(payload.get("input_asset") or payload.get("from_asset") or "XLM"),
            dest_asset=str(payload.get("output_asset") or payload.get("to_asset") or "USDC"),
            source_amount_ui=payload.get("amount", "10"),
        ))
    if chain == "bitcoin":
        return _wrap(lambda: BTC.quote_transfer(
            amount_btc=payload.get("amount", "0.001"),
            from_address=payload.get("from_address") or None,
            fee_tier=str(payload.get("fee_tier") or "half_hour"),
        ))
    raise MainnetExecutorError(400, "UNSUPPORTED_CHAIN", f"unsupported chain: {chain}")


def execute_mainnet_swap(
    payload: dict[str, Any],
    *,
    account_addresses: dict[str, Any] | None = None,
    unsealed_keys: dict[str, Any] | None = None,
    actor: str = "owner",
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """Execute or dry-run a real mainnet DEX swap on Solana, Ethereum, or Stellar."""
    chain = _wrap(lambda: MN.normalize_chain(str(payload.get("chain") or "solana")))
    dry_run = bool(payload.get("dry_run", True))
    broadcast = bool(payload.get("broadcast", False)) and not dry_run
    noncustodial = bool(payload.get("noncustodial", False))
    chains_map = (account_addresses or {}).get("chains") or {}
    slippage_bps = _parse_slippage_bps(payload.get("slippage_bps", 50))
    notional_usd = _parse_notional_usd(payload.get("notional_usd", 0.0))

    if chain == "solana":
        user_pubkey = str(payload.get("from_address") or chains_map.get("solana") or "").strip()
        if not user_pubkey:
            raise MainnetExecutorError(400, "FROM_ADDRESS_REQUIRED", "Solana from_address is required")
        seed = None if noncustodial or not unsealed_keys else bytes.fromhex(str(unsealed_keys["solana_seed_hex"]))
        return _wrap(lambda: SOL.execute_swap(
            input_asset=str(payload.get("input_asset") or payload.get("from_asset") or "SOL"),
            output_asset=str(payload.get("output_asset") or payload.get("to_asset") or "USDC"),
            amount_ui=payload.get("amount"),
            user_pubkey=user_pubkey,
            signer_seed32=seed,
            slippage_bps=slippage_bps,
            notional_usd=notional_usd,
            dry_run=dry_run,
            broadcast=broadcast,
            actor=actor,
            data_dir=data_dir,
        ))
    if chain == "ethereum":
        from_addr = str(payload.get("from_address") or chains_map.get("ethereum") or "").strip()
        if not from_addr:
            raise MainnetExecutorError(400, "FROM_ADDRESS_REQUIRED", "Ethereum from_address is required")
        priv = None if noncustodial or not unsealed_keys else bytes.fromhex(str(unsealed_keys["ethereum_priv_hex"]))
        return _wrap(lambda: EVM.execute_swap(
            input_asset=str(payload.get("input_asset") or payload.get("from_asset") or "ETH"),
            output_asset=str(payload.get("output_asset") or payload.get("to_asset") or "USDC"),
            amount_ui=payload.get("amount"),
            from_address=from_addr,
            priv32=priv,
            slippage_bps=slippage_bps,
            notional_usd=notional_usd,
            dry_run=dry_run,
            broadcast=broadcast,
            actor=actor,
            data_dir=data_dir,
        ))
    if chain == "stellar":
        from_addr = str(payload.get("from_address") or chains_map.get("stellar") or "").strip()
        if not from_addr:
            raise MainnetExecutorError(400, "FROM_ADDRESS_REQUIRED", "Stellar from_address is required")
        seed = None if noncustodial or not unsealed_keys else bytes.fromhex(str(unsealed_keys["stellar_seed_hex"]))
        return _wrap(lambda: XLM.execute_swap(
            source_asset=str(payload.get("input_asset") or payload.get("from_asset") or "XLM"),
            dest_asset=str(payload.get("output_asset") or payload.get("to_asset") or "USDC"),
            amount_ui=payload.get("amount"),
            source_address=from_addr,
            signer_seed32=seed,
            slippage_bps=slippage_bps,
            notional_usd=notional_usd,
            dry_run=dry_run,
            broadcast=broadcast,
            actor=actor,
            data_dir=data_dir,
        ))
    raise MainnetExecutorError(400, "SWAP_UNSUPPORTED_ON_CHAIN", f"onchain DEX swaps are supported on solana, ethereum, stellar (got {chain})")


def execute_mainnet_transfer(
    payload: dict[str, Any],
    *,
    account_addresses: dict[str, Any] | None = None,
    unsealed_keys: dict[str, Any] | None = None,
    actor: str = "owner",
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """Execute or dry-run a real mainnet transfer on Solana, Ethereum, Stellar, or Bitcoin."""
    chain = _wrap(lambda: MN.normalize_chain(str(payload.get("chain") or "solana")))
    dry_run = bool(payload.get("dry_run", True))
    broadcast = bool(payload.get("broadcast", False)) and not dry_run
    noncustodial = bool(payload.get("noncustodial", False))
    chains_map = (account_addresses or {}).get("chains") or {}
    to_addr = str(payload.get("to_address") or payload.get("address_to") or "").strip()
    if not to_addr:
        raise MainnetExecutorError(400, "TO_ADDRESS_REQUIRED", "to_address is required")
    notional_usd = _parse_notional_usd(payload.get("notional_usd", 0.0))

    if chain == "solana":
        from_addr = str(payload.get("from_address") or chains_map.get("solana") or "").strip()
        if not from_addr:
            raise MainnetExecutorError(400, "FROM_ADDRESS_REQUIRED", "Solana from_address is required")
        seed = None if noncustodial or not unsealed_keys else bytes.fromhex(str(unsealed_keys["solana_seed_hex"]))
        return _wrap(lambda: SOL.execute_transfer(
            asset=str(payload.get("asset") or "SOL"),
            amount_ui=payload.get("amount"),
            from_pubkey=from_addr,
            to_pubkey=to_addr,
            signer_seed32=seed,
            notional_usd=notional_usd,
            dry_run=dry_run,
            broadcast=broadcast,
            actor=actor,
            data_dir=data_dir,
        ))
    if chain == "ethereum":
        from_addr = str(payload.get("from_address") or chains_map.get("ethereum") or "").strip()
        if not from_addr:
            raise MainnetExecutorError(400, "FROM_ADDRESS_REQUIRED", "Ethereum from_address is required")
        priv = None if noncustodial or not unsealed_keys else bytes.fromhex(str(unsealed_keys["ethereum_priv_hex"]))
        return _wrap(lambda: EVM.execute_transfer(
            asset=str(payload.get("asset") or "ETH"),
            amount_ui=payload.get("amount"),
            from_address=from_addr,
            to_address=to_addr,
            priv32=priv,
            notional_usd=notional_usd,
            dry_run=dry_run,
            broadcast=broadcast,
            actor=actor,
            data_dir=data_dir,
        ))
    if chain == "stellar":
        from_addr = str(payload.get("from_address") or chains_map.get("stellar") or "").strip()
        if not from_addr:
            raise MainnetExecutorError(400, "FROM_ADDRESS_REQUIRED", "Stellar from_address is required")
        seed = None if noncustodial or not unsealed_keys else bytes.fromhex(str(unsealed_keys["stellar_seed_hex"]))
        return _wrap(lambda: XLM.execute_transfer(
            asset=str(payload.get("asset") or "XLM"),
            amount_ui=payload.get("amount"),
            source_address=from_addr,
            dest_address=to_addr,
            signer_seed32=seed,
            memo=payload.get("memo"),
            notional_usd=notional_usd,
            dry_run=dry_run,
            broadcast=broadcast,
            actor=actor,
            data_dir=data_dir,
        ))
    if chain == "bitcoin":
        from_addr = str(payload.get("from_address") or chains_map.get("bitcoin") or "").strip()
        if not from_addr:
            raise MainnetExecutorError(400, "FROM_ADDRESS_REQUIRED", "Bitcoin from_address is required")
        priv = None if noncustodial or not unsealed_keys else bytes.fromhex(str(unsealed_keys["bitcoin_priv_hex"]))
        return _wrap(lambda: BTC.execute_transfer(
            amount_btc=payload.get("amount"),
            from_address=from_addr,
            to_address=to_addr,
            priv32=priv,
            fee_rate_sat_vb=payload.get("fee_rate_sat_vb"),
            notional_usd=notional_usd,
            dry_run=dry_run,
            broadcast=broadcast,
            actor=actor,
            data_dir=data_dir,
        ))
    raise MainnetExecutorError(400, "UNSUPPORTED_CHAIN", f"unsupported chain: {chain}")


def execute_mainnet_buy(
    payload: dict[str, Any],
    *,
    account_addresses: dict[str, Any] | None = None,
    unsealed_keys: dict[str, Any] | None = None,
    actor: str = "owner",
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """Buy a supported asset by swapping quote_asset (default USDC) -> asset. Default dry_run=True, broadcast=False."""
    p = dict(payload or {})
    target = str(p.get("asset") or p.get("output_asset") or "").strip()
    if not target:
        raise MainnetExecutorError(400, "ASSET_REQUIRED", "asset to buy is required")
    quote_asset = str(p.get("quote_asset") or p.get("pay_asset") or "USDC").strip()
    p["input_asset"] = quote_asset
    p["output_asset"] = target
    res = execute_mainnet_swap(p, account_addresses=account_addresses, unsealed_keys=unsealed_keys, actor=actor, data_dir=data_dir)
    return {**res, "action": "buy", "asset": target, "quote_asset": quote_asset}


def execute_mainnet_sell(
    payload: dict[str, Any],
    *,
    account_addresses: dict[str, Any] | None = None,
    unsealed_keys: dict[str, Any] | None = None,
    actor: str = "owner",
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """Sell a supported asset by swapping asset -> quote_asset (default USDC). Default dry_run=True, broadcast=False."""
    p = dict(payload or {})
    source = str(p.get("asset") or p.get("input_asset") or "").strip()
    if not source:
        raise MainnetExecutorError(400, "ASSET_REQUIRED", "asset to sell is required")
    quote_asset = str(p.get("quote_asset") or p.get("receive_asset") or "USDC").strip()
    p["input_asset"] = source
    p["output_asset"] = quote_asset
    res = execute_mainnet_swap(p, account_addresses=account_addresses, unsealed_keys=unsealed_keys, actor=actor, data_dir=data_dir)
    return {**res, "action": "sell", "asset": source, "quote_asset": quote_asset}


def plan_mainnet_mint(
    payload: dict[str, Any],
    *,
    account_addresses: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build an unsigned custom token mint deployment plan on Solana (never signs or broadcasts)."""
    p = dict(payload or {})
    chain = _wrap(lambda: MN.normalize_chain(str(p.get("chain") or "solana")))
    if chain != "solana":
        raise MainnetExecutorError(400, "UNSUPPORTED_MINT_CHAIN", f"custom token mint planning is currently supported on solana (got {chain})")
    chains_map = (account_addresses or {}).get("chains") or {}
    payer = str(p.get("payer_pubkey") or p.get("from_address") or chains_map.get("solana") or "").strip()
    if not payer:
        raise MainnetExecutorError(400, "PAYER_REQUIRED", "Solana payer_pubkey is required")
    return _wrap(lambda: SOL.build_solana_token_deploy_plan(
        symbol=str(p.get("symbol") or "pBOT"),
        name=str(p.get("name") or "Prediction Market Optimizer"),
        max_supply=int(p.get("max_supply", 100_000_000)),
        requested_decimals=int(p.get("decimals", 18)),
        starting_price_usd=float(p.get("starting_price_usd", 5.0)),
        payer_pubkey=payer,
        mint_pubkey=p.get("mint_pubkey") or None,
        program=str(p.get("program") or "token2022"),
        decimals_override=int(p["decimals_override"]) if p.get("decimals_override") is not None else None,
    ))
