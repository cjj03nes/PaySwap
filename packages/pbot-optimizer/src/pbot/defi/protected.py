"""Protected Farm and Protected Stake for the PAPER DeFi venue (t187u). Paper bookkeeping only: nothing is signed, sent or deployed.

Owner's definition (both products share the first two steps):
  * deposit an asset
  * the asset is swapped and stored as  pr_$USDC($USYC, USDDenomination)  ||  pr_$USDC($USDY, USDDenomination)
  * interest is allocated 30% / 30% / 40%:
      Farm : 30% to the farmer as $pBOT, 30% to the owner's Solana $USDC address, 40% to the principal protection reserves
      Stake: 30% to the farmer as $USDC, 30% to the owner's Solana $USDC address, 40% to the principal protection reserves

Reuse of the PD-VADSM asset storage system (the sibling pdvadsm asset-storage project, package asset_storage): its USDDenomination, its live USYC/USDY
price providers (with the issuer-oracle cross-checks), its Solana mint registry and its decimal quantisation. Its ledger is NOT written:
its record spec is a fixed USYC+USDY basket with a USDY fallback and a hard-coded 25/25/50 split, while this product needs a single-token
backing (USYC or USDY) and 30/30/40. Records live in the DeFi venue's own hash-chained ledger (through Book.record, so the guardrails and the
zeropointLuck hook point stay where they were).

Naming: the DeFi venue already has "stake" (Marinade/Jito liquid staking, unchanged). The new products are "farm" and "pstake" (protected stake).

Backing form rule (deterministic, recorded on every deposit):
  1. --backing usyc|usdy, when given, wins (its live price must be available).
  2. Otherwise the candidates are the tokens whose live price is available (fresh and cross-checked by asset_storage's provider).
     Among them, prefer the one that has a real Jupiter USDC->token route on Solana (the swap could actually be made);
     if none or several qualify, take them in the owner's order: USYC first, then USDY.
  3. No candidate -> the deposit is refused. Nothing is estimated.

$pBOT does not exist yet (no mint, no price): the farmer share of a Farm is recorded in USD with the $pBOT token amount marked unavailable.
Interest is measured (units x backing-price growth since the last accrual) or an explicit input labelled as such. Splits are Decimal and add up
exactly: the farmer and address shares are rounded to 8 decimals; the reserves share is the remainder (40% plus at most 1e-8 of rounding).
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from . import config as C
from .book import Book
from .guardrails import Action
from .net import Net, SourceError
from .swap import SwapEngine, from_raw

STORAGE_DIR = next((C.ROOT.parent / n for n in ("pdvadsm-asset-storage", "pdvadsm/asset-storage") if (C.ROOT.parent / n).is_dir()), C.ROOT.parent / "pdvadsm-asset-storage")
OWNER_USDC_ADDRESS = __import__("os").environ.get("ENCREAZE_TREASURY_USDC_ADDRESS", "").strip()      # owner's Solana $USDC address
SHARE_FARMER_BPS, SHARE_ADDRESS_BPS, SHARE_RESERVES_BPS = 3000, 3000, 4000
KINDS = {"farm": {"prefix": "FM", "protocol": "pbot-farm", "farmer_asset": "$pBOT"},
         "stake": {"prefix": "PS", "protocol": "pbot-pstake", "farmer_asset": "$USDC"}}
BACKINGS = ("USYC", "USDY")                                               # owner's order
DEPOSIT_EVENT, INTEREST_EVENT, WITHDRAW_EVENT = "defi_pr_deposit", "defi_pr_interest", "defi_pr_withdraw"
PBOT_UNAVAILABLE = "unavailable: $pBOT is not launched, so it has no mint and no price; no token amount is invented"
USDC_PAR_NOTE = "USDC counted at 1.00 USD (par assumption, not a measured price)"


def storage():
    """Import the PD-VADSM asset storage modules this venue reuses (prices, denomination, mints, quantisation, USYC history)."""
    if not STORAGE_DIR.is_dir():
        raise SourceError("asset-storage", f"{STORAGE_DIR} not found: the PD-VADSM asset storage system is required for USYC/USDY prices and USDDenomination")
    p = str(STORAGE_DIR)
    if p not in sys.path:
        sys.path.append(p)
    from asset_storage import denomination, history, model, prices, settlement
    return denomination, history, model, prices, settlement


def q_usd(x) -> Decimal:
    return Decimal(storage()[2].q_usd(Decimal(x)))


def q_units(x) -> Decimal:
    return Decimal(storage()[2].q_units(Decimal(x)))


def fmt(x) -> str:
    return format(Decimal(x), "f")


def split_interest(kind: str, amount_usd) -> dict:
    """30% farmer / 30% owner USDC address / 40% principal protection reserves. The three parts add up exactly to the amount."""
    a = q_usd(amount_usd)
    f = q_usd(a * SHARE_FARMER_BPS / 10000)
    u = q_usd(a * SHARE_ADDRESS_BPS / 10000)
    r = a - f - u                                      # reserves: 40% plus the (<= 1e-8) rounding remainder
    if f + u + r != a:
        raise ArithmeticError("interest split does not add up")
    if kind == "farm":
        farmer = {"recipient": "farmer", "share_bps": SHARE_FARMER_BPS, "asset": "$pBOT", "amount_usd": fmt(f), "pbot_amount": None,
                  "pbot_amount_status": PBOT_UNAVAILABLE, "sent": False}
    else:
        farmer = {"recipient": "farmer", "share_bps": SHARE_FARMER_BPS, "asset": "$USDC", "amount_usd": fmt(f), "usdc_amount": fmt(f),
                  "note": USDC_PAR_NOTE, "sent": False}
    return {"farmer": farmer,
            "owner_usdc_address": {"recipient": OWNER_USDC_ADDRESS, "share_bps": SHARE_ADDRESS_BPS, "asset": "$USDC", "amount_usd": fmt(u),
                                   "usdc_amount": fmt(u), "note": USDC_PAR_NOTE, "sent": False},
            "principal_protection_reserves": {"share_bps": SHARE_RESERVES_BPS, "amount_usd": fmt(r),
                                              "rounding_remainder_included_usd": fmt(r - q_usd(a * SHARE_RESERVES_BPS / 10000))},
            "total_usd": fmt(f + u + r)}


class Venue:
    """Protected farm / protected stake on top of a Book. prices: asset_storage price provider (quote(token)); swap_fn: test seam."""

    def __init__(self, book: Book, net: Net, prices=None, swap_fn=None, now=None):
        self.book, self.net = book, net
        self._prices, self._swap_fn = prices, swap_fn
        self.now = now or (lambda: datetime.now(timezone.utc))

    @property
    def prices(self):
        if self._prices is None:
            self._prices = storage()[3].LivePriceProvider()
        return self._prices

    # ---- market data ---------------------------------------------------------------------------------------------------------
    def backing_prices(self) -> tuple[dict, dict]:
        PriceUnavailable = storage()[3].PriceUnavailable
        ok, bad = {}, {}
        for t in BACKINGS:
            try:
                ok[t] = self.prices.quote(t)
            except PriceUnavailable as e:
                bad[t] = e.why
        return ok, bad

    def jupiter_backing_quote(self, token: str, usdc: Decimal) -> dict:
        mint, dec = storage()[4].SOLANA_MINTS[token]
        raw = int((usdc * 10 ** 6).to_integral_value())
        try:
            j = self.net.get(f"{C.JUPITER}/quote", "jupiter-backing", {"inputMint": C.SOLANA_TOKENS["USDC"][0], "outputMint": mint, "amount": raw, "slippageBps": 50})
        except SourceError as e:
            return {"status": "not quoted", "token": token, "reason": e.msg}
        return {"status": "quoted", "token": token, "source": "Jupiter lite-api swap/v1/quote (Solana) USDC -> " + token, "usdc_in": fmt(usdc),
                "units_out": fmt(from_raw(int(j["outAmount"]), dec)), "price_impact_pct": format((Decimal(str(j.get("priceImpactPct", "0"))) * 100).quantize(Decimal("1e-6")), "f"),
                "route": [p["swapInfo"].get("label") for p in j.get("routePlan", [])]}

    def choose_backing(self, usdc: Decimal, forced: str | None) -> dict:
        prices, bad = self.backing_prices()
        quotes: dict = {}
        if forced:
            t = forced.upper()
            if t not in BACKINGS:
                raise ValueError(f"--backing must be one of {[b.lower() for b in BACKINGS]}")
            if t not in prices:
                raise ValueError(f"{t} price unavailable ({bad.get(t)}); refusing: nothing is estimated")
            quotes[t] = self.jupiter_backing_quote(t, usdc)
            return {"token": t, "rule": "explicit --backing", "price": prices[t], "jupiter": quotes, "unavailable": bad}
        cands = [t for t in BACKINGS if t in prices]
        if not cands:
            raise ValueError("neither USYC nor USDY has a live, cross-checked price (" + "; ".join(f"{k}: {v}" for k, v in bad.items()) + "); refusing")
        for t in cands:
            quotes[t] = self.jupiter_backing_quote(t, usdc)
        routable = [t for t in cands if quotes[t]["status"] == "quoted"]
        pool = routable or cands
        tok = pool[0]
        why = ("rule: prefer the candidate with a real Jupiter USDC->token route; " + ("routable: " + ", ".join(routable) if routable else "none routable, so owner's order USYC then USDY"))
        return {"token": tok, "rule": why, "price": prices[tok], "jupiter": quotes, "unavailable": bad}

    # ---- deposit -------------------------------------------------------------------------------------------------------------
    def swap_to_usdc(self, asset: str, amount: Decimal, chain: str) -> dict:
        if asset == "USDC":
            return {"swapped": False, "usdc": amount, "note": "deposit is already USDC: no swap", "sim_ok": True, "sim_kind": "state_recheck", "price_impact_pct": 0.0,
                    "usd_notional": float(amount)}
        r = self._swap_fn(asset, amount, chain) if self._swap_fn else SwapEngine(self.net).run(f"swap {amount} {asset} to USDC on {chain}", simulate=True)
        if not r.best:
            raise SourceError("swap-quote", "no quote source answered for the deposit swap; nothing recorded")
        sim_ok = bool(r.sim.get("ok"))
        if not sim_ok:
            raise ValueError(f"deposit swap simulation failed ({r.sim.get('err') or r.sim.get('reason')}); refusing: nothing recorded")
        out_dec = r.best.out_dec
        sim_out = from_raw(int(r.sim["simulated_out_raw"]), out_dec)
        return {"swapped": True, "usdc": sim_out, "quote_usdc": r.best.out_amount, "best_source": r.best.source, "quotes": {q.source: str(q.out_amount) for q in r.quotes},
                "quote_failures": r.failures, "price_impact_pct": r.price_impact_pct, "sim_ok": sim_ok, "sim_kind": r.sim.get("kind", "tx_simulation"),
                "usd_notional": r.notional_usd or float(sim_out), "route": r.best.route, "sim": {k: v for k, v in r.sim.items() if k != "log_tail"}, "fees": r.fees,
                "chain": chain}

    def plan_deposit(self, kind: str, asset: str, amount, chain: str = "solana", backing: str | None = None) -> dict:
        denomination = storage()[0]
        asset, amount = asset.upper().lstrip("$"), Decimal(str(amount))
        if amount <= 0:
            raise ValueError("amount must be > 0")
        sw = self.swap_to_usdc(asset, amount, chain)
        usdc = q_usd(sw["usdc"])
        if usdc <= 0:
            raise ValueError("swap output is zero")
        b = self.choose_backing(usdc, backing)
        price = Decimal(b["price"].usd)
        units = q_units(usdc / price)
        form = "pr_$USDC($" + b["token"] + ", USDDenomination)"
        action = Action("stake", float(sw["usd_notional"]), chain, KINDS[kind]["protocol"], [asset, "USDC"], True, bool(sw["sim_ok"]), sw["sim_kind"], sw["price_impact_pct"])
        fields = {"product": kind, "depositor": "paper-depositor (no wallet)", "asset_in": asset, "amount_in": fmt(amount), "usdc_principal": fmt(usdc),
                  "denomination": denomination.denominate(usdc).to_dict(), "stored_as": form, "backing_token": b["token"], "backing_rule": b["rule"],
                  "backing_units": fmt(units), "backing_price_usd": fmt(price), "backing_price_source": b["price"].source, "backing_price_asof": b["price"].asof,
                  "backing_price_checks": list(b["price"].checks), "backing_jupiter_quotes": b["jupiter"], "backing_unavailable": b["unavailable"],
                  "backing_note": "backing units are an accounting allocation at the issuer NAV price (asset_storage convention): no USYC/USDY is bought or moved",
                  "swap": {k: (fmt(v) if isinstance(v, Decimal) else v) for k, v in sw.items() if k not in ("usdc", "usd_notional", "sim_ok", "sim_kind")},
                  "interest_split_bps": {"farmer": SHARE_FARMER_BPS, "owner_usdc_address": SHARE_ADDRESS_BPS, "reserves": SHARE_RESERVES_BPS},
                  "owner_usdc_address": OWNER_USDC_ADDRESS, "baseline_price_usd": fmt(price)}
        return {"action": action, "fields": fields, "decision": self.book.decide(action)}

    def deposit(self, plan: dict) -> dict:
        f = plan["fields"]
        return self.book.record(DEPOSIT_EVENT, KINDS[f["product"]]["prefix"], plan["action"], **f)

    # ---- derived state ---------------------------------------------------------------------------------------------------------
    def state(self) -> dict:
        pos: dict[str, dict] = {}
        reserves = {"in_usd": Decimal(0), "topup_usd": Decimal(0)}
        approvals = self.book.approvals()
        for e in self.book.events():
            ev = e["event"]
            if ev == DEPOSIT_EVENT and e.get("status") in ("recorded", "pending_approval", "approved"):
                pos[e["id"]] = {"id": e["id"], "product": e["product"], "opened": e["ts"], "status": "open", "asset_in": e["asset_in"], "amount_in": e["amount_in"],
                                "principal_usdc": Decimal(e["usdc_principal"]), "stored_as": e["stored_as"], "token": e["backing_token"],
                                "units": Decimal(e["backing_units"]), "baseline": Decimal(e["baseline_price_usd"]), "last_accrual": e["ts"],
                                "interest_total_usd": Decimal(0), "approved": e["status"] == "recorded" or e["id"] in approvals}
            elif ev == INTEREST_EVENT and e["target"] in pos:
                p = pos[e["target"]]
                p["interest_total_usd"] += Decimal(e["interest_usd"])
                p["units"] -= Decimal(e.get("units_released", "0"))
                if e.get("baseline_after"):
                    p["baseline"] = Decimal(e["baseline_after"])
                p["last_accrual"] = e["ts"]
                reserves["in_usd"] += Decimal(e["allocation"]["principal_protection_reserves"]["amount_usd"])
            elif ev == WITHDRAW_EVENT and e["target"] in pos:
                pos[e["target"]]["status"] = "withdrawn"
                pos[e["target"]]["withdrawn"] = e["ts"]
                reserves["topup_usd"] += Decimal(e.get("reserve_topup_usd", "0"))
        reserves["available_usd"] = reserves["in_usd"] - reserves["topup_usd"]
        return {"positions": pos, "reserves": reserves}

    def open_position(self, pid: str) -> dict:
        p = self.state()["positions"].get(pid)
        if not p:
            raise ValueError(f"no protected farm/stake position {pid}")
        if p["status"] != "open":
            raise ValueError(f"{pid} is already {p['status']}")
        return p

    def _price_now(self, token: str):
        PriceUnavailable = storage()[3].PriceUnavailable
        try:
            return self.prices.quote(token)
        except PriceUnavailable as e:
            raise ValueError(f"cannot value the {token} backing: {e}. Nothing recorded; pass an explicit --amount-usd (labelled as input) to allocate interest") from e

    # ---- interest --------------------------------------------------------------------------------------------------------------
    def plan_interest(self, pid: str, amount_usd=None, label: str = "") -> dict:
        p = self.open_position(pid)
        if not p["approved"]:
            raise ValueError(f"{pid} is pending approval ('./pbot-defi approve {pid}'): interest does not accrue before approval")
        tok = p["token"]
        if amount_usd is not None:
            amount = q_usd(Decimal(str(amount_usd)))
            if amount < 0:
                raise ValueError("interest amount must be >= 0")
            plan = {"basis": "explicit_input" + (": " + label if label else ""), "source": "explicit input by the operator (not measured)", "units_released": Decimal(0),
                    "baseline_after": p["baseline"], "note": "explicit input is treated as externally earned yield: the backing units are not reduced"}
        else:
            q = self._price_now(tok)
            growth = p["units"] * (Decimal(q.usd) - p["baseline"])
            amount = q_usd(growth) if growth > 0 else Decimal(0)
            released = q_units(growth / Decimal(q.usd)) if growth > 0 else Decimal(0)
            plan = {"basis": "observed_growth", "source": f"{tok} price {q.usd} from {q.source} (asof {q.asof}); baseline {p['baseline']} x {fmt(p['units'])} units",
                    "units_released": released, "baseline_after": Decimal(q.usd) if growth > 0 else p["baseline"], "price_now": Decimal(q.usd),
                    "price_checks": list(q.checks), "window_start": p["last_accrual"], "window_end": self.now().isoformat(timespec="seconds"),
                    "growth_usd_unrounded": str(growth)}
        plan.update({"target": pid, "product": p["product"], "interest_usd": amount, "token": tok})
        plan["allocation"] = split_interest(p["product"], amount) if amount > 0 else None
        return plan

    def record_interest(self, plan: dict) -> dict:
        if plan["interest_usd"] <= 0:
            raise ValueError("no positive interest: nothing to allocate")
        return self.book.ledger.append(INTEREST_EVENT, target=plan["target"], product=plan["product"], interest_usd=fmt(plan["interest_usd"]), basis=plan["basis"],
                                       source=plan["source"], units_released=fmt(plan["units_released"]), baseline_after=fmt(plan["baseline_after"]),
                                       allocation=plan["allocation"], backing_token=plan["token"], note=plan.get("note", ""), sent=False,
                                       window={k: plan.get(k) for k in ("window_start", "window_end")}, price_checks=plan.get("price_checks"),
                                       paper="allocations computed only; nothing was sent")

    # ---- withdrawal --------------------------------------------------------------------------------------------------------------
    def plan_withdraw(self, pid: str) -> dict:
        p = self.open_position(pid)
        if not p["approved"]:
            raise ValueError(f"{pid} is pending approval: approve it first")
        ip = self.plan_interest(pid)
        units, tok = p["units"] - ip["units_released"], p["token"]
        price = ip.get("price_now") or Decimal(self._price_now(tok).usd)
        value = q_usd(units * price)
        principal = p["principal_usdc"]
        short = max(principal - value, Decimal(0))
        res = self.state()["reserves"]
        pending_res = Decimal(ip["allocation"]["principal_protection_reserves"]["amount_usd"]) if ip["allocation"] else Decimal(0)
        avail = max(res["available_usd"] + pending_res, Decimal(0))      # reserves incl. this position's own pending 40% (recorded just before the withdrawal)
        topup = min(short, avail)
        shortfall = short - topup
        return {"target": pid, "product": p["product"], "pending_interest": ip, "principal_usdc": principal, "backing_value_usd": value, "backing_units": units,
                "price_now": price, "reserve_topup_usd": q_usd(topup), "shortfall_usd": q_usd(shortfall), "returned_usdc": q_usd(principal - shortfall),
                "residual_backing_usd": q_usd(max(value - principal, Decimal(0))), "asset_in": p["asset_in"], "amount_in": p["amount_in"]}

    def record_withdraw(self, plan: dict) -> dict:
        out = {}
        if plan["pending_interest"]["interest_usd"] > 0:
            out["interest_event"] = self.record_interest(plan["pending_interest"])
        out["event"] = self.book.ledger.append(
            WITHDRAW_EVENT, target=plan["target"], product=plan["product"], principal_usdc=fmt(plan["principal_usdc"]), returned_usdc=fmt(plan["returned_usdc"]),
            to="depositor (paper: returned as USDC principal, no swap back to " + plan["asset_in"] + ")", backing_value_usd=fmt(plan["backing_value_usd"]),
            backing_price_usd=fmt(plan["price_now"]), reserve_topup_usd=fmt(plan["reserve_topup_usd"]), shortfall_usd=fmt(plan["shortfall_usd"]),
            residual_backing_usd=fmt(plan["residual_backing_usd"]), original_deposit=f"{plan['amount_in']} {plan['asset_in']}", sent=False,
            paper="nothing was sent; withdrawal assumed to return the USDC principal (the owner did not specify withdrawals)")
        return out

    # ---- read-only illustration --------------------------------------------------------------------------------------------------
    def preview(self, kind: str, usd, days: int) -> dict:
        """What the split would have been on a USYC-backed USD amount over the last N days, from the public USYC price-report history. Illustration, not accrual."""
        _, history, _, prices, _ = storage()
        usd = q_usd(Decimal(str(usd)))
        reports = prices.http_json(history.USYC_REPORTS)["data"]
        end = history.usyc_price_at(self.now(), reports)
        start = history.usyc_price_at(self.now() - timedelta(days=days), reports)
        if not start or not end:
            raise ValueError(f"USYC price history does not cover the last {days} days; nothing estimated")
        units = q_units(usd / start["price"])
        growth = q_usd(units * (end["price"] - start["price"]))
        iso = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat()
        return {"basis": "historical illustration (not accrued, not a promise)", "usd_in": fmt(usd), "token": "USYC", "days": days,
                "start": {"price": fmt(start["price"]), "source": start["source"], "timestamp": iso(start["timestamp"])},
                "end": {"price": fmt(end["price"]), "source": end["source"], "timestamp": iso(end["timestamp"])},
                "units": fmt(units), "interest_usd": fmt(growth), "allocation": split_interest(kind, growth) if growth > 0 else None}
