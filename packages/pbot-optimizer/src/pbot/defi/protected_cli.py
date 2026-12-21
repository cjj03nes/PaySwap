"""./pbot-defi farm|pstake|pr-positions|pr-reserves : PAPER-ONLY protected Farm and protected Stake (see protected.py for the rules).

  ./pbot-defi farm   deposit <amount> <asset> [--chain solana] [--backing usyc|usdy] [--record]
  ./pbot-defi farm   accrue [<id>] [--amount-usd X --label TEXT] [--record]       measured USYC/USDY price growth, or an explicit labelled input
  ./pbot-defi farm   positions | withdraw <id> [--record] | preview <usd> [--days 30]
  ./pbot-defi pstake <same subcommands>              (protected stake; the existing Marinade/Jito "stake" command is unchanged)
  ./pbot-defi pr-positions | pr-reserves
Without --record every command is a dry run: it prints what would be recorded and writes nothing.
"""
from __future__ import annotations

import json

from .book import Book
from .net import Net
from .protected import (DEPOSIT_EVENT, KINDS, OWNER_USDC_ADDRESS, PBOT_UNAVAILABLE, Venue, fmt, storage)

CMD_KIND = {"farm": "farm", "pstake": "stake"}


def register(sp) -> None:
    for cmd, helptext in (("farm", "protected Farm (paper): interest 30% farmer as $pBOT / 30% owner USDC address / 40% reserves"),
                          ("pstake", "protected Stake (paper): interest 30% farmer as $USDC / 30% owner USDC address / 40% reserves")):
        f = sp.add_parser(cmd, help=helptext)
        fs = f.add_subparsers(dest="pr_cmd", required=True)
        x = fs.add_parser("deposit"); x.add_argument("amount"); x.add_argument("asset"); x.add_argument("--chain", default="solana")
        x.add_argument("--backing", choices=["usyc", "usdy"], help="force the backing form; default is the documented deterministic rule"); x.add_argument("--record", action="store_true")
        x = fs.add_parser("accrue"); x.add_argument("id", nargs="?"); x.add_argument("--amount-usd", help="explicit interest input (labelled as such); default is measured growth")
        x.add_argument("--label", default=""); x.add_argument("--record", action="store_true")
        fs.add_parser("positions")
        x = fs.add_parser("withdraw"); x.add_argument("id"); x.add_argument("--record", action="store_true")
        x = fs.add_parser("preview", help="read-only: USYC price growth over the last N days split 30/30/40 (illustration, not an accrual)")
        x.add_argument("usd"); x.add_argument("--days", type=int, default=30)
    sp.add_parser("pr-positions", help="all protected farm + stake positions"); sp.add_parser("pr-reserves", help="principal protection reserves (paper)")


def _alloc_lines(al: dict) -> None:
    f, u, r = al["farmer"], al["owner_usdc_address"], al["principal_protection_reserves"]
    fa = f["asset"] + (" (token amount " + PBOT_UNAVAILABLE + ")" if f["asset"] == "$pBOT" else "")
    print(f"  30% farmer                  {f['amount_usd']:>16} USD as {fa}")
    print(f"  30% {u['recipient']}  {u['amount_usd']:>16} USD as $USDC")
    print(f"  40% principal protection reserves {r['amount_usd']:>10} USD (includes rounding remainder {r['rounding_remainder_included_usd']})")
    print(f"  total                       {al['total_usd']:>16} USD")


def _print_position(p: dict, v: Venue, live: bool = True) -> None:
    row = {"id": p["id"], "product": "protected " + ("farm" if p["product"] == "farm" else "stake"), "status": p["status"] + ("" if p["approved"] else " (pending approval)"),
           "opened": p["opened"], "deposit": f"{p['amount_in']} {p['asset_in']}", "stored_as": p["stored_as"], "principal_usdc": fmt(p["principal_usdc"]),
           "backing_units": fmt(p["units"]), "baseline_price_usd": fmt(p["baseline"]), "interest_allocated_usd": fmt(p["interest_total_usd"])}
    if live and p["status"] == "open":
        try:
            q = v._price_now(p["token"])
            row.update(backing_price_now_usd=str(q.usd), backing_value_now_usd=fmt(p["units"] * q.usd), unaccrued_growth_usd=fmt(max(p["units"] * (q.usd - p["baseline"]), 0)))
        except ValueError as e:
            row["backing_value_now"] = "unavailable: " + str(e)[:160]
    print(json.dumps(row))


def handle(a, net: Net, book: Book) -> int:
    v = Venue(book, net)
    if a.cmd == "pr-positions":
        st = v.state()
        for p in st["positions"].values():
            _print_position(p, v)
        if not st["positions"]:
            print("no protected farm/stake positions")
        return 0
    if a.cmd == "pr-reserves":
        r = v.state()["reserves"]
        print(json.dumps({"name": "principal_protection_reserves", "required": False, "form": "USD bucket (the owner did not specify a token form here)",
                          "interest_in_usd": fmt(r["in_usd"]), "topups_paid_usd": fmt(r["topup_usd"]), "available_usd": fmt(r["available_usd"]),
                          "note": "paper bookkeeping; nothing is held on chain"}, indent=1))
        return 0
    kind = CMD_KIND[a.cmd]
    if a.pr_cmd == "preview":
        out = v.preview(kind, a.usd, a.days)
        print(json.dumps({k: x for k, x in out.items() if k != "allocation"}, indent=1))
        print("split of that illustrative interest:")
        _alloc_lines(out["allocation"]) if out["allocation"] else print("  no positive growth in the window")
        return 0
    if a.pr_cmd == "deposit":
        plan = v.plan_deposit(kind, a.asset, a.amount, a.chain, a.backing)
        f, d = plan["fields"], plan["decision"]
        sw = f["swap"]
        print(f"Deposit : {f['amount_in']} {f['asset_in']} ({a.cmd}, {a.chain})")
        print("Swap    : " + (f"{sw['best_source']} quote {sw['quote_usdc']} USDC; simulated out {f['usdc_principal']} USDC; impact {sw['price_impact_pct']}%; quotes {sw['quotes']}" if sw["swapped"] else sw["note"]))
        print(f"Stored  : {f['stored_as']}  principal {f['usdc_principal']} USDC = {f['denomination']['whole_units']} whole USDDenomination units (#1..#{f['denomination']['whole_units']}) + remainder {f['denomination']['remainder_of_unit_%d' % (f['denomination']['whole_units'] + 1)]} of unit #{f['denomination']['whole_units'] + 1}")
        print(f"Backing : {f['backing_token']} {f['backing_units']} units @ {f['backing_price_usd']} USD ({f['backing_price_source']}; asof {f['backing_price_asof']}; {'; '.join(f['backing_price_checks'])})")
        print(f"Rule    : {f['backing_rule']}")
        for t, q in f["backing_jupiter_quotes"].items():
            print(f"  Jupiter USDC->{t}: " + (f"{q['units_out']} {t} impact {q['price_impact_pct']}% route {q['route']}" if q["status"] == "quoted" else "not quoted: " + q["reason"]))
        for t, why in f["backing_unavailable"].items():
            print(f"  {t} price unavailable: {why}")
        print("Guardrails:", ("PASS" + (" (needs approval)" if d.needs_approval else "")) if d.ok else "REFUSED -> " + "; ".join(d.reasons))
        if a.record and d.ok:
            rec = v.deposit(plan)
            print(f"RECORDED paper {a.cmd} deposit {rec['id']} status={rec['status']} (nothing was sent)")
        elif a.record:
            print("NOT recorded: guardrails refused")
            return 1
        return 0
    if a.pr_cmd == "positions":
        rows = [p for p in v.state()["positions"].values() if p["product"] == kind]
        for p in rows:
            _print_position(p, v)
        if not rows:
            print(f"no protected {a.cmd} positions")
        return 0
    if a.pr_cmd == "accrue":
        st = v.state()["positions"]
        ids = [a.id] if a.id else [i for i, p in st.items() if p["product"] == kind and p["status"] == "open"]
        if a.id and st.get(a.id, {}).get("product") not in (kind, None):
            raise ValueError(f"{a.id} is not a {a.cmd} position")
        if a.id and a.id not in st:
            raise ValueError(f"no protected {a.cmd} position {a.id}")
        if not ids:
            print(f"no open protected {a.cmd} positions"); return 0
        for pid in ids:
            ip = v.plan_interest(pid, a.amount_usd, a.label)
            print(f"\n{pid} ({a.cmd}): interest {fmt(ip['interest_usd'])} USD | basis {ip['basis']}\n  source: {ip['source']}")
            if ip.get("note"):
                print("  note:", ip["note"])
            if ip["allocation"]:
                _alloc_lines(ip["allocation"])
                if a.record:
                    rec = v.record_interest(ip)
                    print(f"  RECORDED interest allocation seq {rec['seq']} (computed only; nothing was sent); backing units released {ip['units_released']}")
            else:
                print("  no positive interest measured: nothing to allocate")
        return 0
    if a.pr_cmd == "withdraw":
        if v.state()["positions"].get(a.id, {}).get("product") not in (kind, None):
            raise ValueError(f"{a.id} is not a {a.cmd} position")
        w = v.plan_withdraw(a.id)
        pi = w["pending_interest"]
        print(f"{a.id} withdrawal (paper): pending interest {fmt(pi['interest_usd'])} USD ({pi['basis']}) is allocated first")
        if pi["allocation"]:
            _alloc_lines(pi["allocation"])
        print(f"backing value {fmt(w['backing_value_usd'])} USD ({fmt(w['backing_units'])} units @ {fmt(w['price_now'])}) vs principal {fmt(w['principal_usdc'])} USDC")
        print(f"reserve top-up {fmt(w['reserve_topup_usd'])} | shortfall {fmt(w['shortfall_usd'])} | RETURNED to depositor {fmt(w['returned_usdc'])} USDC "
              f"(original deposit {w['amount_in']} {w['asset_in']} is not swapped back)")
        if a.record:
            v.record_withdraw(w)
            print(f"RECORDED paper withdrawal of {a.id} (nothing was sent)")
        return 0
    return 1
