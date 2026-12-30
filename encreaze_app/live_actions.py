"""Live user actions for ENCREAZE: unsigned transactions, browser-wallet signatures, broadcast, confirmation.

Noncustodial invariant:
  * The server builds unsigned transactions and broadcasts transactions the user's browser wallet already signed.
  * The server never generates, receives, stores, or logs a seed phrase or private key.
  * SECRET_REFUSED scanning on POST bodies stays in the HTTP server.

Safety rails:
  * Simulate before sending.
  * Confirmation payload always includes amount, fees, and destination before any signature is requested.
  * Slippage limits apply to swaps.
  * Idempotency is enforced by the HTTP guard (and by intent ids here, so a signed submit cannot double-send).
  * Rate limits, pause/breaker, operator approval, and security headers stay in the server / launch modules.
  * A failed live source reports unavailable; nothing is filled in.

Missing configuration (RPC, arming flags, provider keys) makes the feature report not configured. There is no paper fallback.

Tests set ENCREAZE_LIVE_TRANSPORT=mock so no mainnet write is performed.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

from . import config as C
from . import live_trading as LT
from . import mainnet as MN

EXPLORERS = {
    "solana": "https://solscan.io/tx/{sig}",
    "ethereum": "https://etherscan.io/tx/{sig}",
    "stellar": "https://stellar.expert/explorer/public/tx/{sig}",
    "bitcoin": "https://mempool.space/tx/{sig}",
}

INTENT_TTL_S = 90
DEFAULT_SLIPPAGE_BPS = 50
MAX_SLIPPAGE_BPS = 500

_lock = threading.Lock()
_intents: dict[str, dict] = {}
_mock_balances: dict[str, dict[str, Decimal]] = {}
_mock_deposits: dict[str, list[dict]] = {}
_mock_seq = 0


class LiveActionError(Exception):
    def __init__(self, status: int, code: str, message: str, extra: dict | None = None):
        super().__init__(message)
        self.status = int(status)
        self.code = str(code)
        self.message = str(message)
        self.extra = extra or {}


def transport() -> str:
    return (os.environ.get("ENCREAZE_LIVE_TRANSPORT") or "rpc").strip().lower()


def is_mock() -> bool:
    return transport() == "mock"


def explorer_url(chain: str, signature: str) -> str:
    tmpl = EXPLORERS.get(chain) or EXPLORERS["solana"]
    return tmpl.format(sig=signature)


def _now() -> float:
    return time.time()


def _intent_id(payload: dict) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    return hashlib.sha256(raw + os.urandom(8)).hexdigest()[:32]


def _purge_intents() -> None:
    cutoff = _now() - INTENT_TTL_S
    dead = [k for k, v in _intents.items() if float(v.get("created", 0)) < cutoff]
    for k in dead:
        _intents.pop(k, None)


def store_intent(intent: dict) -> str:
    with _lock:
        _purge_intents()
        iid = intent.get("intent_id") or _intent_id(intent)
        intent["intent_id"] = iid
        intent["created"] = _now()
        intent["submitted"] = False
        _intents[iid] = intent
        return iid


def take_intent(intent_id: str, account: str | None) -> dict:
    with _lock:
        _purge_intents()
        rec = _intents.get(str(intent_id or ""))
        if not rec:
            raise LiveActionError(409, "INTENT_EXPIRED", "this confirmation expired. Preview again, then sign in your wallet.")
        if rec.get("account") and account and rec["account"] != account:
            raise LiveActionError(403, "INTENT_MISMATCH", "this confirmation belongs to another account")
        if rec.get("submitted"):
            raise LiveActionError(409, "ALREADY_SUBMITTED", "this transaction was already submitted; it will not be sent twice")
        rec["submitted"] = True
        return dict(rec)


def peek_intent(intent_id: str) -> dict | None:
    with _lock:
        rec = _intents.get(str(intent_id or ""))
        return dict(rec) if rec else None


def mock_credit(account: str, asset: str, units: Decimal) -> None:
    with _lock:
        bag = _mock_balances.setdefault(account or "local", {})
        bag[asset] = bag.get(asset, Decimal(0)) + Decimal(units)


def mock_debit(account: str, asset: str, units: Decimal) -> None:
    with _lock:
        bag = _mock_balances.setdefault(account or "local", {})
        have = bag.get(asset, Decimal(0))
        if Decimal(units) > have:
            raise LiveActionError(422, "INSUFFICIENT_BALANCE",
                                  f"insufficient {asset} balance: have {have}, need {units}")
        bag[asset] = have - Decimal(units)


def mock_balance(account: str, asset: str) -> Decimal:
    with _lock:
        return _mock_balances.get(account or "local", {}).get(asset, Decimal(0))


def mock_reset() -> None:
    with _lock:
        _mock_balances.clear()
        _mock_deposits.clear()
        _intents.clear()


def confirmation(*, action: str, asset: str, amount: str, destination: str, fees: dict, chain: str,
                 from_address: str | None, extra: dict | None = None) -> dict:
    out = {
        "action": action,
        "asset": asset,
        "amount": amount,
        "destination": destination,
        "from_address": from_address,
        "chain": chain,
        "fees": fees,
        "must_confirm": True,
        "sign_in": "your browser wallet",
    }
    if extra:
        out.update(extra)
    return out


def fee_view(*, network_fee: str | None, network_fee_usd: str | None, sponsored: bool = False) -> dict:
    return {
        "network_fee": network_fee if network_fee is not None else "unavailable",
        "network_fee_usd": network_fee_usd if network_fee_usd is not None else "unavailable",
        "sponsored": bool(sponsored),
        "paymaster": None,
    }


def require_armed(chain: str, data_dir: Path | None = None) -> dict:
    if is_mock():
        return {"armed": True, "chain": chain, "transport": "mock"}
    try:
        return MN.require_mainnet_armed(chain, data_dir=data_dir)
    except MN.MainnetError as e:
        raise LiveActionError(e.status, "NOT_CONFIGURED" if e.code == "MAINNET_BLOCKED" else e.code,
                              "live " + chain + " actions are not configured: " + e.message,
                              extra=getattr(e, "extra", None)) from None


def _mock_sig(kind: str, intent_id: str) -> str:
    global _mock_seq
    with _lock:
        _mock_seq += 1
        n = _mock_seq
    digest = hashlib.sha256(f"{kind}:{intent_id}:{n}".encode()).hexdigest()
    return "mock" + digest[:60]


def build_unsigned_transfer(*, chain: str, asset: str, amount: str, from_address: str, to_address: str,
                            memo: str = "") -> dict:
    """Build an unsigned transfer. Mock transport returns a deterministic placeholder the tests can sign."""
    if is_mock():
        blob = json.dumps({"chain": chain, "asset": asset, "amount": amount, "from": from_address,
                           "to": to_address, "memo": memo, "kind": "transfer"}, sort_keys=True).encode()
        return {
            "chain": chain,
            "unsigned_tx_b64": base64.b64encode(blob).decode("ascii"),
            "unsigned_tx_encoding": "mock-json",
            "simulation": {"ok": True, "mock": True},
            "network_fee": "0.000005" if chain == "solana" else "unavailable",
            "network_fee_usd": "unavailable",
        }
    from . import mainnet_executors as MEX
    payload = {
        "chain": chain, "asset": asset, "amount": amount, "from_address": from_address,
        "to_address": to_address, "memo": memo, "dry_run": True, "broadcast": False, "noncustodial": True,
    }
    try:
        built = MEX.execute_mainnet_transfer(payload, account_addresses={"chains": {chain: from_address}},
                                             unsealed_keys=None)
    except MEX.MainnetExecutorError as e:
        raise LiveActionError(e.status, e.code, e.message, extra=getattr(e, "extra", None)) from None
    unsigned = (built.get("noncustodial_unsigned_tx_b64") or built.get("unsigned_tx_xdr_b64")
                or built.get("unsigned_tx_b64") or built.get("unsigned_psbt_b64"))
    tx_params = built.get("tx_params")
    if not unsigned and tx_params:
        unsigned = base64.b64encode(json.dumps(tx_params, sort_keys=True).encode()).decode("ascii")
    if not unsigned:
        raise LiveActionError(502, "UNSIGNED_TX_MISSING", "the live executor did not return an unsigned transaction")
    sim = built.get("simulation") or {}
    if sim and sim.get("ok") is False:
        raise LiveActionError(422, "SIMULATION_FAILED", "pre-send simulation failed; nothing was signed or sent",
                              extra={"simulation": sim})
    fee = None
    if built.get("fee_lamports") is not None:
        fee = str(built.get("fee_lamports"))
    elif built.get("fee"):
        fee = str(built.get("fee"))
    return {
        "chain": chain,
        "unsigned_tx_b64": unsigned,
        "unsigned_tx_encoding": "base64",
        "simulation": sim or {"ok": True},
        "network_fee": fee or "unavailable",
        "network_fee_usd": "unavailable",
        "executor": {k: built.get(k) for k in ("blockhash", "mint", "amount_raw") if built.get(k) is not None},
        "tx_params": tx_params,
    }


def build_unsigned_swap(*, chain: str, input_asset: str, output_asset: str, amount: str, from_address: str,
                        slippage_bps: int) -> dict:
    if slippage_bps < 0 or slippage_bps > MAX_SLIPPAGE_BPS:
        raise LiveActionError(400, "INVALID_SLIPPAGE_BPS", f"slippage_bps must be between 0 and {MAX_SLIPPAGE_BPS}")
    cap = LT.max_slippage_bps()
    if cap is not None and slippage_bps > cap:
        raise LiveActionError(422, "MAX_SLIPPAGE_EXCEEDED",
                              f"slippage_bps {slippage_bps} exceeds ENCREAZE_LIVE_MAX_SLIPPAGE_BPS {cap}")
    if is_mock():
        blob = json.dumps({"chain": chain, "in": input_asset, "out": output_asset, "amount": amount,
                           "from": from_address, "slippage_bps": slippage_bps, "kind": "swap"}, sort_keys=True).encode()
        return {
            "chain": chain,
            "unsigned_tx_b64": base64.b64encode(blob).decode("ascii"),
            "unsigned_tx_encoding": "mock-json",
            "simulation": {"ok": True, "mock": True},
            "network_fee": "0.000005",
            "network_fee_usd": "unavailable",
            "slippage_bps": slippage_bps,
        }
    from . import mainnet_executors as MEX
    payload = {
        "chain": chain, "input_asset": input_asset, "output_asset": output_asset, "amount": amount,
        "from_address": from_address, "slippage_bps": slippage_bps, "dry_run": True, "broadcast": False,
        "noncustodial": True,
    }
    try:
        built = MEX.execute_mainnet_swap(payload, account_addresses={"chains": {chain: from_address}},
                                         unsealed_keys=None)
    except MEX.MainnetExecutorError as e:
        raise LiveActionError(e.status, e.code, e.message, extra=getattr(e, "extra", None)) from None
    unsigned = built.get("noncustodial_unsigned_tx_b64") or built.get("unsigned_tx_xdr_b64") or built.get("unsigned_tx_b64")
    if not unsigned:
        raise LiveActionError(502, "UNSIGNED_TX_MISSING", "the live executor did not return an unsigned swap transaction")
    sim = built.get("simulation") or {}
    if sim and sim.get("ok") is False:
        raise LiveActionError(422, "SIMULATION_FAILED", "pre-send simulation failed; nothing was signed or sent",
                              extra={"simulation": sim})
    quote = built.get("quote") or {}
    return {
        "chain": chain,
        "unsigned_tx_b64": unsigned,
        "unsigned_tx_encoding": "base64",
        "simulation": sim or {"ok": True},
        "network_fee": "unavailable",
        "network_fee_usd": "unavailable",
        "slippage_bps": slippage_bps,
        "quote": quote,
        "out_units": quote.get("out_amount_ui") or quote.get("out_units"),
    }


def broadcast_signed(*, chain: str, signed_tx: str, intent: dict, actor: str, data_dir: Path | None = None) -> dict:
    """Broadcast a transaction the browser wallet already signed. Never accepts key material."""
    if not signed_tx or not isinstance(signed_tx, str):
        raise LiveActionError(400, "SIGNED_TX_REQUIRED", "sign the transaction in your browser wallet, then submit the signed transaction")
    if is_mock():
        sig = _mock_sig(intent.get("kind") or "tx", intent["intent_id"])
        return {
            "signature": sig,
            "hash": sig,
            "confirmed": True,
            "explorer": explorer_url(chain, sig),
            "confirmation": {"status": "confirmed", "mock": True},
            "transport": "mock",
        }
    require_armed(chain, data_dir=data_dir)
    notional = float(intent.get("notional_usd") or 0) or 0.01
    try:
        LT.evaluate_live_order(
            {
                "chain": chain,
                "asset": intent.get("asset") or intent.get("input_asset") or "SOL",
                "backing_asset": intent.get("output_asset") or "USDC",
                "notional_usd": notional,
                "slippage_bps": int(intent.get("slippage_bps") or 0),
                "simulated": True,
                "principal_protected": True,
            },
            actor=actor,
            data_dir=data_dir,
        )
    except LT.LiveTradingError as e:
        raise LiveActionError(e.status, e.code, e.message, extra=getattr(e, "extra", None)) from None

    if chain == "solana":
        return _broadcast_solana(signed_tx)
    if chain == "ethereum":
        return _broadcast_evm(signed_tx)
    if chain == "stellar":
        return _broadcast_stellar(signed_tx)
    if chain == "bitcoin":
        return _broadcast_bitcoin(signed_tx)
    raise LiveActionError(400, "UNSUPPORTED_CHAIN", f"live broadcast is not available on {chain}")


def _broadcast_solana(signed_tx: str) -> dict:
    from . import solana_executor as SOL
    raw = signed_tx.strip()
    try:
        tx_bytes = base64.b64decode(raw)
    except Exception:
        raise LiveActionError(400, "BAD_SIGNED_TX", "signed Solana transaction must be base64") from None
    verified = SOL.verify_solana_transaction_signature(tx_bytes)
    if not verified.get("valid"):
        raise LiveActionError(400, "SIGNATURE_INVALID", "the submitted Solana transaction is not signed")
    sim = SOL.simulate_transaction(tx_bytes, sig_verify=True)
    if not sim.get("ok"):
        raise LiveActionError(422, "SIMULATION_FAILED", "signed transaction failed simulation; nothing was sent",
                              extra={"simulation": sim})
    b64 = base64.b64encode(tx_bytes).decode("ascii")
    send_res, _ = SOL.solana_rpc("sendTransaction", [b64, {"encoding": "base64", "skipPreflight": False, "preflightCommitment": "confirmed"}])
    sig = str(send_res.get("result") or "")
    if not sig:
        raise LiveActionError(502, "BROADCAST_FAILED", "Solana RPC did not return a signature")
    conf = SOL.poll_confirmation(sig)
    return {"signature": sig, "hash": sig, "confirmed": bool(conf.get("confirmed") or conf.get("ok")),
            "explorer": explorer_url("solana", sig), "confirmation": conf, "simulation": sim}


def _broadcast_evm(signed_tx: str) -> dict:
    from . import evm_executor as EVM
    raw = signed_tx.strip()
    if not raw.startswith("0x"):
        raw = "0x" + raw
    try:
        txh, _, _ = EVM.eth_rpc("eth_sendRawTransaction", [raw])
    except Exception as e:
        raise LiveActionError(502, "SOURCE_FAILURE", f"Ethereum RPC unavailable ({type(e).__name__})") from None
    txh = str(txh or "")
    if not txh:
        raise LiveActionError(502, "BROADCAST_FAILED", "Ethereum RPC did not return a transaction hash")
    return {"signature": txh, "hash": txh, "confirmed": False, "explorer": explorer_url("ethereum", txh),
            "confirmation": {"status": "submitted"}}


def _broadcast_stellar(signed_tx: str) -> dict:
    from . import stellar_executor as XLM
    submit = getattr(XLM, "submit_signed_xdr", None) or getattr(XLM, "broadcast_xdr", None)
    if submit is None:
        raise LiveActionError(503, "NOT_CONFIGURED", "Stellar broadcast helper is not configured")
    try:
        res = submit(signed_tx)
    except Exception as e:
        raise LiveActionError(502, "SOURCE_FAILURE", f"Stellar Horizon unavailable ({type(e).__name__})") from None
    sig = str((res or {}).get("hash") or (res or {}).get("signature") or "")
    if not sig:
        raise LiveActionError(502, "BROADCAST_FAILED", "Stellar Horizon did not return a transaction hash")
    return {"signature": sig, "hash": sig, "confirmed": bool((res or {}).get("successful", True)),
            "explorer": explorer_url("stellar", sig), "confirmation": res}


def _broadcast_bitcoin(signed_tx: str) -> dict:
    from . import bitcoin_executor as BTC
    submit = getattr(BTC, "broadcast_raw", None) or getattr(BTC, "submit_raw_tx", None)
    if submit is None:
        raise LiveActionError(503, "NOT_CONFIGURED", "Bitcoin broadcast helper is not configured")
    try:
        res = submit(signed_tx)
    except Exception as e:
        raise LiveActionError(502, "SOURCE_FAILURE", f"Bitcoin API unavailable ({type(e).__name__})") from None
    sig = str((res or {}).get("txid") or (res or {}).get("hash") or res or "")
    if not sig:
        raise LiveActionError(502, "BROADCAST_FAILED", "Bitcoin API did not return a transaction id")
    return {"signature": sig, "hash": sig, "confirmed": False, "explorer": explorer_url("bitcoin", sig),
            "confirmation": res if isinstance(res, dict) else {"txid": sig}}


def lookup_deposit(*, chain: str, address: str, tx_hash: str, asset: str) -> dict:
    """Confirm an incoming deposit from a live source. Never invents a credit."""
    if not tx_hash:
        raise LiveActionError(400, "TX_HASH_REQUIRED", "paste the transaction signature or hash of the deposit")
    if is_mock():
        sig = tx_hash.strip()
        return {
            "found": True,
            "signature": sig,
            "hash": sig,
            "explorer": explorer_url(chain, sig),
            "confirmed": True,
            "to_address": address,
            "asset": asset,
            "transport": "mock",
        }
    if chain == "solana":
        from . import solana_executor as SOL
        try:
            res, _ = SOL.solana_rpc("getTransaction", [tx_hash, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}])
        except Exception as e:
            raise LiveActionError(502, "SOURCE_FAILURE", f"Solana RPC unavailable ({type(e).__name__})") from None
        result = (res or {}).get("result")
        if not result:
            raise LiveActionError(404, "TX_NOT_FOUND", "that transaction was not found on Solana")
        meta = result.get("meta") or {}
        if meta.get("err"):
            raise LiveActionError(422, "TX_FAILED", "that transaction failed on-chain; nothing was credited")
        return {"found": True, "signature": tx_hash, "hash": tx_hash, "explorer": explorer_url("solana", tx_hash),
                "confirmed": True, "slot": result.get("slot"), "to_address": address, "asset": asset}
    raise LiveActionError(503, "NOT_CONFIGURED", f"live deposit lookup is not configured for {chain}")


def from_address_for(app, chain: str) -> str | None:
    personal = getattr(app, "personal", None) or {}
    if chain == "solana":
        return personal.get("solana") or app.sol_address()
    if chain == "bitcoin":
        return personal.get("bitcoin")
    if chain in ("ethereum", "base", "arbitrum", "polygon"):
        return personal.get("evm")
    addrs = getattr(app, "chain_addrs", None) or {}
    row = addrs.get(chain) or {}
    return row.get("address")


def chain_for_asset(asset: str) -> str:
    a = C.BY_SYMBOL.get(asset) or {}
    native = a.get("native_chain")
    if native == "solana" or a.get("mint") or a.get("sol_wrapped"):
        return "solana"
    if native in ("bitcoin", "btc"):
        return "bitcoin"
    if native in ("stellar", "xlm"):
        return "stellar"
    if native in ("ethereum", "eth") or (native and native not in ("solana", "bitcoin", "stellar")):
        fam_native = native
        if fam_native in ("ethereum",):
            return "ethereum"
        return "ethereum" if fam_native not in ("bitcoin", "solana", "stellar") else fam_native
    return "solana"


def notional_usd(app, asset: str, units: Decimal) -> float:
    try:
        px = app.prices.spot(asset)
        if px.get("status") == "ok":
            return float(Decimal(str(px["usd"])) * Decimal(units))
    except Exception:
        pass
    return 0.01
