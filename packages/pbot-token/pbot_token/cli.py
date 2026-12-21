"""CLI for the paper $pBOT model. Plans are printed; nothing is written unless --record is given (and even then only to this package's own paper ledger)."""
from __future__ import annotations

import argparse
import json
import sys

from . import config as C
from .engine import Token, TokenError, sdump


def out(x):
    print(json.dumps(sdump(x), indent=2, sort_keys=True, default=str))


def build():
    p = argparse.ArgumentParser(prog="pbot-token", description="PAPER model of $pBOT (Prediction Market Optimizer). Not launched; no wallet, key or on-chain action.")
    p.add_argument("--ledger", help="paper ledger path (default ledger/pbot-token-paper.jsonl)")
    sub = p.add_subparsers(dest="cmd", required=True)

    def rec(s):
        s.add_argument("--record", action="store_true", help="append to the paper ledger (default: print the plan only)")
        return s

    sub.add_parser("info", help="token definition, features, launch status")
    rec(sub.add_parser("init", help="write the TOKEN_DEFINED record"))
    s = rec(sub.add_parser("price", help="show the $pBOT price in force (default: owner's $5 starting price, t192u), or change it with --set (scenario input; not a market price)"))
    s.add_argument("--set", type=str, dest="price_usd", help="price in USD per pBOT")
    s.add_argument("--label", default="")
    s = rec(sub.add_parser("buy", help="pay SOL/USDC, receive pBOT units at the price in force (start $5; USD claim only in a pre-t192u ledger with no price); money funds the paper bet pool"))
    s.add_argument("--holder", default="paper-holder-1")
    s.add_argument("--pay", required=True, choices=["SOL", "USDC", "sol", "usdc"])
    s.add_argument("--amount", required=True)
    s.add_argument("--backing", choices=["usyc", "usdy"])
    s.add_argument("--unprotected", action="store_true")
    rec(sub.add_parser("convert-claims", help="turn USD claims into pBOT units at the current price rule"))
    s = rec(sub.add_parser("sell", help="return pBOT (or another lot's asset) and settle under the principal protection rules"))
    s.add_argument("--lot", required=True)
    s.add_argument("--units", default="all")
    s = rec(sub.add_parser("swap", help="swap a lot to another asset (increase / decrease rules)"))
    s.add_argument("--lot", required=True)
    s.add_argument("--to", required=True)
    s.add_argument("--units", default="all")
    s.add_argument("--backing", choices=["usyc", "usdy"])
    s = rec(sub.add_parser("earn-farm", help="credit farm interest ($pBOT farmer share) from the DeFi paper ledger (read-only)"))
    s.add_argument("--defi-ledger", help="default: ../pbot-optimizer/ledger/defi-paper.jsonl")
    s.add_argument("--holder")
    s = rec(sub.add_parser("accrue", help="interest while stored: 25% SOL address / 25% USDC address / 50% reserves"))
    s.add_argument("--lot", required=True)
    s.add_argument("--amount-usd")
    s.add_argument("--label", default="")
    s = rec(sub.add_parser("winnings", help="25% SOL / 50% pBOT holders / 25% USDC desk split of net realised profit"))
    s.add_argument("--profit-usd")
    s.add_argument("--from-optimizer-ledger", action="store_true")
    s.add_argument("--kalshi-ledger")
    s = rec(sub.add_parser("enable-protection", help="enable principal protection for a holder: $20 once per holder -> principal protection reserves; their funds are ring-fenced (t193u)"))
    s.add_argument("--holder", required=True)
    s.add_argument("--pay", default="USDC", choices=["USDC", "SOL", "usdc", "sol"], help="fee paid in USDC (par) or SOL (valued at a real SOL price)")
    s.add_argument("--backing", choices=["usyc", "usdy"], help="backing for lots that get protected retroactively")
    s = sub.add_parser("protection-status", help="is protection enabled, what is held vs still in the bet pool, which lots carry price risk")
    s.add_argument("--holder")
    s = rec(sub.add_parser("use-funds", help="request to use a holder's funds for bet/trade/gamble/other: REFUSED for protected holders (a refusal is recorded with --record)"))
    s.add_argument("--holder", required=True)
    s.add_argument("--amount-usd", required=True)
    s.add_argument("--purpose", required=True, choices=list(C.USE_PURPOSES))
    s = rec(sub.add_parser("exit", help="protected exit/withdrawal: sell the holder's protected lot(s) under the t185u rules (principal back, reserves cover a short backing)"))
    s.add_argument("--holder", required=True)
    s.add_argument("--lot")
    s.add_argument("--units", default="all")
    s.add_argument("--accept-capped-gain", action="store_true", help="if the bet pool cannot pay the gain above the held custody, exit anyway with held + available pool cash (unpaid gain recorded)")
    sub.add_parser("market-cap", help="market cap in mSOL (needs a price rule)")
    sub.add_parser("status", help="supply, pool, reserves, lots")
    sub.add_parser("verify", help="check the ledger hash chain")
    return p


def main(argv=None) -> int:
    a = build().parse_args(argv)
    t = Token(a.ledger)
    try:
        if a.cmd == "info":
            out({"name": C.NAME, "symbol": C.SYMBOL, "max_supply": C.MAX_SUPPLY, "decimals": f"{C.DECIMALS} ({C.DECIMALS_NOTE})",
                 "starting_price_usd": f"{C.STARTING_PRICE_USD} ({C.STARTING_PRICE_LABEL}; paper price, not a market price: $pBOT is not launched)",
                 "price_in_force": (lambda pr: {"price_usd": str(pr["price_usd"]), "label": pr["label"]} if pr else "none (pre-t192u ledger)")(t.summary()["price_rule"]),
                 "form": "CUSTOM SOLANA TOKEN (owner decision t191u), not a pump.fun launch", "features": ["buy", "sell", "earn from farm", "swap", C.PLACEHOLDER_SLOT + " (unnamed slot: placeholder)"],
                 "enable_principal_protection": f"t193u: $" + str(C.PROTECTION_FEE_USD) + " once per holder -> principal protection reserves; the holder's funds are held (ring-fenced), never used for trading/gambling/betting. Contract source: contracts/ (not deployed)",
                 "status": "PAPER MODEL ONLY: no mint, no deploy, no wallet or key"})
            return 0
        if a.cmd == "market-cap":
            out(t.market_cap()); return 0
        if a.cmd == "status":
            out(t.summary()); return 0
        if a.cmd == "verify":
            ok = t.ledger.verify_chain(); out({"chain_ok": ok}); return 0 if ok else 1
        if a.cmd == "protection-status":
            out(t.protection_status(a.holder)); return 0
        if a.cmd == "exit":
            ids = t.exit_lots(a.holder, a.lot)
            res = []
            for lid in ids:
                pl = t.plan_exit_lot(lid, a.units, a.accept_capped_gain)
                r_ = t.commit(pl) if a.record else None
                res.append({"event": pl["event"], "recorded": bool(a.record), "seq": r_["seq"] if r_ else None, **pl["fields"]})
            out(res if len(res) > 1 else res[0]); return 0
        if a.cmd == "use-funds":
            pl = t.plan_use_funds(a.holder, a.amount_usd, a.purpose)
            rec_ = t.commit(pl) if a.record else None
            out({"event": pl["event"], "recorded": bool(a.record), "seq": rec_["seq"] if rec_ else None, **pl["fields"]})
            if pl["fields"].get("refused"):
                print("REFUSED: protected holder's funds are not used for trading/gambling/betting", file=sys.stderr)
                return 3
            return 0
        if a.cmd == "earn-farm":
            plans, info = t.plan_farm_credits(a.defi_ledger, a.holder)
            written = []
            if a.record:
                written = [t.commit(p)["seq"] for p in plans]
            out({"info": info, "plans": [p["fields"] for p in plans], "recorded_seqs": written, "recorded": bool(a.record)})
            return 0
        if a.cmd == "init":
            plan = t.plan_init()
        elif a.cmd == "price":
            if not a.price_usd:
                out(t.summary()["price_rule"] or "no price rule"); return 0
            plan = t.plan_price_set(a.price_usd, a.label)
        elif a.cmd == "enable-protection":
            plan = t.plan_enable_protection(a.holder, a.pay, a.backing)
        elif a.cmd == "buy":
            plan = t.plan_buy(a.holder, a.pay, a.amount, a.backing, not a.unprotected)
        elif a.cmd == "convert-claims":
            plan = t.plan_convert_claims()
        elif a.cmd == "sell":
            plan = t.plan_sell(a.lot, a.units)
        elif a.cmd == "swap":
            plan = t.plan_swap(a.lot, a.to, a.units, a.backing)
        elif a.cmd == "accrue":
            plan = t.plan_accrue(a.lot, a.amount_usd, a.label)
        elif a.cmd == "winnings":
            plan = t.plan_winnings(a.profit_usd, a.from_optimizer_ledger, a.kalshi_ledger)
        else:
            return 2
        rec_ = t.commit(plan) if a.record else None
        out({"event": plan["event"], "recorded": bool(a.record), "seq": rec_["seq"] if rec_ else None, **plan["fields"]})
        return 0
    except TokenError as e:
        print(f"REFUSED / SOURCE FAILURE: {e}", file=sys.stderr)
        return 3
