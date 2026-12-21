"""Mark-to-market of PAPER positions against live data: prices, APYs, simulated health factors, accrued interest."""
from __future__ import annotations

import math
from datetime import datetime, timezone

from . import config as C
from .book import Book, accrued_usd
from .lending import Collateral, aave_reserves, find, health_factor, liquidation_drop_pct
from .net import Net
from .yields import llama_pools


def _accrue(usd: float, apy_pct: float, since: str) -> float:
    yrs = max(0.0, (datetime.now(timezone.utc) - datetime.fromisoformat(since)).total_seconds()) / C.SECONDS_PER_YEAR
    return usd * (math.exp(math.log1p(apy_pct / 100) * yrs) - 1)


def mark_all(book: Book, net: Net) -> list[dict]:
    pos = book.positions()
    reserves = aave_reserves(net) if any(p["event"] in ("defi_supply", "defi_borrow") and p["protocol"] == "aave-v3" for p in pos) else []
    out = []
    for p in pos:
        row = {"id": p["id"], "kind": p["event"].replace("defi_", ""), "protocol": p["protocol"], "chain": p["chain"], "opened": p["ts"][:19] + "Z",
               "status": "ok" if p.get("approved") else "PENDING APPROVAL", "usd_open": p["usd"]}
        if p["event"] == "defi_supply" and p["protocol"] == "aave-v3":
            r = find(reserves, p["chain"], p["asset"])
            row.update(asset=f"{p['amount']:g} {p['asset']}", apy_open=p["apy_pct"], apy_now=r.supply_apy_pct if r else None,
                       value_now_usd=round(p["amount"] * r.price_usd, 2) if r else None, interest_accrued_usd=round(_accrue(p["usd"], p["apy_pct"], p["ts"]), 6))
        elif p["event"] == "defi_borrow" and p["protocol"] == "aave-v3":
            cols = []
            for c in p["collateral"]:
                r = find(reserves, p["chain"], c["symbol"])
                cols.append(Collateral(c["symbol"], c["amount"], r.price_usd, r.ltv_pct, r.liq_threshold_pct))
            d = p["debt"]
            rd = find(reserves, p["chain"], d["symbol"])
            debt_now = d["amount"] * rd.price_usd
            hf = health_factor(cols, debt_now)
            sup_int = sum(_accrue(c["amount"] * c["price_open"], c["supply_apy_pct"], p["ts"]) for c in p["collateral"])
            bor_int = _accrue(d["amount"] * d["price_open"], d["borrow_apy_pct"], p["ts"])
            row.update(asset=" + ".join(f"{c['amount']:g} {c['symbol']}" for c in p["collateral"]) + f" -> debt {d['amount']:g} {d['symbol']}",
                       hf_open=p["hf_open"], hf_now=round(hf, 3), liq_drop_pct=round(liquidation_drop_pct(cols, debt_now) or 0, 2),
                       collateral_now_usd=round(sum(c.usd for c in cols), 2), debt_now_usd=round(debt_now, 2), borrow_apy_now=rd.borrow_apy_pct,
                       net_interest_accrued_usd=round(sup_int - bor_int, 6))
        elif p["event"] == "defi_stake" and p.get("pool"):
            pl = next((x for x in llama_pools(net) if x.id == p["pool"]["id"]), None)
            row.update(asset=f"{p['pool']['project']} {p['pool']['chain']} {p['pool']['symbol']}", apy_open=p["apy_pct"], apy_now=round(pl.effective_apy, 3) if pl else None,
                       interest_accrued_usd=round(_accrue(p["usd"], p["apy_pct"], p["ts"]), 6), moved_from=p.get("moved_from"))
        elif p["event"] == "defi_stake":
            row.update(asset=f"{p.get('amount_in', '')} -> {p.get('token_out', '')}", apy_open=p.get("apy_pct"), interest_accrued_usd=round(_accrue(p["usd"], p.get("apy_pct", 0), p["ts"]), 6))
        else:
            row.update(asset="(unmarked: protocol not supported by the marker)")
        out.append(row)
    return out
