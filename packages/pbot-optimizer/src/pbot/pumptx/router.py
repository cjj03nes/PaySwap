"""Router: ask every provider for the same mint/side/amount, capture each failure verbatim, and pick the best."""
from __future__ import annotations

from .anaxer import Anaxer
from .base import Provider
from .pumpagent import PumpAgent
from .pumpdev import PumpDev
from .pumpfun_api import PumpFunApi
from .pumpportal import PumpPortal
from .solana import ReadOnlyRpc
from .types import ProviderError, Quote

# order = display order
PROVIDER_CLASSES = [PumpFunApi, PumpPortal, PumpDev, PumpAgent, Anaxer]


def make_providers(client=None, rpc: ReadOnlyRpc | None = None) -> dict[str, Provider]:
    rpc = rpc or ReadOnlyRpc(client=client)
    return {c.name: c(client=client, rpc=rpc) for c in PROVIDER_CLASSES}


def _rank_key(q: Quote, side: str) -> float:
    # buy: lowest all-in SOL per token wins; sell: highest net SOL per token wins.
    return -q.effective_price_sol if side == "buy" else q.effective_price_sol


def compare(mint: str, side: str, amount: float, providers: dict[str, Provider] | None = None) -> dict:
    providers = providers or make_providers()
    rows, quotes = [], []
    for name, p in providers.items():
        row = {"provider": name, "url": p.url, "keyless": p.keyless, "can_build_unsigned_tx": p.can_build}
        try:
            q = p.quote(mint, side, amount)
            row.update(status="ok", quote=q.to_dict())
            quotes.append((p, q))
        except ProviderError as e:
            row.update(status="no-quote", reason=f"{type(e).__name__}: {e}")
        except Exception as e:                                                   # noqa: BLE001  (network etc.: report, never hide)
            row.update(status="error", reason=f"{type(e).__name__}: {e}")
        rows.append(row)
    best = max(quotes, key=lambda t: _rank_key(t[1], side), default=None)
    buildable = [t for t in quotes if t[0].can_build]
    best_b = max(buildable, key=lambda t: _rank_key(t[1], side), default=None)
    out = {"mint": mint, "side": side, "amount": amount, "unit": "SOL" if side == "buy" else "tokens", "rows": rows,
           "best_overall": best[1].provider if best else None, "best_buildable": best_b[1].provider if best_b else None}
    if best and best_b:
        out["buildable_vs_reference_cost_pct"] = abs(best_b[1].effective_price_sol / best[1].effective_price_sol - 1) * 100
    return out


def render(cmp: dict) -> str:
    L = [f"{cmp['side'].upper()} {cmp['amount']} {cmp['unit']} of {cmp['mint']}", ""]
    hdr = f"{'provider':<11}{'status':<9}{'expected out':>20}{'fees SOL':>12}{'  net SOL':>10}{'  impact%':>9}  {'eff px SOL':>13}  buildable"
    L.append(hdr)
    for r in cmp["rows"]:
        if r["status"] == "ok":
            q = r["quote"]
            tag = " <== BEST" if r["provider"] == cmp["best_overall"] else ""
            tag += " (best buildable)" if r["provider"] == cmp["best_buildable"] and r["provider"] != cmp["best_overall"] else ""
            L.append(f"{r['provider']:<11}{'ok':<9}{q['expected_out']:>16,.4f} {q['out_unit'][:3]:<3}{q['total_fee_sol']:>12.6f}{q['net_sol']:>10.5f}{q['price_impact_pct']:>9.3f}  "
                     f"{q['effective_price_sol']:>13.4e}  {'yes' if r['can_build_unsigned_tx'] else 'no'}{tag}")
        else:
            L.append(f"{r['provider']:<11}{r['status']:<9}{r['reason'][:150]}")
    L.append("")
    L.append(f"best overall: {cmp['best_overall']} | best provider that can build an unsigned tx: {cmp['best_buildable']}")
    return "\n".join(L)
