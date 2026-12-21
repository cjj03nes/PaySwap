"""t222u: frictionless onboarding helpers + PAPER ghostSign.

Read-only browse (no login): supported assets with LIVE prices (failed feeds say unavailable; nothing is filled in), the principal protection explanation,
the paper contracts, the sign-in options and the API endpoint list. None of it contains account data.

ghostSign(amount, function, signature) -- owner's words: "users sign / approve transactions when they can to override gas fees".
Assumption (documented): in PAPER mode there is no gas fee, no paymaster and no account abstraction, so ghostSign is modelled as an off-chain APPROVAL RECORD on the
account's own paper ledger (ghostsign-paper.jsonl): amount, function name and a 'signature' field. The signature field is a SHA-256 digest of the approval record
(a paper reference), NOT a private-key signature; it uses no key material and the user never pastes one (a supplied signature is refused and not stored).
Like ghostTransfer (pdvadsm/private/ghost_ledger.py) it is an off-chain record only: it moves no funds, builds / signs / broadcasts nothing, and does not
change any balance. Network fee in paper mode = $0.00 because nothing is broadcast; no gas sponsorship exists and none is claimed."""
from __future__ import annotations

import hashlib
import json
import secrets
import threading
from datetime import datetime, timezone

from . import config as C
from . import paper_contracts as PC

GAS_MODEL = {"network_fee_usd": "0.00", "sponsored": False, "paymaster": None, "account_abstraction": "not implemented",
             "why": "paper mode: nothing is built, signed or broadcast, so there is no network (gas) fee to pay or to sponsor. "
                    "No paymaster, relayer or gas sponsorship exists on this site and none is claimed."}

# function name -> plain label (the dashboard actions a user can approve)
GHOSTSIGN_FUNCTIONS = {
    "send": "Send (paper withdrawal)", "swap": "Swap / buy / sell", "receive": "Record deposit", "farm_deposit": "Farm deposit", "stake_deposit": "Stake deposit",
    "protection_enable": "Enable principal protection", "optimizer_deposit": "Optimizer deposit", "optimizer_use": "Optimizer use of funds",
    "interop_route": "Deposit routing", "contract_preview": "Paper contract transfer preview",
    "cross_chain_swap": "Cross-chain swap (via USDC)",
}
SIGNATURE_KIND = "paper digest: SHA-256 of the approval record (not a cryptographic signature; no key material)"
MAX_APPROVALS = 2000          # per account; keeps one account from growing its ledger without bound


def sign_in_options() -> list:
    """Sign-in methods for visitors: email + password is the only one available; social and wallet sign-in are shown as not available (no provider)."""
    return [
        {"method": "email_password", "label": "Email + password", "available": True},
        {"method": "google", "label": "Continue with Google", "available": False, "reason": "not available: no Google sign-in provider is configured on this server"},
        {"method": "apple", "label": "Continue with Apple", "available": False, "reason": "not available: no Apple sign-in provider is configured on this server"},
        {"method": "wallet_sign_in", "label": "Sign in with a wallet", "available": False,
         "reason": "not available: wallet sign-in (message signing) is not implemented; after logging in you can connect a wallet's public address"},
    ]


def protection_explainer() -> dict:
    """Plain-language principal protection explanation from the real token / API config (fee, backings, steps). No account data."""
    TC = C.TC
    return {"what": "Principal protection keeps the amount you put in (your principal) backed by tokenized treasury / cash assets, with reserves that cover backing price drops.",
            "fee_usd": str(TC.PROTECTION_FEE_USD), "fee_rule": "paid once per account; the fee goes to the principal protection reserves",
            "backings": list(C.AC.BACKINGS), "automatic_backings": list(C.AC.DEFAULT_BACKINGS),
            "steps": ["Create an account (email + password).", "Record a paper deposit or connect a wallet's public address.",
                      "Enable principal protection once ($" + str(TC.PROTECTION_FEE_USD) + ", paper).", "Buy $pBOT or open a farm / stake position with principal-protection backing."],
            "paper": "Everything is a paper record: nothing is signed, sent or deployed and $pBOT is not launched."}


def wallet_states() -> list:
    """The four intentional wallet states the dashboard shows (disconnected, connecting, connected, wrong network)."""
    return [{"state": "disconnected", "means": "no public address saved for this chain"},
            {"state": "connecting", "means": "waiting for your browser wallet or for the address check"},
            {"state": "connected", "means": "a public address is saved; its on-chain balance is read live"},
            {"state": "wrong_network", "means": "the address you entered is not a valid address for the chain you picked; nothing was saved"}]


def public_endpoints() -> list:
    """The Prediction Market Optimizer API route list (method, path, scope), read from pbot_api.server.routes without a service."""
    from pbot_api.server import routes

    class _Any:
        def __getattr__(self, n):
            return None
    return [{"method": m, "path": p, "scope": sc or "none"} for m, p, sc, _, _ in routes(_Any())]


class GhostSign:
    """Per-account PAPER approvals (see module doc). Never moves funds, never touches a balance, never handles key material."""

    def __init__(self):
        self._lock = threading.Lock()

    @staticmethod
    def _ledger(app):
        from pbot.ledger import Ledger
        return Ledger(app.dir / "ghostsign-paper.jsonl")

    def approvals(self, app) -> dict:
        """This account's last 50 paper approvals (newest first), the count and the ledger hash-chain check."""
        led = self._ledger(app)
        recs = [r for r in led.records() if r.get("event") == "GHOSTSIGN_APPROVAL"]
        return {"approvals": recs[-50:][::-1], "count": len(recs), "chain_ok": led.verify_chain(), "gas": GAS_MODEL, "signature_kind": SIGNATURE_KIND,
                "functions": GHOSTSIGN_FUNCTIONS, "mode": C.MODE}

    def approve(self, app, body: dict) -> dict:
        """Record one PAPER approval (or preview it with dry_run). Refuses a supplied signature, unknown functions, bad amounts and secret-looking notes."""
        from .core import SiteError, dec, free_text, norm_sym
        if body.get("signature") not in (None, ""):
            raise SiteError(400, "SIGNATURE_NOT_ACCEPTED", "ENCREAZE makes the paper approval reference itself. Never paste a signature, private key or seed phrase; "
                                                            "nothing you typed was stored.")
        fn = str(body.get("function") or "")
        if fn not in GHOSTSIGN_FUNCTIONS:
            raise SiteError(400, "UNKNOWN_FUNCTION", "function must be one of: " + ", ".join(GHOSTSIGN_FUNCTIONS))
        amount = dec(body.get("amount"), "amount")
        asset = norm_sym(body.get("asset")) if body.get("asset") not in (None, "") else None
        if asset is not None and asset not in C.BY_SYMBOL:
            raise SiteError(400, "UNKNOWN_ASSET", "asset is not a supported asset")
        note = free_text(body.get("note"), 120, "note")
        amt = format(amount.normalize(), "f")
        rec = {"function": fn, "function_label": GHOSTSIGN_FUNCTIONS[fn], "amount": amt, "asset": asset, "account": app.account}
        if body.get("dry_run"):
            return {"recorded": False, "dry_run": True, **rec, "gas": GAS_MODEL, "signature_kind": SIGNATURE_KIND, "moves_funds": False, "sent": False, "signed": False,
                    "mode": C.MODE}
        with self._lock:
            led = self._ledger(app)
            n = sum(1 for r in led.records() if r.get("event") == "GHOSTSIGN_APPROVAL")
            if n >= MAX_APPROVALS:
                raise SiteError(429, "TOO_MANY_APPROVALS", f"this account already has {MAX_APPROVALS} paper approvals")
            nonce = secrets.token_hex(8)
            ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
            digest = hashlib.sha256(json.dumps({**rec, "nonce": nonce, "ts": ts}, sort_keys=True).encode()).hexdigest()
            r = led.append("GHOSTSIGN_APPROVAL", **rec, note=note, nonce=nonce, approved_at=ts, signature="ghostsign-paper-v1:" + digest,
                           signature_kind=SIGNATURE_KIND, network_fee_usd=GAS_MODEL["network_fee_usd"], sponsored=False, moves_funds=False, sent=False, signed=False,
                           relation="off-chain paper approval record (same idea as ghostTransfer: an internal record, never an on-chain transfer)")
        return {"recorded": True, "status": "confirmed (paper recorded)", "seq": r["seq"], **rec, "signature": r["signature"], "signature_kind": SIGNATURE_KIND,
                "gas": GAS_MODEL, "moves_funds": False, "sent": False, "signed": False, "mode": C.MODE}


    def record_internal(self, app, fn: str, amount: str, asset_label: str, ref: dict) -> dict:
        """t236u: the paper approval written together with a cross-chain swap (the asset label may be a 'SYM@chain' position key).
        Same record as approve(): a SHA-256 digest reference, no key material, moves no funds."""
        rec = {"function": fn, "function_label": GHOSTSIGN_FUNCTIONS[fn], "amount": amount, "asset": asset_label, "account": app.account}
        with self._lock:
            led = self._ledger(app)
            nonce = secrets.token_hex(8)
            ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
            digest = hashlib.sha256(json.dumps({**rec, "ref": ref, "nonce": nonce, "ts": ts}, sort_keys=True).encode()).hexdigest()
            r = led.append("GHOSTSIGN_APPROVAL", **rec, ref=ref, note="", nonce=nonce, approved_at=ts, signature="ghostsign-paper-v1:" + digest,
                           signature_kind=SIGNATURE_KIND, network_fee_usd=GAS_MODEL["network_fee_usd"], sponsored=False, moves_funds=False, sent=False, signed=False,
                           relation="off-chain paper approval recorded with a cross-chain swap")
        return {"seq": r["seq"], "signature": r["signature"], "signature_kind": SIGNATURE_KIND, "moves_funds": False}


GHOST = GhostSign()


class GhostTransfer:
    """t236u: PAPER ghostTransfer for cross-chain swaps. Each swap leg is written as an internal off-chain transfer record (ghosttransfer-paper.jsonl),
    left 'pending net settlement'. The net view sums what would cross each chain in one batch, which is how batching cuts fees. In PAPER mode no batch
    is ever settled: nothing is built, signed or broadcast and no funds move. (Same idea as pdvadsm/private/ghost_ledger.py, which is referenced by
    name only; it is not imported because it needs signing keys.)"""

    def __init__(self):
        self._lock = threading.Lock()

    @staticmethod
    def _ledger(app):
        from pbot.ledger import Ledger
        return Ledger(app.dir / "ghosttransfer-paper.jsonl")

    def record(self, app, legs: list, ref: dict) -> dict:
        """Write one internal record per leg [(from_key, from_units, to_key, to_units)]. Returns the seqs. Balances are NOT changed here."""
        with self._lock:
            led = self._ledger(app)
            seqs = [led.append("GHOST_TRANSFER", from_key=a, from_units=au, to_key=b, to_units=bu, ref=ref, settlement="pending net batch (paper: never settled)",
                               network_fee_usd="0.00", built=False, signed=False, broadcast=False, moves_funds=False)["seq"] for a, au, b, bu in legs]
        return {"seqs": seqs, "settlement": "pending net batch (paper: never settled)", "moves_funds": False, "broadcast": False}

    def net(self, app) -> dict:
        """Net amount per position key over all pending paper ghostTransfer records (what one settlement batch would move), plus the chain check."""
        from decimal import Decimal
        led = self._ledger(app)
        recs = [r for r in led.records() if r.get("event") == "GHOST_TRANSFER"]
        net: dict = {}
        for r in recs:
            net[r["from_key"]] = net.get(r["from_key"], Decimal(0)) - Decimal(r["from_units"])
            net[r["to_key"]] = net.get(r["to_key"], Decimal(0)) + Decimal(r["to_units"])
        rows = [{"key": k, "net_units": format(v.normalize(), "f")} for k, v in sorted(net.items()) if v]
        return {"records": len(recs), "net": rows, "batches_settled": 0, "chain_ok": led.verify_chain(), "gas": GAS_MODEL,
                "note": "paper: each swap leg is an internal record; a real batch would settle only the net amounts. No batch is settled here.", "mode": C.MODE}


GHOST_TRANSFER = GhostTransfer()
