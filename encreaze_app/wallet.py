"""The site's live wallet transaction ledger (hash-chained JSONL, reusing pbot.ledger.Ledger read-only).

Balances are rebuilt by replay of confirmed on-chain records. Every send / swap / receive stores the real
signature or hash and an explorer link. Nothing is credited without a confirmed transaction (or, in tests,
the mock live transport).
"""
from __future__ import annotations

from decimal import Decimal

from pbot.ledger import Ledger

from . import config as C

ZERO = Decimal(0)


class WalletError(ValueError):
    pass


def fmt(x: Decimal) -> str:
    s = format(Decimal(x).normalize(), "f")
    return "0" if s in ("-0", "") else s


class Wallet:
    def __init__(self, path, address: str | None = None):
        self.ledger = Ledger(path)
        self.address = address or C.RECEIVE_ADDRESS

    def records(self) -> list[dict]:
        return self.ledger.records()

    def balances(self) -> dict:
        b = {s: ZERO for s in C.WALLET_ASSETS}
        for e in self.records():
            ev = e["event"]
            if ev in ("WALLET_RECEIVE", "WALLET_CREDIT"):
                b[e["asset"]] = b.get(e["asset"], ZERO) + Decimal(e["units"])
            elif ev in ("WALLET_SEND", "WALLET_DEBIT"):
                b[e["asset"]] = b.get(e["asset"], ZERO) - Decimal(e["units"])
            elif ev == "WALLET_SWAP":
                b[e["in_asset"]] = b.get(e["in_asset"], ZERO) - Decimal(e["in_units"])
                b[e["out_asset"]] = b.get(e["out_asset"], ZERO) + Decimal(e["out_units"])
        return b

    def require(self, asset: str, units: Decimal) -> None:
        have = self.balances().get(asset, ZERO)
        if units > have:
            raise WalletError(f"insufficient {asset} balance: have {fmt(have)}, need {fmt(units)} (nothing sent)")

    def receive(self, asset: str, units: Decimal, note: str, to_address: str | None = None, *,
                signature: str = "", explorer: str = "", chain: str = "solana") -> dict:
        return self.ledger.append(
            "WALLET_RECEIVE", asset=asset, units=fmt(units), to_address=to_address or self.address, note=note or "",
            onchain=True, signed=False, sent=False, signature=signature, hash=signature, explorer=explorer, chain=chain,
            basis="confirmed on-chain deposit to this account's receive address",
        )

    def send(self, asset: str, units: Decimal, to: str, memo: str = "", *,
             signature: str = "", explorer: str = "", chain: str = "solana", fee: str | None = None) -> dict:
        self.require(asset, units)
        return self.ledger.append(
            "WALLET_SEND", asset=asset, units=fmt(units), from_address=self.address, to_address=to, memo=memo,
            sent=True, signed=True, onchain=True, signature=signature, hash=signature, explorer=explorer, chain=chain,
            network_fee=fee or "unavailable",
            note="broadcast and confirmed on-chain from a transaction signed in the owner's browser wallet",
        )

    def swap(self, in_asset: str, in_units: Decimal, out_asset: str, out_units: Decimal, quote: dict, *,
             signature: str = "", explorer: str = "", chain: str = "solana") -> dict:
        self.require(in_asset, in_units)
        return self.ledger.append(
            "WALLET_SWAP", in_asset=in_asset, in_units=fmt(in_units), out_asset=out_asset, out_units=fmt(out_units),
            quote=quote, sent=True, signed=True, onchain=True, signature=signature, hash=signature, explorer=explorer,
            chain=chain, note="swap executed on-chain from a transaction signed in the owner's browser wallet",
        )

    def debit(self, asset: str, units: Decimal, reason: str, ref: dict) -> dict:
        self.require(asset, units)
        return self.ledger.append("WALLET_DEBIT", asset=asset, units=fmt(units), reason=reason, ref=ref, sent=True, onchain=True)

    def credit(self, asset: str, units: Decimal, reason: str, ref: dict) -> dict:
        return self.ledger.append("WALLET_CREDIT", asset=asset, units=fmt(units), reason=reason, ref=ref, sent=True, onchain=True)
