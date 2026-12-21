"""./pbot-tx - PAPER-ONLY pump.fun quote / build / simulate tools. Never signs, never sends, there is no live mode."""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from .base import simulate_tx
from .router import compare, make_providers, render
from .solana import ReadOnlyRpc, parse_tx
from .types import PAPER_PAYER, ProviderError

OUT = Path(__file__).resolve().parents[3] / "test-runs" / "pumptx"
# Public, well-funded system account (Binance hot wallet). SIMULATION-ONLY stand-in payer: the pump.fun wallet holds ~0.002 SOL so a 0.01 SOL
# buy cannot pass simulation from it. Only its public address is used; nothing is signed and nothing is sent.
REFERENCE_FUNDED_PAYER = "5tzFkiKscXHK5ZXCGbXZxdw7gTjjD1mBwuoFbhUvuAi9"


def _j(o) -> str:
    return json.dumps(o, indent=2, default=str)


def _save(name: str, text: str) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    p = OUT / name
    p.write_text(text)
    return p


def cmd_providers(a, P):
    for p in P.values():
        print(f"{p.name:<11} keyless={str(p.keyless):<5} quote={p.can_quote!s:<5} build={p.can_build!s:<5} info={p.can_info!s:<5} {p.url}")


def cmd_mints(a, P):
    ms = P["pumpfun"].active_solana_mints(a.limit)
    ms.sort(key=lambda m: m.get("last_trade_timestamp") or 0, reverse=True)
    for m in ms:
        print(f"{m['mint']}  {str(m['symbol']):<10} mcap_usd={m['usd_market_cap'] or 0:,.0f}  last_trade_ms={m['last_trade_timestamp']}")


def cmd_quote(a, P):
    c = compare(a.mint, a.side, a.amount, P)
    print(render(c))
    print("saved:", _save(f"quote_{a.side}_{a.mint[:8]}_{int(time.time())}.json", _j(c)))


def cmd_info(a, P):
    for n, p in P.items():
        if p.can_info:
            try:
                print(n, _j(p.token_info(a.mint)))
            except ProviderError as e:
                print(n, "unavailable:", e)


def cmd_build(a, P):
    p = P.get(a.provider)
    if p is None:
        sys.exit(f"unknown provider {a.provider!r}; choose from {', '.join(P)}")
    amount = a.amount
    r = p.build_unsigned_tx(a.mint, a.side, amount, payer=a.payer, slippage_pct=a.slippage, priority_fee_sol=a.priority_fee, pool=a.pool, out_dir=OUT)
    d = r.to_dict()
    d.pop("tx_base64")
    print(_j(d))
    print("UNSIGNED tx (base64) saved to", r.saved_to, "- never signed, never sent.")


def cmd_simulate(a, P):
    b64 = Path(a.file).read_text().strip()
    tx = parse_tx(__import__("base64").b64decode(b64))
    payer = a.payer or tx.fee_payer
    s = simulate_tx(ReadOnlyRpc(), b64, payer, a.mint)
    print(_j({"tx": tx.summary(), "simulation": s.to_dict()}))
    print("saved:", _save(f"simulate_{Path(a.file).stem}.json", _j({"tx": tx.summary(), "simulation": s.to_dict()})))


def cmd_compare(a, P):
    out = {"buy": compare(a.mint, "buy", a.amount, P)}
    print(render(out["buy"]))
    best = next((r["quote"] for r in out["buy"]["rows"] if r["status"] == "ok"), None)
    if best:
        toks = round(best["expected_out"] * 0.99, 2)
        out["sell"] = compare(a.mint, "sell", toks, P)
        print("\n" + render(out["sell"]))
    if a.simulate:
        out["simulations"] = []
        print("\n-- simulating each provider's unsigned BUY (read-only simulateTransaction) --")
        for n, p in P.items():
            if not p.can_build:
                continue
            for payer in ([a.payer] if a.payer else [PAPER_PAYER, REFERENCE_FUNDED_PAYER]):
                row = {"provider": n, "payer": payer}
                try:
                    b = p.build_unsigned_tx(a.mint, "buy", a.amount, payer=payer, out_dir=OUT)
                    s = simulate_tx(p.rpc, b.tx_base64, payer, a.mint)
                    row.update(saved_to=b.saved_to, third_party_programs=b.third_party_programs, simulation=s.to_dict())
                    if s.tokens_out_raw is not None and p.can_quote:
                        q = p.quote(a.mint, "buy", a.amount)
                        row["quote_tokens"] = q.expected_out
                        row["sim_tokens"] = s.tokens_out_raw / 1e6
                        row["sim_vs_quote_pct"] = (row["sim_tokens"] / q.expected_out - 1) * 100
                except Exception as e:                                          # noqa: BLE001
                    row["error"] = f"{type(e).__name__}: {e}"
                out["simulations"].append(row)
                sim = row.get("simulation", {})
                print(n, payer[:6], "ok" if sim.get("ok") else "FAIL", sim.get("err") or row.get("error", ""), "CU", sim.get("units_consumed"), "tokens_raw", sim.get("tokens_out_raw"),
                      ("sim-vs-quote %+.5f%%" % row["sim_vs_quote_pct"]) if "sim_vs_quote_pct" in row else "")
    print("saved:", _save(f"compare_{a.mint[:8]}_{int(time.time())}.json", _j(out)))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="pbot-tx", description="PAPER-ONLY pump.fun swap tooling: quote/build/simulate. No signing, no sending.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("providers").set_defaults(f=cmd_providers)
    q = sub.add_parser("quote"); q.add_argument("mint"); q.add_argument("side", choices=["buy", "sell"]); q.add_argument("amount", type=float)
    q.set_defaults(f=cmd_quote)
    m = sub.add_parser("mints", help="active, un-graduated Solana pump.fun coins from the public currently-live list")
    m.add_argument("--limit", type=int, default=30); m.set_defaults(f=cmd_mints)
    i = sub.add_parser("info"); i.add_argument("mint"); i.set_defaults(f=cmd_info)
    b = sub.add_parser("build", help="build an UNSIGNED tx and save it as base64")
    b.add_argument("provider"); b.add_argument("mint"); b.add_argument("side", choices=["buy", "sell"]); b.add_argument("amount", type=float)
    b.add_argument("--payer", default=PAPER_PAYER, help="PUBLIC address only (default: the pump.fun wallet)")
    b.add_argument("--slippage", type=float, default=10.0); b.add_argument("--priority-fee", type=float, default=0.00005)
    b.add_argument("--pool", default="pump"); b.set_defaults(f=cmd_build)
    s = sub.add_parser("simulate", help="simulate a saved unsigned tx (sigVerify=false, replaceRecentBlockhash=true)")
    s.add_argument("file"); s.add_argument("--mint"); s.add_argument("--payer"); s.set_defaults(f=cmd_simulate)
    c = sub.add_parser("compare"); c.add_argument("mint"); c.add_argument("--amount", type=float, default=0.01)
    c.add_argument("--simulate", action="store_true"); c.add_argument("--payer"); c.set_defaults(f=cmd_compare)
    a = ap.parse_args(argv)
    P = make_providers()
    try:
        a.f(a, P)
    except ProviderError as e:
        sys.exit(f"{type(e).__name__}: {e}")
    return 0


if __name__ == "__main__":
    main()
