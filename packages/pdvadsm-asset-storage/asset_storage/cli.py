"""CLI: python -m asset_storage <command>   (run from the pdvadsm-asset-storage project folder)

  store <asset> <quantity> (--price-usd P | --coingecko-id ID) [--account A --wallet W --msg-sender M]
  balance <asset>          regular view, Treasury-backed view, account/wallet/msg.sender views, principal floor
  switch-backing <asset> --to default|fallback
  price-update <asset> (--price-usd P | --coingecko-id ID) [--threshold-bps N] [--sell-fraction-bps N]
                           on ANY price move (up or down): sell/recirculate pr_$asset, keep the off-chain backing separate,
                           record the dual values and the arbitrage spread
  list | status | reconcile | ledger [--verify] | prices | tokens | verify-tokens
  availability <TOKEN> --set up|down [--reason TEXT]   (operator flag, e.g. issuer pause / entitlement revoked)
  interest <asset> [--amount-usd X] [--label TEXT]     allocate interest while stored: 25% SOL addr, 25% USDC addr, 50% reserves
  protect-backing <asset>                              reserves top up backing if USYC/USDY fell below its store-time value
  reserves                                             reserve swap pairs, balances, purposes
  reserve-liquidity --usdc-usdy X --usdy Y --usdc-usyc Z --usyc W   (paper, explicit amounts)
  reserve-interest --amount-usd X [--label TEXT]       allocate reserve interest 25/25/50
  --no-quotes                                          do not call Jupiter; conversions are recorded as "not quoted"   (operator flag, e.g. issuer pause / entitlement revoked)

Ledger path: $ASSET_STORAGE_LEDGER or ./var/ledger.jsonl. Test/bookkeeping only: no keys, no signing, no mainnet writes.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .ledger import LedgerError
from .model import Storage, StorageError
from .prices import LivePriceProvider, PriceUnavailable
from .registry import load_registry

DEFAULT_LEDGER = Path(__file__).resolve().parents[1] / "var" / "ledger.jsonl"


def _out(obj):
    print(json.dumps(obj, indent=2, ensure_ascii=False, default=str))


def build(argv=None):
    p = argparse.ArgumentParser(prog="asset_storage", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--no-quotes", action="store_true")
    p.add_argument("--ledger", default=os.environ.get("ASSET_STORAGE_LEDGER", str(DEFAULT_LEDGER)))
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("store"); s.add_argument("asset"); s.add_argument("quantity")
    s.add_argument("--price-usd"); s.add_argument("--coingecko-id")
    s.add_argument("--account"); s.add_argument("--wallet"); s.add_argument("--msg-sender")
    s.add_argument("--default-weights", help="e.g. USYC=5000,USDY=5000 (bps, sum 10000); default is equal weights")
    b = sub.add_parser("balance"); b.add_argument("asset"); b.add_argument("--no-auto-fallback", action="store_true"); b.add_argument("--price-usd")
    u = sub.add_parser("price-update"); u.add_argument("asset"); u.add_argument("--price-usd"); u.add_argument("--coingecko-id")
    u.add_argument("--threshold-bps", type=int, default=0); u.add_argument("--sell-fraction-bps", type=int, default=10000); u.add_argument("--buyer")
    w = sub.add_parser("switch-backing"); w.add_argument("asset"); w.add_argument("--to", required=True, choices=["default", "fallback"])
    sub.add_parser("list"); sub.add_parser("status"); sub.add_parser("reconcile"); sub.add_parser("prices"); sub.add_parser("tokens")
    sub.add_parser("verify-tokens")
    l = sub.add_parser("ledger"); l.add_argument("--verify", action="store_true")
    i = sub.add_parser("interest"); i.add_argument("asset"); i.add_argument("--amount-usd"); i.add_argument("--label", default=""); i.add_argument("--since", help="ISO time: measure USYC growth since then using public USYC price history (record must be backed by USYC only)")
    pb = sub.add_parser("protect-backing"); pb.add_argument("asset")
    sub.add_parser("reserves")
    rl = sub.add_parser("reserve-liquidity")
    for f in ("--usdc-usdy", "--usdy", "--usdc-usyc", "--usyc"):
        rl.add_argument(f)
    rl.add_argument("--label", default="")
    ri = sub.add_parser("reserve-interest"); ri.add_argument("--amount-usd", required=True); ri.add_argument("--label", default="")
    a = sub.add_parser("availability"); a.add_argument("token"); a.add_argument("--set", required=True, choices=["up", "down"]); a.add_argument("--reason", default="")
    return p, p.parse_args(argv)


def main(argv=None, prices=None) -> int:
    p, args = build(argv)
    try:
        quotes = None
        if args.no_quotes:
            from .settlement import NoQuoteProvider
            quotes = NoQuoteProvider()
        st = Storage(args.ledger, prices or LivePriceProvider(), quotes=quotes)
        c = args.cmd
        if c == "store":
            weights = None
            if args.default_weights:
                weights = {k.upper(): int(v) for k, v in (kv.split("=") for kv in args.default_weights.split(","))}
            _out(st.store(args.asset, args.quantity, price_usd=args.price_usd, coingecko_id=args.coingecko_id,
                          holder={"account": args.account, "wallet": args.wallet, "msg_sender": args.msg_sender}, default_weights_bps=weights))
        elif c == "balance":
            _out(st.balance(args.asset, auto_fallback=not args.no_auto_fallback, asset_price_usd=args.price_usd))
        elif c == "price-update":
            _out(st.observe_price(args.asset, price_usd=args.price_usd, coingecko_id=args.coingecko_id,
                                  threshold_bps=args.threshold_bps, sell_fraction_bps=args.sell_fraction_bps, buyer=args.buyer))
        elif c == "switch-backing":
            _out(st.switch_backing(args.asset, args.to))
        elif c == "list":
            _out(st.list())
        elif c == "status":
            _out(st.status())
        elif c == "reconcile":
            _out(st.reconcile())
        elif c == "prices":
            _out(st.token_availability())
        elif c == "ledger":
            if args.verify:
                _out(st.ledger.verify())
            else:
                for e in st.ledger.read():
                    print(json.dumps({k: e[k] for k in ("seq", "ts", "type")} | {"hash": e["hash"][:12], "data": e["data"]}, ensure_ascii=False, default=str))
        elif c == "interest":
            _out(st.accrue_interest(args.asset, amount_usd=args.amount_usd, label=args.label, since=args.since))
        elif c == "protect-backing":
            _out(st.protect_backing(args.asset))
        elif c == "reserves":
            _out(st.reserves())
        elif c == "reserve-liquidity":
            _out(st.add_reserve_liquidity(usdc_usdy=args.usdc_usdy, usdy=args.usdy, usdc_usyc=args.usdc_usyc, usyc=args.usyc, label=args.label))
        elif c == "reserve-interest":
            _out(st.allocate_reserve_interest(amount_usd=args.amount_usd, label=args.label))
        elif c == "availability":
            _out(st.set_availability(args.token.upper().lstrip("$"), args.set == "up", args.reason))
        elif c == "tokens":
            reg = load_registry()
            for sym, t in reg["tokens"].items():
                print("%s  issuer=%s  treasury_backed=%s" % (sym, t["issuer"], t["treasury_backed"]))
                for ch, d in t["chains"].items():
                    print("   %-9s %s" % (ch, d["address"]))
        elif c == "verify-tokens":
            from . import verify_tokens
            res = verify_tokens.main()
            for sym, e in res["tokens"].items():
                for ch, i in e.items():
                    print("%-6s %-9s %-22s %s" % (sym, ch, i["status"], i["address"]))
        return 0
    except (StorageError, PriceUnavailable, LedgerError) as e:
        print("error: %s" % e, file=sys.stderr)
        return 2
