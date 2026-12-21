"""./pbot-defi ... : PAPER-ONLY DeFi venue. Nothing signs, sends or connects a wallet."""
from __future__ import annotations

import argparse
import json
import sys

from . import MODE, config as C
from .book import Book, accrued_usd
from .guardrails import Action, Policy
from .lending import aave_reserves, comet_markets, plan_borrow, plan_supply, find as find_reserve
from .net import EvmRpc, Net, SolRpc, SourceError, words
from .nlp import ParseError
from .positions import mark_all
from .rebalance import Params, Rebalancer
from .sources import PRODUCTS, probe_all
from .swap import SwapEngine, SwapResult, from_raw
from .yields import get_pool, llama_pools, rwa_sources, scan, staking_rates
from .keccak import selector
from . import protected_cli


def usd(x) -> str:
    if x is None:
        return "n/a"
    return f"${x:,.2f}" if abs(x) >= 0.01 or x == 0 else f"${x:,.6f}"


def banner():
    print(f"[pBOT DeFi | {MODE} ONLY | no keys, no signing, nothing is sent]")


def print_swap(r: SwapResult) -> None:
    it = r.intent
    print(f"\nPrompt : {it.raw!r}\nParsed : {it.describe()}")
    for q in r.quotes:
        print(f"  quote {q.source:<9} out {from_raw(q.out_raw, q.out_dec):,.6f} {it.token_out}"
              + (f"  min-out {from_raw(q.min_out_raw, q.out_dec):,.6f}" if q.min_out_raw else "") + (f"  impact {q.price_impact_pct:.4f}%" if q.price_impact_pct is not None else "")
              + (f"  agg-gas {usd(q.gas_usd)}" if q.gas_usd else "") + f"  [{q.latency_ms:.0f} ms]  route: {', '.join(q.route[:4]) or '-'}")
    for s, why in r.failures.items():
        print(f"  SOURCE FAILED [{s}]: {why}")
    if not r.best:
        print("  no quote available"); return
    b = r.best
    print(f"BEST   : {b.source}  {from_raw(b.in_raw, b.in_dec):,} {it.token_in} -> {b.out_amount:,.6f} {it.token_out}"
          f"  (rate {float(b.out_amount) / float(from_raw(b.in_raw, b.in_dec)):,.6f} {it.token_out}/{it.token_in}; notional {usd(r.notional_usd)})")
    if r.price_impact_pct is not None:
        print(f"Impact : {r.price_impact_pct:.4f}% ({('Jupiter-reported price impact (reference' + ('' if r.best.source == 'jupiter' else '; best route was ' + r.best.source) + ')') if it.chain == 'solana' else 'implied cost vs USD value: price impact + LP fees'})")
    s = r.sim
    if s.get("ok"):
        print(f"SIM OK : {s['kind']} ({s.get('payer') or s.get('sender')}) unsigned={s.get('tx', {}).get('unsigned', s.get('unsigned'))}  "
              f"simulated out {from_raw(s['simulated_out_raw'], b.out_dec):,.6f} vs that route's quote {from_raw(s['quoted_out_raw'], b.out_dec):,.6f} ({s['quote_vs_sim_pct']:+.4f}%)"
              + (f"  CU {s['units_consumed']:,}" if s.get("units_consumed") else f"  gas {s.get('gas_used_estimate'):,}") + (f"  [{s['note']}]" if s.get("note") else ""))
    else:
        print(f"SIM    : NOT OK -> {s.get('reason') or s.get('err')}")
    if r.fees:
        f = r.fees
        if it.chain == "solana":
            print(f"Fees   : network {f['network_base_fee_lamports']} + priority {f['priority_fee_lamports']} lamports = {usd(f['network_fee_usd'])}; "
                  f"ATA rent deposit {usd(f['ata_rent_deposit_usd'])} (refundable); platform fee {f['platform_fee']}; DEX/LP fees: {f['dex_lp_fees']}")
        else:
            print(f"Fees   : gas {f['gas_units']:,} units @ {f['gas_price_gwei']} gwei = {usd(f['gas_usd'])} (aggregator est. {usd(f['aggregator_gas_estimate_usd'])}); DEX/LP fees: {f['dex_lp_fees']}"
                  + (f"; L2: {f['l1_data_fee']}" if f.get("l1_data_fee") else ""))


def swap_action(r: SwapResult) -> Action:
    it = r.intent
    sim_src = r.sim.get("builder") or (r.best.source if r.best else "unknown")
    return Action("swap", r.notional_usd or 0.0, it.chain, sim_src, [it.token_in, it.token_out], simulated=bool(r.best), sim_ok=bool(r.sim.get("ok")),
                  sim_kind="tx_simulation", price_impact_pct=r.price_impact_pct)


def record_swap(book: Book, r: SwapResult) -> dict:
    b = r.best
    return book.record("defi_swap", "S", swap_action(r), intent=r.to_dict()["intent"], amount_in=str(from_raw(b.in_raw, b.in_dec)),
                       amount_out_sim=str(from_raw(r.sim["simulated_out_raw"], b.out_dec)), amount_out_quote=str(b.out_amount),
                       best_quote_source=b.source, quotes={q.source: q.out_raw for q in r.quotes}, sim={k: v for k, v in r.sim.items() if k != "log_tail"}, fees=r.fees,
                       price_impact_pct=r.price_impact_pct)


def cmd_swap(a, net: Net, book: Book) -> int:
    r = SwapEngine(net).run(a.prompt, simulate=not a.no_sim)
    if a.json:
        print(json.dumps(r.to_dict(), indent=1, default=str)); return 0
    print_swap(r)
    d = book.decide(swap_action(r)) if r.best else None
    if d:
        print("Guardrails:", "PASS" + (" (needs approval: over the approval threshold)" if d.needs_approval else "") if d.ok else "REFUSED -> " + "; ".join(d.reasons))
    if a.record:
        if not r.best:
            print("not recorded: no quote"); return 1
        if not (d and d.ok):
            print("NOT recorded: guardrails refused (see above)"); return 1
        try:
            rec = record_swap(book, r)
            print(f"RECORDED paper swap {rec['id']} status={rec['status']} (nothing was sent)")
        except ValueError as e:
            print("NOT recorded:", e); return 1
    return 0


def cmd_lend(a, net: Net, book: Book) -> int:
    chains = [a.chain] if getattr(a, "chain", None) else list(C.EVM_RPC)
    if a.lend_cmd == "snapshot":
        res = aave_reserves(net, chains)
        syms = {s.upper() for s in a.symbols.split(",")}
        print("== Aave V3 (core markets) | source: api.v3.aave.com | health-factor inputs: LTV, liquidation threshold, bonus, price ==")
        print(f"{'chain':<9}{'asset':<8}{'price':>10}{'supply%':>9}{'borrow%':>9}{'util%':>7}{'LTV%':>6}{'LiqTh%':>7}{'bonus%':>7}{'size $M':>10}{'avail $M':>10}  flags")
        for r in sorted([x for x in res if x.symbol.upper() in syms], key=lambda x: (x.chain, x.symbol)):
            print(f"{r.chain:<9}{r.symbol:<8}{r.price_usd:>10,.2f}{r.supply_apy_pct:>9.3f}{(r.borrow_apy_pct if r.borrow_apy_pct is not None else float('nan')):>9.3f}"
                  f"{(r.utilization_pct if r.utilization_pct is not None else float('nan')):>7.1f}{r.ltv_pct:>6.0f}{r.liq_threshold_pct:>7.0f}{r.liq_bonus_pct:>7.1f}{r.size_usd / 1e6:>10,.1f}"
                  f"{(r.available_liquidity_usd or 0) / 1e6:>10,.1f}  {'FROZEN ' if r.frozen else ''}{'PAUSED ' if r.paused else ''}{'' if r.can_collateral else 'no-collateral '}{'' if r.borrowable else 'no-borrow'}")
        eth = next((r.price_usd for r in aave_reserves(net, ["ethereum"]) if r.symbol == "WETH"), None)
        print("\n== Compound III (on-chain via public RPC) ==")
        print(f"{'chain':<9}{'market':<9}{'base':<6}{'util%':>7}{'supply APR%':>12}{'supply APY%':>12}{'borrow APR%':>12}{'borrow APY%':>12}{'supplied $M':>13}{'borrowed $M':>13}")
        for c in comet_markets(net, chains, eth):
            print(f"{c.chain:<9}{c.name:<9}{c.base_symbol:<6}{c.utilization_pct:>7.2f}{c.supply_apr_pct:>12.3f}{c.supply_apy_pct:>12.3f}{c.borrow_apr_pct:>12.3f}{c.borrow_apy_pct:>12.3f}"
                  f"{c.total_supply_usd / 1e6:>13,.1f}{c.total_borrow_usd / 1e6:>13,.1f}")
            print("          collateral (borrowCF/liquidateCF %): " + ", ".join(f"{x.symbol} {x.borrow_cf_pct:.0f}/{x.liquidate_cf_pct:.0f}" for x in c.collaterals))
        return 0
    if a.lend_cmd == "supply":
        sym, amt = a.symbol.upper(), float(a.amount)
        if a.protocol == "aave-v3":
            plan_supply(aave_reserves(net, [a.chain]), a.chain, sym, amt)                    # first read
            fresh = plan_supply(aave_reserves(net, [a.chain]), a.chain, sym, amt)             # second, independent live read = the 'simulation'
            r, probs, apy, price = fresh["reserve"], fresh["problems"], fresh["apy_pct"], fresh["reserve"].price_usd
            extra = {"reserve": {"ltv_pct": r.ltv_pct, "liq_threshold_pct": r.liq_threshold_pct, "size_usd": r.size_usd}}
        else:
            eth = next(x.price_usd for x in aave_reserves(net, ["ethereum"]) if x.symbol == "WETH")
            cm = next((c for c in comet_markets(net, [a.chain], eth) if c.base_symbol.upper() == sym), None)
            if not cm:
                raise ValueError(f"{sym} is not the base asset of a Compound III market on {a.chain}; Compound supply is base-asset only")
            probs, apy, price, extra = [], cm.supply_apy_pct, cm.base_price_usd, {"comet": cm.address}
        notional = amt * price
        action = Action("supply", notional, a.chain, a.protocol, [sym], True, not probs, "state_recheck")
        d = book.decide(action)
        print(f"Supply {amt:g} {sym} on {a.protocol} {a.chain}: {usd(notional)} at {apy:.3f}% APY | live state re-check: {'OK' if not probs else probs}")
        print("Guardrails:", ("PASS" + (" (needs approval)" if d.needs_approval else "")) if d.ok else "REFUSED -> " + "; ".join(d.reasons))
        if a.record:
            rec = book.record("defi_supply", "L", action, asset=sym, amount=amt, price_usd=price, apy_pct=apy, **extra)
            print(f"RECORDED paper supply {rec['id']} status={rec['status']}")
        return 0
    if a.lend_cmd == "borrow":
        if a.protocol != "aave-v3":
            raise ValueError("paper borrow positions are implemented for Aave V3 only (Compound III rates/collateral factors are in the snapshot)")
        col = {k.upper(): float(v) for k, v in (x.split("=") for x in a.collateral.split(","))}
        bsym, bamt = a.borrow.split("=")
        res = aave_reserves(net, [a.chain])
        plan_borrow(res, a.chain, col, bsym.upper(), float(bamt))
        p = plan_borrow(aave_reserves(net, [a.chain]), a.chain, col, bsym.upper(), float(bamt))
        b = p["borrow"]
        print(f"Collateral {', '.join(f'{c.amount:g} {c.symbol} ({usd(c.usd)})' for c in p['collateral'])} | borrow {float(bamt):g} {b.symbol} = {usd(p['debt_usd'])} at {b.borrow_apy_pct}% APY")
        print(f"Simulated health factor {p['hf']:.3f} | collateral can fall {p['liq_drop_pct']:.1f}% before liquidation | max borrow capacity {usd(sum(c.usd * c.ltv_pct / 100 for c in p['collateral']))}")
        for s in (-10, -20, -30):
            from .lending import health_factor, Collateral
            st = [Collateral(c.symbol, c.amount, c.price_usd * (1 + s / 100), c.ltv_pct, c.liq_threshold_pct) for c in p["collateral"]]
            print(f"  stress {s}% collateral price -> HF {health_factor(st, p['debt_usd']):.3f}")
        if p["problems"]:
            print("PROBLEMS:", p["problems"])
        action = Action("borrow", p["collateral_usd"], a.chain, a.protocol, [c.symbol for c in p["collateral"]] + [b.symbol], True, not p["problems"], "state_recheck",
                        health_factor=p["hf"])
        d = book.decide(action)
        print("Guardrails:", ("PASS" + (" (needs approval)" if d.needs_approval else "")) if d.ok else "REFUSED -> " + "; ".join(d.reasons))
        if a.record:
            cols = []
            for c in p["collateral"]:
                rr = find_reserve(res, a.chain, c.symbol)
                cols.append({"symbol": c.symbol, "amount": c.amount, "price_open": c.price_usd, "supply_apy_pct": rr.supply_apy_pct, "ltv_pct": c.ltv_pct,
                             "liq_threshold_pct": c.liq_threshold_pct})
            rec = book.record("defi_borrow", "B", action, collateral=cols, debt={"symbol": b.symbol, "amount": float(bamt), "price_open": b.price_usd, "borrow_apy_pct": b.borrow_apy_pct},
                              hf_open=round(p["hf"], 4), liq_drop_pct=round(p["liq_drop_pct"], 2), debt_usd=round(p["debt_usd"], 2))
            print(f"RECORDED paper borrow {rec['id']} status={rec['status']}")
        return 0
    return 1


def cmd_stake(a, net: Net, book: Book) -> int:
    out = {"marinade": "MSOL", "jito": "JITOSOL"}[a.protocol]
    eng = SwapEngine(net)
    r = eng.run(f"swap {a.amount} SOL to {out} on solana", simulate=True)
    print_swap(r)
    rates = staking_rates(net)
    info = rates[a.protocol]
    if "error" in info:
        raise SourceError(f"{a.protocol}-api", info["error"])
    apy = info.get("apy_30d_pct", info.get("apy_pct"))
    print(f"{a.protocol} staking APY {apy:.3f}% ({'30-day' if a.protocol == 'marinade' else 'latest'}), as of {info['as_of']}")
    if a.protocol == "marinade":
        fair = float(r.best.out_amount) * info["msol_price_sol"]
        print(f"Market vs Marinade rate: {fair:.6f} SOL of mSOL value for {a.amount} SOL in -> {(fair / float(a.amount) - 1) * 100:+.4f}% (negative = DEX route costs more than the protocol's own mint rate)")
    action = swap_action(r)
    action = Action("stake", action.usd, "solana", a.protocol, ["SOL", out], action.simulated, action.sim_ok, "tx_simulation", r.price_impact_pct)
    d = book.decide(action)
    print("Guardrails:", ("PASS" + (" (needs approval)" if d.needs_approval else "")) if d.ok else "REFUSED -> " + "; ".join(d.reasons))
    if a.record and d.ok:
        rec = book.record("defi_stake", "K", action, amount_in=f"{a.amount} SOL", token_out=f"{from_raw(r.sim['simulated_out_raw'], 9)} {out}", apy_pct=apy,
                          sim={k: v for k, v in r.sim.items() if k != "log_tail"}, fees=r.fees, via=f"{r.sim.get('payer')} route {r.best.source}")
        print(f"RECORDED paper stake {rec['id']} status={rec['status']}")
    return 0


def cmd_yields(a, net: Net, book: Book) -> int:
    if a.y_cmd == "scan":
        ps = scan(net, a.min_tvl * 1e6, a.max_apy, tuple(c.title() for c in a.chains.split(",")), a.stable, None, a.symbol, a.top)
        print(f"== DefiLlama yields: TVL >= ${a.min_tvl:g}M, APY <= {a.max_apy}%, sorted by conservative APY (base + 50% of rewards, capped by 30d mean) ==")
        print(f"{'pool id':<38}{'chain':<10}{'project':<22}{'symbol':<18}{'TVL $M':>9}{'APY%':>7}{'base':>7}{'rew':>6}{'mean30':>8}{'eff%':>7}  kind / IL / exposure")
        for p in ps:
            print(f"{p.id:<38}{p.chain:<10}{p.project[:21]:<22}{p.symbol[:17]:<18}{p.tvl_usd / 1e6:>9,.0f}{p.apy:>7.2f}{(p.apy_base or 0):>7.2f}{(p.apy_reward or 0):>6.2f}"
                  f"{(p.apy_mean_30d if p.apy_mean_30d is not None else float('nan')):>8.2f}{p.effective_apy:>7.2f}  {p.kind} / IL {p.il_risk} / {p.exposure}")
        return 0
    if a.y_cmd == "staking":
        print(json.dumps(staking_rates(net), indent=1))
        return 0
    if a.y_cmd == "rwa":
        print(json.dumps(rwa_sources(net), indent=1))
        return 0
    return 1


def cmd_earn(a, net: Net, book: Book) -> int:
    p = get_pool(net, a.pool_id)
    q = get_pool(net, a.pool_id, refresh=True)
    probs = []
    if q.project not in book.policy.allowed_protocols:
        probs.append(f"protocol {q.project} not allow-listed")
    if q.tvl_usd < 50e6 or not 0 < q.apy <= 40:
        probs.append(f"TVL {q.tvl_usd:,.0f} or APY {q.apy} outside sanity bounds")
    ch = q.chain.lower()
    sym = q.symbol.upper().split("-")[0]
    print(f"{q.kind}: {q.project} {q.chain} {q.symbol} TVL ${q.tvl_usd / 1e6:,.0f}M APY {q.apy:.2f}% (effective {q.effective_apy:.2f}%) IL={q.il_risk} exposure={q.exposure} | live re-read: {'OK' if not probs else probs}")
    action = Action("stake", float(a.usd), ch, q.project, [sym], True, not probs, "state_recheck", price_impact_pct=0.0)
    d = book.decide(action)
    print("Guardrails:", ("PASS" + (" (needs approval)" if d.needs_approval else "")) if d.ok else "REFUSED -> " + "; ".join(d.reasons))
    if a.record and d.ok:
        rec = book.record("defi_stake", "K", action, kind=q.kind, pool={"id": q.id, "project": q.project, "chain": q.chain, "symbol": q.symbol}, apy_pct=round(q.effective_apy, 3),
                          apy_base=q.apy_base, apy_reward=q.apy_reward, tvl_usd=round(q.tvl_usd))
        print(f"RECORDED paper position {rec['id']} status={rec['status']}")
    return 0


def cmd_positions(a, net: Net, book: Book) -> int:
    rows = mark_all(book, net)
    if not rows:
        print("no open paper positions"); return 0
    for r in rows:
        print(json.dumps({k: v for k, v in r.items() if v is not None}, default=str))
    return 0


def cmd_rebalance(a, net: Net, book: Book) -> int:
    rb = Rebalancer(net, book, Params(a.min_spread, a.max_breakeven))
    if a.r_cmd == "propose":
        props = rb.propose(a.position)
        if not props:
            print("no rebalanceable paper positions (need an approved Aave supply or a pool position)"); return 0
        for p in props:
            v = p["position"]
            print(f"\n{p['id']}  position {v['id']} = {v['label']}  {usd(v['usd'])} at {v['apy_now']:.3f}% | thresholds: spread >= {a.min_spread}pp, break-even <= {a.max_breakeven}d")
            for e in p["evaluated"]:
                pl = e["pool"]
                print(f"   {'MOVE ' if e['decision'] == 'propose' else 'skip '} {pl['project']:<16}{pl['chain']:<9}{pl['symbol']:<6} TVL ${pl['tvl_usd'] / 1e6:,.0f}M eff {pl['effective_apy']:.3f}% spread {e['spread_pp']:+.3f}pp"
                      + (f" cost {usd(e['cost_usd'])} break-even {('%.2fd' % e['breakeven_days']) if e['breakeven_days'] is not None else 'never'} 90d-net {usd(e['net_gain_horizon_usd'])}" if "cost_usd" in e else "") + (f"  <- {'; '.join(e['reasons'])}" if e["reasons"] else ""))
            print(f"   DECISION: {'PROPOSE paper move to ' + p['best']['pool']['project'] + ' ' + p['best']['pool']['chain'] + '  (apply with: ./pbot-defi rebalance apply ' + p['id'] + ')' if p['best'] else 'HOLD (no candidate clears the thresholds)'}")
        return 0
    rec = rb.apply(a.proposal)
    print(f"RECORDED paper rebalance move {rec['id']} status={rec['status']} from {rec['from_position']} recheck={json.dumps(rec['recheck'])} cost {usd(rec['cost_usd'])}")
    print("(PAPER ONLY: no withdrawal, bridge or deposit was executed)")
    return 0


def cmd_tokens(a, net: Net, book: Book) -> int:
    bad = 0
    sol = SolRpc(net)
    for sym, (mint, dec) in C.SOLANA_TOKENS.items():
        data = sol.account_b64(mint)
        on = data[44] if data and len(data) > 44 else None
        print(f"solana   {sym:<8}{mint}  registry {dec}  on-chain {on}  {'OK' if on == dec else 'MISMATCH'}")
        bad += on != dec
    for chain, toks in C.EVM_TOKENS.items():
        rpc = EvmRpc(net, chain)
        for sym, (addr, dec) in toks.items():
            if addr == C.NATIVE_EVM:
                continue
            on = words(rpc.eth_call(addr, selector("decimals()")))[0]
            print(f"{chain:<9}{sym:<8}{addr}  registry {dec}  on-chain {on}  {'OK' if on == dec else 'MISMATCH'}")
            bad += on != dec
    return 1 if bad else 0


def cmd_misc(a, net: Net, book: Book) -> int:
    if a.cmd == "policy":
        print(json.dumps(book.policy.describe(), indent=1)); return 0
    if a.cmd == "approve":
        rec = book.approve(a.id); print("paper approval recorded:", rec["target"], "(nothing executed)"); return 0
    if a.cmd == "close":
        rec = book.close(a.id); print("paper position closed:", rec["target"]); return 0
    if a.cmd == "sources":
        rows = probe_all(net)
        for r in rows:
            print(f"{r['status']:<26}{r['latency_ms']:>6} ms  {r['source']:<48}{r['detail']}")
        return 1 if any(r["status"] == "FAILED" for r in rows) and a.strict else 0
    if a.cmd == "research":
        for p in PRODUCTS:
            print(f"\n## {p['name']}\n  what      : {p['what']}\n  keyless   : {p['keyless_api']}\n  paper use : {p['paper_use']}\n  source    : {p['source']}")
        return 0
    if a.cmd == "status":
        ev = book.events()
        print(f"ledger {book.ledger.path} events={len(ev)} chain_ok={book.ledger.verify_chain()} open_positions={len(book.positions())} spent_today_usd={book.spent_today_usd():,.2f}")
        pend = [e["id"] for e in ev if e.get("status") == "pending_approval" and e["id"] not in book.approvals()]
        print("pending approval:", pend or "none")
        return 0
    return 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pbot-defi", description="PAPER-ONLY DeFi venue for pBOT")
    p.add_argument("--ledger", help="paper ledger path (default ledger/defi-paper.jsonl); useful for sample runs")
    sp = p.add_subparsers(dest="cmd", required=True)
    s = sp.add_parser("swap", help="natural-language swap: quote + unsigned tx + simulation"); s.add_argument("prompt"); s.add_argument("--record", action="store_true")
    s.add_argument("--no-sim", action="store_true"); s.add_argument("--json", action="store_true")
    l = sp.add_parser("lend"); ls = l.add_subparsers(dest="lend_cmd", required=True)
    x = ls.add_parser("snapshot"); x.add_argument("--chain", choices=list(C.EVM_RPC)); x.add_argument("--symbols", default="USDC,USDT,DAI,WETH,WBTC")
    x = ls.add_parser("supply"); x.add_argument("symbol"); x.add_argument("amount"); x.add_argument("--chain", default="ethereum", choices=list(C.EVM_RPC))
    x.add_argument("--protocol", default="aave-v3", choices=["aave-v3", "compound-v3"]); x.add_argument("--record", action="store_true")
    x = ls.add_parser("borrow"); x.add_argument("--collateral", required=True, help="e.g. WETH=1.5"); x.add_argument("--borrow", required=True, help="e.g. USDC=900")
    x.add_argument("--chain", default="ethereum", choices=list(C.EVM_RPC)); x.add_argument("--protocol", default="aave-v3"); x.add_argument("--record", action="store_true")
    st = sp.add_parser("stake", help="liquid-stake SOL (paper): DEX route simulated + protocol APY"); st.add_argument("amount"); st.add_argument("--protocol", choices=["marinade", "jito"], default="marinade")
    st.add_argument("--record", action="store_true")
    y = sp.add_parser("yields"); ys = y.add_subparsers(dest="y_cmd", required=True)
    x = ys.add_parser("scan"); x.add_argument("--min-tvl", type=float, default=50.0, help="USD millions"); x.add_argument("--max-apy", type=float, default=40.0)
    x.add_argument("--chains", default="ethereum,base,arbitrum,solana"); x.add_argument("--stable", action="store_true"); x.add_argument("--symbol"); x.add_argument("--top", type=int, default=15)
    ys.add_parser("staking"); ys.add_parser("rwa")
    e = sp.add_parser("earn", help="open a paper position in a DefiLlama pool (staking/farming/lending)"); e.add_argument("pool_id"); e.add_argument("usd", type=float); e.add_argument("--record", action="store_true")
    r = sp.add_parser("rebalance"); rs = r.add_subparsers(dest="r_cmd", required=True)
    x = rs.add_parser("propose"); x.add_argument("--position"); x.add_argument("--min-spread", type=float, default=C.REBALANCE["min_spread_pp"]); x.add_argument("--max-breakeven", type=float, default=C.REBALANCE["max_breakeven_days"])
    x = rs.add_parser("apply"); x.add_argument("proposal"); x.add_argument("--min-spread", type=float, default=C.REBALANCE["min_spread_pp"]); x.add_argument("--max-breakeven", type=float, default=C.REBALANCE["max_breakeven_days"])
    sp.add_parser("positions")
    ap = sp.add_parser("approve"); ap.add_argument("id")
    cl = sp.add_parser("close"); cl.add_argument("id")
    protected_cli.register(sp)
    sp.add_parser("policy"); sp.add_parser("research"); sp.add_parser("status"); sp.add_parser("tokens")
    so = sp.add_parser("sources"); so.add_argument("--strict", action="store_true")
    return p


def main(argv=None) -> int:
    a = build_parser().parse_args(argv)
    banner()
    net, book = Net(), Book(a.ledger)
    try:
        h = {"swap": cmd_swap, "lend": cmd_lend, "stake": cmd_stake, "yields": cmd_yields, "earn": cmd_earn, "positions": cmd_positions, "rebalance": cmd_rebalance,
             "tokens": cmd_tokens, "farm": protected_cli.handle, "pstake": protected_cli.handle, "pr-positions": protected_cli.handle,
             "pr-reserves": protected_cli.handle}.get(a.cmd, cmd_misc)
        return h(a, net, book)
    except SourceError as e:
        print(str(e)); print("STOPPED on this source; nothing was faked or substituted."); return 2
    except (ParseError, ValueError, PermissionError) as e:
        print("ERROR:", e); return 1
    finally:
        if net.stats and getattr(a, "cmd", "") in ("swap", "stake", "sources", "farm", "pstake"):
            print("latency by host (ms, median): " + ", ".join(f"{h} {sorted(v)[len(v) // 2]:.0f}" for h, v in sorted(net.stats.items())))


if __name__ == "__main__":
    sys.exit(main())
