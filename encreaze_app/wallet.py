"""The site's own PAPER wallet ledger (hash-chained JSONL, reusing pbot.ledger.Ledger read-only). Balances are rebuilt by replay.
Nothing is ever received, sent, or swapped on-chain: every record says sent=false / onchain=false."""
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
        self.address = address or C.RECEIVE_ADDRESS     # t208u: a logged-in account's own personal Solana address (legacy single-app: the site address)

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
            raise WalletError(f"insufficient paper {asset} balance: have {fmt(have)}, need {fmt(units)} (nothing recorded)")

    def receive(self, asset: str, units: Decimal, note: str, to_address: str | None = None) -> dict:
        return self.ledger.append("WALLET_RECEIVE", asset=asset, units=fmt(units), to_address=to_address or self.address, note=note or "", onchain=False,
                                  basis="paper receipt entered by the dashboard user; nothing was received on-chain and no chain balance was read")

    def send(self, asset: str, units: Decimal, to: str, memo: str = "") -> dict:
        self.require(asset, units)
        return self.ledger.append("WALLET_SEND", asset=asset, units=fmt(units), from_address=self.address, to_address=to, memo=memo, sent=False, signed=False,
                                  note="paper transfer record only: no transaction was built, signed or sent")

    def swap(self, in_asset: str, in_units: Decimal, out_asset: str, out_units: Decimal, quote: dict) -> dict:
        self.require(in_asset, in_units)
        return self.ledger.append("WALLET_SWAP", in_asset=in_asset, in_units=fmt(in_units), out_asset=out_asset, out_units=fmt(out_units), quote=quote, sent=False,
                                  note="paper swap at a real quote: nothing was swapped on-chain")

    def debit(self, asset: str, units: Decimal, reason: str, ref: dict) -> dict:
        self.require(asset, units)
        return self.ledger.append("WALLET_DEBIT", asset=asset, units=fmt(units), reason=reason, ref=ref, sent=False)

    def credit(self, asset: str, units: Decimal, reason: str, ref: dict) -> dict:
        return self.ledger.append("WALLET_CREDIT", asset=asset, units=fmt(units), reason=reason, ref=ref, sent=False)
