"""pbot-api CLI (PAPER). serve | partner create/list/revoke | admin init/price/interest/winnings/reserve-interest/status/verify.
Admin commands act on this package's own ledger only (default ledger/api-paper.jsonl). Nothing is sent, signed or deployed."""
from __future__ import annotations

import argparse
import json
import sys

from . import config as C
from . import partners as P
from .engine import ApiToken, TokenError, sdump


def out(x):
    """Print a result as JSON."""
    print(json.dumps(sdump(x), indent=2, sort_keys=True, default=str))


def build():
    """Build the argparse parser for serve / partner / admin commands."""
    p = argparse.ArgumentParser(prog="pbot-api", description="PAPER Prediction Market Optimizer API (local only; no deploy, no keys, no real bets/trades).")
    p.add_argument("--ledger", help="paper ledger (default ledger/api-paper.jsonl)")
    p.add_argument("--partners-file", help="partner registry (default var/partners.json)")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="start the local HTTP API on 127.0.0.1 (loopback only)")
    s.add_argument("--port", type=int, default=8790)
    s.add_argument("--host", default=C.BIND_HOST)
    pc = sub.add_parser("partner", help="local paper partner credentials")
    ps = pc.add_subparsers(dest="pcmd", required=True)
    c = ps.add_parser("create")
    c.add_argument("--name", required=True)
    c.add_argument("--scopes", default=",".join(C.SCOPES))
    c.add_argument("--reserve-assist-cap-usd", default="0", help="max USD of reserve swap-liquidity assist this credential may record (default 0)")
    ps.add_parser("list")
    r = ps.add_parser("revoke")
    r.add_argument("--id", required=True)
    a = sub.add_parser("admin", help="operator actions on the paper ledger")
    asub = a.add_subparsers(dest="acmd", required=True)

    def rec(x):
        x.add_argument("--record", action="store_true")
        return x
    rec(asub.add_parser("init", help="TOKEN_DEFINED ($5 start, 18 decimals, 100M max supply)"))
    x = rec(asub.add_parser("price", help="scenario price input"))
    x.add_argument("--set", dest="price")
    x.add_argument("--label", default="")
    x = rec(asub.add_parser("interest", help="allocate storage interest for a lot: 25/25/50"))
    x.add_argument("--lot", required=True)
    x.add_argument("--amount-usd")
    x.add_argument("--label", default="")
    x = rec(asub.add_parser("winnings", help="25% SOL / 50% pBOT holders / 25% USDC desk"))
    x.add_argument("--profit-usd", required=True)
    x = rec(asub.add_parser("reserve-interest", help="reserve interest: 25/25/50 (50% stays in the reserves)"))
    x.add_argument("--amount-usd", required=True)
    x.add_argument("--label", default="")
    asub.add_parser("status")
    asub.add_parser("verify")
    return p


def main(argv=None) -> int:
    """CLI entry point; returns the process exit code."""
    a = build().parse_args(argv)
    try:
        if a.cmd == "partner":
            if a.pcmd == "create":
                out(P.create_partner(a.name, tuple(x for x in a.scopes.split(",") if x), a.reserve_assist_cap_usd, a.partners_file))
            elif a.pcmd == "list":
                out(P.list_partners(a.partners_file))
            else:
                out({"revoked": P.revoke_partner(a.id, a.partners_file)})
            return 0
        t = ApiToken(a.ledger)
        if a.cmd == "serve":
            from .server import make_server
            from .service import Service
            if not t.state().defined:
                t.commit(t.plan_init())
            srv = make_server(Service(t), a.port, a.host, a.partners_file)
            print(f"pbot-api PAPER listening on http://{a.host}:{a.port} (loopback only); ledger {t.ledger.path}; Ctrl-C to stop", flush=True)
            try:
                srv.serve_forever()
            except KeyboardInterrupt:
                pass
            return 0
        if a.acmd == "status":
            out(t.summary()); return 0
        if a.acmd == "verify":
            ok = t.ledger.verify_chain(); out({"chain_ok": ok}); return 0 if ok else 1
        if a.acmd == "init":
            plan = t.plan_init()
        elif a.acmd == "price":
            if not a.price:
                out(t.summary()["price_rule"]); return 0
            plan = t.plan_price_set(a.price, a.label)
        elif a.acmd == "interest":
            plan = t.plan_accrue(a.lot, a.amount_usd, a.label)
        elif a.acmd == "winnings":
            plan = t.plan_winnings(a.profit_usd)
        else:
            plan = t.plan_reserve_interest(a.amount_usd, a.label)
        rec_ = t.commit(plan) if a.record else None
        f = {k: v for k, v in plan["fields"].items() if k != "deltas"}
        out({"event": plan["event"], "recorded": bool(a.record), "seq": rec_["seq"] if rec_ else None, **f})
        return 0
    except (TokenError, ValueError) as e:
        print(f"REFUSED / SOURCE FAILURE: {e}", file=sys.stderr)
        return 3
