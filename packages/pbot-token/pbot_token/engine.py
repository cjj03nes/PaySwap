"""The paper $pBOT token: buy, sell, earn from farm, swap (+ price rule, claim conversion, interest accrual, winnings split, market cap).

Every operation is a PLAN first (computed from live public data, nothing written); commit() appends it to this package's own paper ledger.
Plans never touch the optimizer's ledgers or the DeFi ledger. Nothing is signed, sent, minted on-chain or deployed.
See README.md for every interpretation (ASSUMPTION list).
"""
from __future__ import annotations

import hashlib
import json
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from pathlib import Path

from . import config as C
from .ledger import Ledger
from .market import Market, MarketError
from .state import State, D, fmt, fmt_pbot, replay

PBOT = "pBOT"
UNIT_Q = Decimal(1).scaleb(-C.DECIMALS)


class TokenError(ValueError):
    """A refusal or a failed source. Nothing was recorded."""


def q_usd(x) -> Decimal:
    return Decimal(C.storage()[1].q_usd(Decimal(x)))


def q_units(x) -> Decimal:
    return Decimal(C.storage()[1].q_units(Decimal(x)))


def floor_pbot(x) -> Decimal:
    return Decimal(x).quantize(UNIT_Q, rounding=ROUND_DOWN)


def fp(asset: str, x) -> str:
    """Format units: pBOT with 18 decimals, other assets as before."""
    return fmt_pbot(x) if asset == PBOT else fmt(x)


def floor_dec(x, decimals: int) -> Decimal:
    return Decimal(x).quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_DOWN)


def norm_asset(a: str) -> str:
    s = a.strip().lstrip("$")
    if s.lower() == "pbot":
        return PBOT
    return s.upper()


def sdump(x):
    """Decimals -> plain strings, recursively."""
    if isinstance(x, Decimal):
        return fmt(x)
    if isinstance(x, dict):
        return {k: sdump(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [sdump(v) for v in x]
    return x


class Token:
    def __init__(self, ledger_path=None, market: Market | None = None):
        self.ledger = Ledger(ledger_path or C.LEDGER_PATH)
        self.market = market or Market()

    # ---- state -------------------------------------------------------------------------------------------------------------
    def state(self) -> State:
        return replay(self.ledger.records())

    def _price(self, st: State, need: bool = True):
        if st.price_rule:
            return st.price_rule["price_usd"]
        if need:
            raise TokenError("no $pBOT price rule is defined in this pre-t192u ledger: "
                             "set one with 'price --set' or keep USD-denominated claims")
        return None

    def _new_ids(self, st: State, n: int) -> list:
        return [f"L{st.max_lot_no + i + 1:04d}" for i in range(n)]

    def commit(self, plan: dict) -> dict:
        return self.ledger.append(plan["event"], **plan["fields"])

    # ---- definition ----------------------------------------------------------------------------------------------------------
    def plan_init(self) -> dict:
        if self.state().defined:
            raise TokenError("token already defined in this ledger")
        return {"event": "TOKEN_DEFINED", "fields": {
            "name": C.NAME, "symbol": C.SYMBOL, "max_supply": fmt(C.MAX_SUPPLY), "decimals": C.DECIMALS, "decimals_note": C.DECIMALS_NOTE,
            "starting_price_usd": fmt(C.STARTING_PRICE_USD), "starting_price_label": C.STARTING_PRICE_LABEL,
            "starting_price_note": "the owner's defined starting price (t192u), not a market price: $pBOT is not launched. 'price --set' can change it later (scenario input)",
            "features": ["buy", "sell", "earn from farm", "swap", C.PLACEHOLDER_SLOT],
            "principal_protection_contract": "enable principal protection (t193u): $" + str(C.PROTECTION_FEE_USD) + " once per holder -> principal protection reserves; the holder's funds are ring-fenced from trading/gambling. See contracts/",
            "placeholder_slot": "the owner's fifth, unnamed feature ('_____'): PLACEHOLDER, nothing implemented",
            "status": "PAPER MODEL ONLY: not launched, not deployed, no mint address, no on-chain supply",
            "form": "custom Solana token (owner decision t191u): not a pump.fun launch, so pump.fun's fixed 1B supply does not apply",
            "launch": "NOT DONE. Creating the token on-chain / deploying needs the owner's explicit yes at that time"}}

    def plan_price_set(self, price_usd, label: str) -> dict:
        p = D(price_usd)
        if p <= 0:
            raise TokenError("price must be > 0")
        if not label.strip():
            raise TokenError("a label is required (say where this price comes from)")
        return {"event": "PRICE_RULE_SET", "fields": {"price_usd": fmt(p), "label": label, "kind": "explicit operator/scenario input (overrides the price in force)",
                "note": "NOT a market price: $pBOT is not launched, so it has none. The starting price is the owner's $5 (t192u); this input changes the paper price used to convert USD to pBOT units."}}

    # ---- backing -----------------------------------------------------------------------------------------------------------------
    def choose_backing(self, usd: Decimal, forced: str | None) -> dict:
        """Same deterministic rule as the DeFi venue (pbot.defi.protected.choose_backing): --backing wins; else among tokens with a live cross-checked price prefer one
        with a real Jupiter USDC->token route; else the owner's order USYC then USDY. No price -> refused, nothing estimated."""
        PU = self.market.backing_unavailable_exc()
        prices, bad = {}, {}
        for t in C.BACKINGS:
            try:
                prices[t] = self.market.backing_quote(t)
            except PU as e:
                bad[t] = e.why
        jup = {}
        if forced:
            tok = forced.upper()
            if tok not in C.BACKINGS:
                raise TokenError(f"--backing must be one of {[b.lower() for b in C.BACKINGS]}")
            if tok not in prices:
                raise TokenError(f"{tok} price unavailable ({bad.get(tok)}); refusing: nothing is estimated")
            rule = "explicit --backing"
        else:
            cands = [t for t in C.BACKINGS if t in prices]
            if not cands:
                raise TokenError("neither USYC nor USDY has a live, cross-checked price (" + "; ".join(f"{k}: {v}" for k, v in bad.items()) + "); source failure, refusing")
            for t in cands:
                jup[t] = self.market.quote("USDC", t, usd)
            routable = [t for t in cands if jup[t]["status"] == "quoted"]
            tok = (routable or cands)[0]
            rule = "prefer the candidate with a real Jupiter USDC->token route; " + ("routable: " + ", ".join(routable) if routable else "none routable, so owner's order USYC then USDY")
        q = prices[tok]
        price = Decimal(q.usd)
        return {"token": tok, "rule": rule, "units": q_units(usd / price), "baseline_price_usd": price, "price_source": q.source, "price_asof": q.asof,
                "price_checks": list(q.checks), "jupiter_usdc_to_token_quotes": jup, "unavailable": bad,
                "note": "backing units are an accounting allocation at the issuer NAV price (asset_storage convention): no USYC/USDY is bought or moved"}

    def _backing_for(self, usd: Decimal, protect: bool, forced: str | None):
        if not protect:
            return None, None
        b = self.choose_backing(usd, forced)
        return {"token": b["token"], "units": fmt(b["units"]), "baseline_price_usd": fmt(b["baseline_price_usd"])}, b

    def _lot_form(self, asset: str, backing) -> str:
        return f"pr_${asset}({backing['token']}, USDDenomination)" if backing else f"${asset} (unprotected)"

    # ---- buy -------------------------------------------------------------------------------------------------------------------------
    def plan_buy(self, holder: str, pay_asset: str, amount, backing: str | None = None, protect: bool = True) -> dict:
        st = self.state()
        pay = norm_asset(pay_asset)
        if pay not in C.PAY_ASSETS:
            raise TokenError(f"buyer pays with one of {C.PAY_ASSETS}")
        amt = D(amount)
        if amt <= 0:
            raise TokenError("amount must be > 0")
        try:
            spot = self.market.spot_usd(pay)
        except MarketError as e:
            raise TokenError(f"source failed, nothing recorded: {e}") from e
        pay_usd = q_usd(amt * Decimal(spot["usd"]))
        price = self._price(st, need=False)
        units, claim = Decimal(0), pay_usd
        if price is not None:
            units, claim = floor_pbot(pay_usd / price), Decimal(0)
            if units <= 0:
                raise TokenError("amount too small: zero pBOT at the price rule")
            if st.supply + units > C.MAX_SUPPLY:
                raise TokenError(f"max supply: buying {fmt_pbot(units)} pBOT would exceed {fmt_pbot(C.MAX_SUPPLY)} (circulating {fmt_pbot(st.supply)}, room {fmt_pbot(st.remaining_supply())}); refused")
        hp = holder in st.protected          # t193u: holder enabled principal protection -> funds ring-fenced, never in the bet pool
        if hp and not protect:
            raise TokenError(f"holder {holder} has principal protection enabled (t193u): an unprotected buy is refused (their funds are always protected and ring-fenced)")
        protect = protect or hp
        bk, binfo = self._backing_for(pay_usd, protect, backing)
        lot_id = self._new_ids(st, 1)[0]
        lot = {"id": lot_id, "holder": holder, "asset": PBOT, "units": fmt_pbot(units), "claim_usd": fmt(claim), "principal_usd": fmt(pay_usd if protect else 0),
               "entry_price_usd": fmt(price) if price is not None else None, "backing": bk, "origin": "buy",
               "pool_usd": fmt(0 if hp else pay_usd), "held_usd": fmt(pay_usd if hp else 0)}
        fields = {"lot": lot_id, "holder": holder, "pay_asset": pay, "pay_amount": fmt(amt), "pay_usd": fmt(pay_usd), "pay_usd_source": spot["source"], "pay_usd_asof": spot["at"],
                  "usd_price_of_pay_asset": fmt(Decimal(spot["usd"])),
                  "price_rule": ({"price_usd": fmt(price), "label": st.price_rule["label"]} if price is not None else None),
                  "pbot_units": fmt_pbot(units) if price is not None else None,
                  "claim_usd": fmt(claim) if price is None else "0",
                  "status": (("filled at the $pBOT price in force (units = USD paid / price, rounded down to 18 decimals)" if price is not None else
                             "UNPRICED CLAIM: recorded as a USD-denominated $pBOT claim; no pBOT amount is invented (no price rule). Convert after a price rule exists")),
                  "stored_as": self._lot_form(PBOT, bk), "principal_protection": ("on: principal = USD paid" if protect else "off (--unprotected)"),
                  "denomination": C.storage()[0].denominate(pay_usd).to_dict() if protect else None,
                  "backing_detail": sdump(binfo) if binfo else None,
                  "funding": ({"to": "HELD: ring-fenced, principal-protected custody (holder enabled principal protection, t193u)", "amount_usd": fmt(pay_usd), "available_for_bets": False,
                               "note": "NOT added to the prediction-market bet pool: held, principal-protected, not available for trading/gambling/betting"} if hp else
                              {"to": "prediction-market paper bet pool", "amount_usd": fmt(pay_usd), "available_for_bets": True, "note": "full buy amount, no deduction; recorded as AVAILABLE for paper bets. "
                               "This module does not open bets and does not write the optimizer's ledgers."}),
                  "holder_protection_enabled": hp,
                  "deltas": {"pool_usd": fmt(0 if hp else pay_usd), "held_usd": fmt(pay_usd if hp else 0), "supply_units": fmt_pbot(units), "lots": [{"op": "create", "lot": lot}]}}
        return {"event": "BUY", "fields": fields}

    # ---- claims -------------------------------------------------------------------------------------------------------------------------
    def plan_convert_claims(self) -> dict:
        st = self.state()
        price = self._price(st)
        ops, tot, conv, supply = [], Decimal(0), [], st.supply
        for l in st.open_lots():
            if l["asset"] == PBOT and l["units"] == 0 and l["claim_usd"] > 0:
                u = floor_pbot(l["claim_usd"] / price)
                if u <= 0:
                    continue
                if supply + u > C.MAX_SUPPLY:
                    raise TokenError(f"max supply: converting {l['id']} ({fmt_pbot(u)} pBOT) would exceed {fmt_pbot(C.MAX_SUPPLY)}; refused (nothing recorded)")
                supply += u
                tot += u
                ops.append({"op": "convert", "id": l["id"], "units": fmt_pbot(u), "entry_price_usd": fmt(price)})
                conv.append({"lot": l["id"], "claim_usd": fmt(l["claim_usd"]), "pbot_units": fmt_pbot(u)})
        if not ops:
            raise TokenError("no convertible claims")
        return {"event": "CLAIMS_CONVERTED", "fields": {"price_usd": fmt(price), "price_label": st.price_rule["label"], "converted": conv, "minted_units": fmt_pbot(tot),
                "note": "claim lots convert at the price rule in force NOW (their entry price becomes this price)", "deltas": {"supply_units": fmt_pbot(tot), "lots": ops}}}

    # ---- settlement (the stored principal-protection rules) ------------------------------------------------------------------
    def _proceeds(self, st: State, lot: dict, units: Decimal) -> tuple:
        if lot["asset"] == PBOT:
            price = self._price(st)
            return q_usd(units * price), {"basis": "price rule in force (owner's $5 starting price, t192u, or a later explicit price input; not a market price)", "price_usd": fmt(price), "label": st.price_rule["label"]}
        q = self.market.quote(lot["asset"], "USDC", units)
        if q["status"] != "quoted":
            raise TokenError(f"source failed, nothing recorded: Jupiter {lot['asset']}->USDC not quoted: {q.get('reason')}")
        return q_usd(Decimal(q["out_units"])), {"basis": "Jupiter quote asset->USDC (sale proceeds)", "quote": q}

    def _reserve_topup(self, st: State, amount: Decimal) -> tuple:
        """Debit the reserves for 'amount' USD: USD form first, then backing units at live prices. Returns (usd_out, units_out dict, notes)."""
        out_usd = min(max(st.reserves_usd, Decimal(0)), amount)
        left, units_out, notes = amount - out_usd, {}, []
        PU = self.market.backing_unavailable_exc()
        for t in C.BACKINGS:
            if left <= 0:
                break
            held = st.reserves_units.get(t, Decimal(0))
            if held <= 0:
                continue
            try:
                p = Decimal(self.market.backing_quote(t).usd)
            except PU as e:
                notes.append(f"{t} held by reserves but unpriced ({e.why}): not used")
                continue
            take_val = min(held * p, left)
            units_out[t] = q_units(take_val / p)
            out_usd += take_val
            left -= take_val
        return q_usd(out_usd), units_out, notes

    def settle(self, st: State, lot: dict, sell_units: Decimal, proceeds: Decimal) -> dict:
        """Owner's t185u rules. Loss (proceeds < principal): user gets the principal as USDC from the backing; the sale proceeds go to the reserves.
        Gain (proceeds > principal): user gets the proceeds; the reserves get the principal backing. Flat = gain with zero gain.
        Principal and backing are pro rata to the units sold. Returns amounts + the ledger deltas for the reserves and the lot."""
        full = sell_units == lot["units"]
        frac = sell_units / lot["units"]
        principal = lot["principal_usd"] if full else q_usd(lot["principal_usd"] * frac)
        bk = lot["backing"]
        b_units = (bk["units"] if full else q_units(bk["units"] * frac)) if bk else Decimal(0)
        proceeds = q_usd(proceeds)
        outcome = "loss" if proceeds < principal else ("gain" if proceeds > principal else "flat")
        S = {"outcome": outcome, "principal_usd": principal, "sale_proceeds_usd": proceeds, "backing_units": b_units, "backing_token": bk["token"] if bk else None,
             "reserves_usd_in": Decimal(0), "reserves_usd_out": Decimal(0), "reserves_units_in": {}, "reserves_units_out": {}, "shortfall_usd": Decimal(0), "notes": []}
        if not bk:
            S.update(user_receives_usd=proceeds, user_receives_form="sale proceeds (unprotected lot: no principal, no backing)")
            S["outcome"] = "unprotected"
            return S
        tok = bk["token"]
        if outcome == "loss":
            PU = self.market.backing_unavailable_exc()
            try:
                price_now = Decimal(self.market.backing_quote(tok).usd)
            except PU as e:
                raise TokenError(f"source failed, nothing recorded: cannot value the {tok} backing for the loss payout: {e}") from e
            value = q_usd(b_units * price_now)
            paid = min(principal, value)
            short = q_usd(principal - paid)
            from_res = Decimal(0)
            if short > 0:
                from_res, S["reserves_units_out"], notes = self._reserve_topup(st, short)
                from_res = min(from_res, short)
                S["reserves_usd_out"] = min(max(st.reserves_usd, Decimal(0)), from_res)
                S["notes"] += notes
            S["shortfall_usd"] = q_usd(short - from_res)
            user_units = q_units(b_units * paid / value) if value > 0 else Decimal(0)
            rest = b_units - user_units
            conv = self.market.backing_to_usdc(tok, user_units) if user_units > 0 else None
            S.update(user_receives_usd=q_usd(paid + from_res), user_receives_form="$USDC principal (from the backing" + (" + reserves top-up)" if from_res > 0 else ")"),
                     from_backing_usd=q_usd(paid), from_reserves_usd=q_usd(from_res), backing_price_now=price_now, backing_value_usd=value,
                     user_backing_units_converted=user_units, conversion_to_usdc=conv)
            S["reserves_usd_in"] = proceeds
            if rest > 0:
                S["reserves_units_in"][tok] = rest
        else:
            S.update(user_receives_usd=proceeds, user_receives_form="sale proceeds", gain_over_principal_usd=q_usd(proceeds - principal))
            S["reserves_units_in"][tok] = b_units
            if outcome == "flat":
                S["notes"].append("sale proceeds equal principal: treated as a gain with zero gain (user gets proceeds, reserves get the principal backing)")
        return S

    def _release(self, lot: dict, sell: Decimal) -> tuple:
        """(pool_usd, held_usd) of the lot that leave with 'sell' units: all of it on a full sale, else pro rata."""
        if sell == lot["units"]:
            return lot["pool_usd"], lot["held_usd"]
        frac = sell / lot["units"]
        return min(q_usd(lot["pool_usd"] * frac), lot["pool_usd"]), min(q_usd(lot["held_usd"] * frac), lot["held_usd"])

    def _payer(self, lot: dict, sell: Decimal, proceeds: Decimal) -> tuple:
        """(held custody released, cash drawn from the bet pool). A ring-fenced lot's pBOT sale proceeds are paid from ITS OWN held custody first;
        only the part above the custody (a gain) is paid by the treasury pool. An ordinary lot is paid entirely from the pool (as before t193u)."""
        _, held_rel = self._release(lot, sell)
        if lot["asset"] != PBOT:
            return held_rel, Decimal(0)
        return held_rel, proceeds - min(proceeds, held_rel)

    def _settle_deltas(self, S: dict, lot: dict, sell_units: Decimal, extra: dict | None = None) -> dict:
        fu = lambda x: fp(lot["asset"], x)
        ru = {}
        for t, u in S["reserves_units_in"].items():
            ru[t] = ru.get(t, Decimal(0)) + u
        for t, u in S["reserves_units_out"].items():
            ru[t] = ru.get(t, Decimal(0)) - u
        d = {"reserves_usd": fmt(S["reserves_usd_in"] - S["reserves_usd_out"]), "reserves_units": {t: fmt(u) for t, u in ru.items()},
             "lots": [{"op": "reduce", "id": lot["id"], "units": fu(sell_units), "principal_usd": fmt(S["principal_usd"]), "backing_units": fmt(S["backing_units"]),
                       "pool_usd": fmt(self._release(lot, sell_units)[0]), "held_usd": fmt(self._release(lot, sell_units)[1])}]}
        if extra:
            d.update(extra)
        return d

    def _pick_units(self, lot: dict, units) -> Decimal:
        if lot["units"] <= 0:
            raise TokenError(f"{lot['id']} is an unpriced USD claim, not pBOT units: set a price rule and run convert-claims first (nothing is sold at an invented price)")
        if units in (None, "all"):
            return lot["units"]
        u = D(units)
        dec = C.DECIMALS if lot["asset"] == PBOT else C.SOLANA_TOKENS[lot["asset"]][1]
        if u <= 0 or u > lot["units"] or u != floor_dec(u, dec):
            raise TokenError(f"units must be > 0, <= {fp(lot['asset'], lot['units'])} and have at most {dec} decimals")
        return u

    def _lot(self, st: State, lot_id: str) -> dict:
        l = st.lots.get(lot_id)
        if not l:
            raise TokenError(f"no lot {lot_id}")
        if l["status"] != "open":
            raise TokenError(f"{lot_id} is closed")
        return l

    # ---- sell ----------------------------------------------------------------------------------------------------------------------------
    def plan_sell(self, lot_id: str, units=None, event: str = "SELL", proceeds_cap=None) -> dict:
        st = self.state()
        lot = self._lot(st, lot_id)
        sell = self._pick_units(lot, units)
        proceeds, basis = self._proceeds(st, lot, sell)
        capped = None
        if proceeds_cap is not None and proceeds > proceeds_cap:
            capped = {"gain_unpaid_usd": fmt(proceeds - proceeds_cap), "full_proceeds_usd": fmt(proceeds), "paid_proceeds_usd": fmt(proceeds_cap),
                      "reason": "holder accepted a capped exit (--accept-capped-gain): the bet pool did not hold enough cash to pay the gain; the unpaid gain is RECORDED here, principal is unaffected"}
            proceeds = proceeds_cap
        pbot = lot["asset"] == PBOT
        held_rel, pool_need = self._payer(lot, sell, proceeds)
        if pbot and st.pool_usd < pool_need:
            raise TokenError(f"insufficient paper treasury cash: {fmt(pool_need)} USD of the sale proceeds must come from the bet pool > available {fmt(st.pool_usd)} USD (the rest is assumed deployed/unavailable)")
        S = self.settle(st, lot, sell, proceeds)
        d = self._settle_deltas(S, lot, sell, {"pool_usd": fmt(-pool_need) if pbot else "0", "held_usd": fmt(-held_rel), "supply_units": fmt_pbot(-sell) if pbot else fmt_pbot(0)})
        fields = {"lot": lot_id, "holder": lot["holder"], "asset": lot["asset"], "units_sold": fp(lot["asset"], sell), "proceeds_basis": basis, "settlement": sdump(S),
                  "payer_of_proceeds": ((("the lot's own HELD (ring-fenced) custody first, then the treasury pool for any amount above it" if held_rel > 0 else
                                         "paper token treasury (bet pool)") + ": the holder returns pBOT, the units are burned from circulation") if pbot else "market (Jupiter quote)"),
                  "custody": {"held_released_usd": fmt(held_rel), "paid_from_held_usd": fmt(min(proceeds, held_rel)) if pbot else "0", "paid_from_bet_pool_usd": fmt(pool_need) if pbot else "0"},
                  "deltas": d}
        if capped:
            fields["capped_gain"] = capped
        if lot["backing"] is not None and lot["holder"] in st.protected:
            paid = S["user_receives_usd"]
            fields["guarantee"] = {"principal_usd": fmt(S["principal_usd"]), "user_receives_usd": fmt(paid), "at_least_principal": paid >= S["principal_usd"] or S["outcome"] == "flat",
                                   "uncovered_shortfall_usd": fmt(S["shortfall_usd"]),
                                   "rule": "t185u settlement: loss -> principal as USDC from the backing (reserves top up a short backing, any uncovered part is recorded); gain/flat -> sale proceeds, reserves get the principal backing"}
        return {"event": event, "fields": fields}

    # ---- swap ----------------------------------------------------------------------------------------------------------------------------
    def plan_swap(self, lot_id: str, to_asset: str, units=None, backing: str | None = None) -> dict:
        st = self.state()
        lot = self._lot(st, lot_id)
        to = norm_asset(to_asset)
        if to == lot["asset"]:
            raise TokenError("cannot swap an asset to itself")
        if to != PBOT and to not in C.SOLANA_TOKENS:
            raise TokenError(f"unknown target asset {to}; known: pBOT, " + ", ".join(C.SOLANA_TOKENS))
        sell = self._pick_units(lot, units)
        proceeds, basis = self._proceeds(st, lot, sell)
        from_pbot = lot["asset"] == PBOT
        held_rel, pool_need = self._payer(lot, sell, proceeds)
        if from_pbot and st.pool_usd < pool_need:
            raise TokenError(f"insufficient paper treasury cash: {fmt(pool_need)} USD > available {fmt(st.pool_usd)} USD")
        S = self.settle(st, lot, sell, proceeds)
        R = S["user_receives_usd"]
        gain_side = S["outcome"] in ("gain", "flat", "unprotected")
        legs = {}
        if R <= 0:
            raise TokenError("nothing to swap: the settlement delivers 0 USD")
        if gain_side:
            rule = ("PRICE INCREASE (proceeds >= principal): the asset is swapped to the other asset; principal protection allocated as in a gain "
                    "(reserves receive the principal backing)")
            if not from_pbot and to not in (PBOT, "USDC"):
                q = self.market.quote(lot["asset"], to, sell)
                legs["asset_to_target"] = q
            elif to != PBOT and to != "USDC":
                q = self.market.quote("USDC", to, R)
                legs["usdc_to_target"] = q
            else:
                q = None
        else:
            rule = ("PRICE DECREASE (proceeds < principal): the principal (USDC, from the backing) is swapped to the other asset; the asset is sold to USDC and "
                    "its proceeds go to the principal protection reserves")
            q = self.market.quote("USDC", to, R) if to not in (PBOT, "USDC") else None
            if q:
                legs["usdc_to_target"] = q
            legs["asset_sold_to_usdc"] = {"usd": fmt(proceeds), **basis}
        if q is not None and q["status"] != "quoted":
            raise TokenError(f"source failed, nothing recorded: Jupiter quote for the target leg not available: {q.get('reason')}")
        tdec = C.DECIMALS if to == PBOT else C.SOLANA_TOKENS[to][1]
        if to == PBOT:
            price = self._price(st)
            out_units = floor_pbot(R / price)
            circ_after = st.supply - (sell if from_pbot else Decimal(0)) + out_units
            if out_units <= 0:
                raise TokenError("amount too small: zero pBOT at the price rule")
            if circ_after > C.MAX_SUPPLY:
                raise TokenError(f"max supply: the swap would take circulating pBOT to {fmt_pbot(circ_after)} > {fmt_pbot(C.MAX_SUPPLY)}; refused")
        elif to == "USDC":
            out_units = floor_dec(R, 6)
        else:
            out_units = floor_dec(Decimal(q["out_units"]), tdec)
        if out_units <= 0:
            raise TokenError("swap output is zero")
        hp = lot["holder"] in st.protected
        protect = lot["backing"] is not None or hp          # a protected holder's new lots are always protected (t193u)
        bk, binfo = self._backing_for(R, protect, backing)
        new_id = self._new_ids(st, 1)[0]
        ring = hp and to == PBOT                             # swapping into pBOT = buying pBOT: a protected holder's money is HELD, not put in the bet pool
        new_lot = {"id": new_id, "holder": lot["holder"], "asset": to, "units": fp(to, out_units), "claim_usd": "0", "principal_usd": fmt(R if protect else 0),
                   "entry_price_usd": fmt(R / out_units), "backing": bk, "origin": f"swap from {lot_id}",
                   "pool_usd": fmt(R if (to == PBOT and not hp) else 0), "held_usd": fmt(R if ring else 0)}
        pool = Decimal(0)
        if from_pbot:
            pool -= pool_need                   # the pBOT sale proceeds are paid from the lot's held custody first, the treasury pool for the rest (to the user as the new asset, or to the reserves on a decrease)
        if to == PBOT and not hp:
            pool += R                           # swapping into pBOT = buying pBOT: the money funds the paper bet pool
        supply = (-sell if from_pbot else Decimal(0)) + (out_units if to == PBOT else Decimal(0))
        d = self._settle_deltas(S, lot, sell, {"pool_usd": fmt(pool), "held_usd": fmt(-held_rel + (R if ring else 0)), "supply_units": fmt_pbot(supply)})
        d["lots"].append({"op": "create", "lot": new_lot})
        fields = {"from_lot": lot_id, "to_lot": new_id, "holder": lot["holder"], "from_asset": lot["asset"], "to_asset": to, "units_sold": fp(lot["asset"], sell),
                  "direction": ("increase" if S["outcome"] in ("gain",) else "flat" if S["outcome"] == "flat" else "decrease" if S["outcome"] == "loss" else "unprotected lot (no principal: treated as a gain)"),
                  "rule_applied": rule, "proceeds_basis": basis, "settlement": sdump(S), "legs": sdump(legs), "usd_delivered_to_target_leg": fmt(R),
                  "received": {"asset": to, "units": fp(to, out_units)}, "new_lot_stored_as": self._lot_form(to, bk), "new_lot_principal_usd": fmt(R if protect else 0),
                  "new_backing_detail": sdump(binfo) if binfo else None, "deltas": d}
        return {"event": "SWAP", "fields": fields}


    # ---- enable principal protection (t193u) -------------------------------------------------------------------------------------------------
    def plan_enable_protection(self, holder: str, pay_asset: str = "USDC", backing: str | None = None) -> dict:
        """One-time $20 fee PER HOLDER (not per lot): the fee goes to the principal protection reserves; the holder's pBOT funds are ring-fenced from then on."""
        st = self.state()
        if holder in st.protected:
            raise TokenError(f"holder {holder} already has principal protection enabled (since seq {st.protected[holder]['seq']}): the one-time fee is not charged again")
        pay = norm_asset(pay_asset)
        if pay not in C.PROTECTION_PAY_ASSETS:
            raise TokenError(f"the fee can be paid in one of {C.PROTECTION_PAY_ASSETS}")
        fee = C.PROTECTION_FEE_USD
        if pay == "USDC":
            conv = {"asset": "USDC", "amount": fmt(fee), "usd_per_unit": "1", "usd_source": "par assumption (USDC counted at 1.00 USD, not a measured price)", "rounding_dust_usd": "0"}
        else:
            try:
                spot = self.market.spot_usd("SOL")
            except MarketError as e:
                raise TokenError(f"source failed, nothing recorded (the $20 fee in SOL needs a real SOL price; none is estimated): {e}") from e
            px = Decimal(spot["usd"])
            amt = (fee / px).quantize(Decimal(1).scaleb(-9), rounding=ROUND_UP)      # rounded UP to a lamport so the payment is worth at least $20
            conv = {"asset": "SOL", "amount": fmt(amt), "usd_per_unit": fmt(px), "usd_source": spot["source"], "usd_asof": spot["at"],
                    "usd_value_of_payment": fmt(amt * px), "rounding_dust_usd": fmt(amt * px - fee),
                    "note": "fee in SOL = $20 / the real SOL price, rounded up to 1 lamport (9 decimals); the reserves are credited exactly $20, the sub-lamport dust is not credited"}
        avail = max(st.pool_usd, Decimal(0))
        ops, rows, moved_total, stuck_total = [], [], Decimal(0), Decimal(0)
        for l in st.holder_lots(holder):
            if l["asset"] != PBOT or l["pool_usd"] <= 0:
                continue
            c = l["pool_usd"]
            mv = min(c, avail)
            avail -= mv
            row = {"lot": l["id"], "counted_in_bet_pool_usd": fmt(c), "moved_out_of_bet_pool_into_held_usd": fmt(mv), "not_recallable_usd": fmt(c - mv),
                   "already_deployed_before_enable_usd": fmt(l["deployed_usd"])}
            if l["backing"] is None:
                principal = c + l["deployed_usd"]
                bk, binfo = self._backing_for(principal, True, backing)
                ops.append({"op": "protect", "id": l["id"], "principal_usd": fmt(principal), "backing": bk})
                row["newly_protected"] = {"principal_usd": fmt(principal), "stored_as": self._lot_form(PBOT, bk), "backing_detail": sdump(binfo)}
            if mv > 0:
                ops.append({"op": "ringfence", "id": l["id"], "usd": fmt(mv)})
            moved_total += mv
            stuck_total += c - mv
            rows.append(row)
        rewards = [{"lot": l["id"], "origin": l["origin"], "note": "reward lot (no principal, no cash of the holder's in the pool): stays as it was, still carries price risk"}
                   for l in st.holder_lots(holder) if l["asset"] == PBOT and l["backing"] is None and l["pool_usd"] <= 0]
        fields = {"holder": holder, "fee_usd": fmt(fee), "fee_rule": C.PROTECTION_FEE_NOTE, "fee_scope": "once per holder, covers all of the holder's current and future pBOT buy lots; not refundable; never charged again",
                  "pay_asset": pay, "pay_amount": conv["amount"], "payment_conversion": conv,
                  "fee_allocation": {"to": "principal protection reserves (USD form)", "amount_usd": fmt(fee), "note": "the fee is a fee: it is not part of the holder's principal and is not itself principal-protected"},
                  "funds_already_counted_in_bet_pool": {"lots": rows, "moved_into_held_usd": fmt(moved_total), "not_recallable_usd": fmt(stuck_total),
                      "rule": "every dollar of this holder's buys currently counted as AVAILABLE in the bet pool is moved out of the pool into HELD custody (up to what the pool still has available); "
                              "anything the pool no longer has (already deployed/paid out) cannot be recalled by this model and is recorded as not_recallable, but the lot's principal is still protected by the backing and the reserves"},
                  "reward_lots_unchanged": rewards, "protection_status": "ENABLED: from this seq the holder's funds are never added to the bet pool and cannot be used for trading, gambling, betting or similar",
                  "deltas": {"pool_usd": fmt(-moved_total), "held_usd": fmt(moved_total), "reserves_usd": fmt(fee), "lots": ops}}
        return {"event": "PROTECTION_ENABLED", "fields": fields}

    def plan_use_funds(self, holder: str, amount_usd, purpose: str) -> dict:
        """Gate for ANY use of a holder's funds for trading / gambling / prediction-market bets / similar. Protected holders: always refused. Others: allowed up to what they have in the bet pool."""
        st = self.state()
        p = purpose.strip().lower()
        if p not in C.USE_PURPOSES:
            raise TokenError(f"purpose must be one of {C.USE_PURPOSES}")
        amt = q_usd(D(amount_usd))
        if amt <= 0:
            raise TokenError("amount must be > 0")
        lots = st.holder_lots(holder)
        if not lots and holder not in st.protected:
            raise TokenError(f"holder {holder} has no open lots")
        if holder in st.protected:
            held = sum((l["held_usd"] for l in lots), Decimal(0))
            return {"event": "USE_OF_FUNDS_REFUSED", "fields": {
                "holder": holder, "purpose": p, "amount_usd": fmt(amt), "refused": True,
                "reason": f"principal protection enabled since seq {st.protected[holder]['seq']}: this holder's funds are HELD, principal-protected, and never used for trading, gambling, betting or similar",
                "holder_held_usd": fmt(held), "bet_pool_available_usd_unchanged": fmt(st.pool_usd), "held_usd_unchanged": fmt(st.held_usd)}}
        mine = [l for l in lots if l["pool_usd"] > 0]
        have = min(sum((l["pool_usd"] for l in mine), Decimal(0)), st.pool_usd)
        if amt > have:
            raise TokenError(f"holder {holder} has only {fmt(have)} USD counted in the bet pool; {fmt(amt)} USD refused")
        left, ops = amt, []
        for l in mine:
            u = min(l["pool_usd"], left)
            if u > 0:
                ops.append({"op": "deploy", "id": l["id"], "usd": fmt(u)})
                left -= u
        return {"event": "FUNDS_DEPLOYED", "fields": {
            "holder": holder, "purpose": p, "amount_usd": fmt(amt), "refused": False, "protection": "not enabled for this holder: their pool share can be used",
            "note": "PAPER record only: no bet/trade is opened and the optimizer's ledgers are not written. Funds deployed this way cannot be moved into held custody later (recorded as already deployed)",
            "deltas": {"pool_usd": fmt(-amt), "lots": ops}}}

    def exit_lots(self, holder: str, lot_id: str | None = None) -> list:
        """Ids of the holder's protected open lots (those with principal + backing) that an exit would settle."""
        st = self.state()
        if holder not in st.protected:
            raise TokenError(f"holder {holder} has not enabled principal protection: use 'sell' for ordinary lots")
        ids = [l["id"] for l in st.holder_lots(holder) if l["backing"] is not None and (lot_id is None or l["id"] == lot_id)]
        if not ids:
            raise TokenError("no protected open lot to exit" + (f" matching {lot_id}" if lot_id else ""))
        return ids

    def plan_exit_lot(self, lot_id: str, units=None, accept_capped_gain: bool = False) -> dict:
        """Protected exit/withdrawal of one lot under the t185u settlement rules. The lot's sale proceeds are paid from its OWN held custody first; a GAIN above the custody needs
        treasury pool cash. If the pool cannot cover the gain the exit is REFUSED (nothing recorded, the principal stays protected and held) unless the holder passes
        accept_capped_gain: then the payable amount is held custody + available pool cash, and the unpaid gain is recorded loudly. The principal never depends on the pool."""
        st = self.state()
        lot = self._lot(st, lot_id)
        if lot["holder"] not in st.protected or lot["backing"] is None:
            raise TokenError(f"{lot_id} is not a protected lot of a protected holder")
        sell = self._pick_units(lot, units)
        cap = None
        if lot["asset"] == PBOT:
            proceeds, _ = self._proceeds(st, lot, sell)
            held_rel, pool_need = self._payer(lot, sell, proceeds)
            if pool_need > st.pool_usd:
                if not accept_capped_gain:
                    raise TokenError(f"the gain above the held custody needs {fmt(pool_need)} USD from the bet pool but only {fmt(st.pool_usd)} USD is available: exit refused, nothing recorded "
                                     f"(the principal stays protected and held). Retry later, or pass --accept-capped-gain to exit now with held custody + the pool cash that exists; the unpaid gain is recorded")
                cap = held_rel + max(st.pool_usd, Decimal(0))
        plan = self.plan_sell(lot_id, fp(lot["asset"], sell), event="PROTECTED_EXIT", proceeds_cap=cap)
        return plan

    def protection_status(self, holder: str | None = None) -> dict:
        st = self.state()
        base = {"fee_usd": fmt(C.PROTECTION_FEE_USD), "fee_rule": C.PROTECTION_FEE_NOTE, "scope": "once per holder",
                "bet_pool_available_usd": fmt(st.pool_usd), "held_ring_fenced_usd": fmt(st.held_usd),
                "ring_fence_invariant_ok": st.lots_held_sum() == st.held_usd and st.held_usd >= 0}
        if holder is None:
            return {**base, "protected_holders": {h: {"since_seq": v["seq"], "fee_usd": fmt(v["fee_usd"]), "paid_in": v["pay_asset"]} for h, v in st.protected.items()}}
        lots = st.holder_lots(holder)
        on = holder in st.protected
        rows = [{"lot": l["id"], "asset": l["asset"], "units": fp(l["asset"], l["units"]), "principal_usd": fmt(l["principal_usd"]), "principal_protected": l["backing"] is not None,
                 "counted_in_bet_pool_usd": fmt(l["pool_usd"]), "held_usd": fmt(l["held_usd"]), "origin": l["origin"]} for l in lots]
        risk = [r["lot"] for r in rows if not r["principal_protected"]]
        return {**base, "holder": holder, "protection_enabled": on,
                "since_seq": st.protected[holder]["seq"] if on else None,
                "holder_held_usd": fmt(sum((l["held_usd"] for l in lots), Decimal(0))),
                "holder_still_counted_in_bet_pool_usd": fmt(sum((l["pool_usd"] for l in lots), Decimal(0))),
                "funds_usable_for_trading_or_betting": (not on) and any(l["pool_usd"] > 0 for l in lots),
                "lots": rows, "lots_without_principal_protection (carry price risk)": risk}

    # ---- earn from farm --------------------------------------------------------------------------------------------------------------------
    def plan_farm_credits(self, defi_ledger=None, holder: str | None = None) -> tuple:
        """Read the DeFi paper ledger (read-only) and credit each farm interest event's farmer share ($pBOT) once. Returns (plans, info)."""
        path = Path(defi_ledger or C.DEFI_LEDGER)
        if not path.is_file():
            raise TokenError(f"DeFi ledger not found: {path}")
        st = self.state()
        price = self._price(st, need=False)
        lines = [l for l in path.read_text().splitlines() if l.strip()]
        deposits, plans, skipped = {}, [], []
        supply = st.supply
        nxt = st.max_lot_no
        found = 0
        for line in lines:
            e = json.loads(line)
            if e.get("event") == "defi_pr_deposit":
                deposits[e["id"]] = e
            if e.get("event") != "defi_pr_interest" or e.get("product") != "farm":
                continue
            far = (e.get("allocation") or {}).get("farmer") or {}
            if far.get("asset") != "$pBOT":
                continue
            found += 1
            key = f"{path}#seq{e['seq']}:{hashlib.sha256(line.encode()).hexdigest()[:16]}"
            if key in st.farm_keys:
                skipped.append(key)
                continue
            usd = D(far["amount_usd"])
            if usd <= 0:
                continue
            dep = deposits.get(e["target"], {})
            h = holder or str(dep.get("depositor", "farmer")).split(" (")[0]
            units, claim = Decimal(0), usd
            if price is not None:
                u = floor_pbot(usd / price)
                if u > 0:
                    if supply + u > C.MAX_SUPPLY:
                        raise TokenError(f"max supply: crediting {fmt_pbot(u)} pBOT for {key} would exceed {fmt_pbot(C.MAX_SUPPLY)}; refused")
                    units, claim, supply = u, Decimal(0), supply + u
            nxt += 1
            lot_id = f"L{nxt:04d}"
            lot = {"id": lot_id, "holder": h, "asset": PBOT, "units": fmt_pbot(units), "claim_usd": fmt(claim), "principal_usd": "0",
                   "entry_price_usd": fmt(price) if (price is not None and units > 0) else None, "backing": None, "origin": f"farm {e['target']}"}
            plans.append({"event": "FARM_CREDIT", "fields": {
                "lot": lot_id, "holder": h, "farm_position": e["target"], "source_ledger": str(path), "source_seq": e["seq"], "source_key": key,
                "source_event_ts": e["ts"], "interest_usd_total": e.get("interest_usd"), "interest_basis": e.get("basis"), "farmer_share_bps": far.get("share_bps"),
                "farmer_amount_usd": fmt(usd), "pbot_units": fmt_pbot(units) if units > 0 else None, "claim_usd": fmt(claim),
                "status": ("credited as pBOT at the $pBOT price in force (USD / price, rounded down to 18 decimals)" if units > 0 else
                           ("USD-denominated $pBOT claim: no price rule defined (or amount rounds to 0 units), no pBOT amount invented")),
                "stored_as": "$pBOT (earned reward: unprotected, no principal)",
                "deltas": {"supply_units": fmt_pbot(units), "lots": [{"op": "create", "lot": lot}], "farm_keys": [key]}}})
        return plans, {"ledger": str(path), "lines": len(lines), "farm_pbot_interest_events": found, "already_credited": len(skipped), "to_credit": len(plans)}

    # ---- interest while stored ------------------------------------------------------------------------------------------------------------
    def plan_accrue(self, lot_id: str, amount_usd=None, label: str = "") -> dict:
        st = self.state()
        lot = self._lot(st, lot_id)
        bk = lot["backing"]
        if not bk:
            raise TokenError(f"{lot_id} is unprotected: no backing, no stored interest")
        tok = bk["token"]
        settlement = C.storage()[3]
        if amount_usd is not None:
            amt = q_usd(D(amount_usd))
            if amt <= 0:
                raise TokenError("interest must be > 0")
            basis, released, baseline = f"explicit input{': ' + label if label else ''} (not measured)", Decimal(0), None
            src = "explicit input by the operator"
        else:
            PU = self.market.backing_unavailable_exc()
            try:
                q = self.market.backing_quote(tok)
            except PU as e:
                raise TokenError(f"source failed, nothing recorded: {e}") from e
            growth = bk["units"] * (Decimal(q.usd) - bk["baseline_price_usd"])
            if growth <= 0:
                raise TokenError(f"no positive growth of {tok} since baseline {fmt(bk['baseline_price_usd'])} (now {q.usd}): nothing to allocate")
            amt, released, baseline = q_usd(growth), q_units(growth / Decimal(q.usd)), Decimal(q.usd)
            basis, src = "observed backing price growth", f"{tok} {q.usd} from {q.source}"
        a = settlement.split_interest(amt)
        res = Decimal(a["principal_protection_reserves"]["amount_usd"])
        d = {"reserves_usd": fmt(res), "lots": [{"op": "backing_adjust", "id": lot_id, "units_delta": fmt(-released),
                                                 **({"baseline_price_usd": fmt(baseline)} if baseline is not None else {})}]}
        return {"event": "INTEREST", "fields": {"lot": lot_id, "interest_usd": fmt(amt), "basis": basis, "source": src, "units_released": fmt(released),
                "allocation": sdump(a), "rule": "25% to the owner's Solana $SOL address, 25% to the Solana $USDC address, 50% to the principal protection reserves (t185u)",
                "deltas": d}}

    # ---- winnings (earlier Dec 14 decision) -----------------------------------------------------------------------------------------------
    def plan_winnings(self, profit_usd=None, from_kalshi: bool = False, kalshi_ledger=None) -> dict:
        st = self.state()
        positions = []
        if from_kalshi:
            path = Path(kalshi_ledger or C.KALSHI_LEDGER)
            if not path.is_file():
                raise TokenError(f"optimizer ledger not found: {path}")
            net = Decimal(0)
            for l in path.read_text().splitlines():
                if not l.strip():
                    continue
                e = json.loads(l)
                if e.get("event") == "SETTLE" and e.get("position_id") not in st.distributed and e.get("pnl") is not None:
                    net += D(e["pnl"])
                    positions.append({"position_id": e["position_id"], "outcome": e.get("outcome"), "pnl": e["pnl"], "seq": e["seq"]})
            if not positions:
                raise TokenError("no undistributed SETTLE records in the optimizer ledger")
            profit = net
            src = f"net realised pnl of {len(positions)} settled paper position(s) in {path} (read-only)"
        else:
            if profit_usd is None:
                raise TokenError("give --profit-usd or --from-optimizer-ledger")
            profit, src = D(profit_usd), "explicit input (net realised profit, after fees)"
        if profit <= 0:
            raise TokenError(f"net profit {fmt(profit)} USD is not positive: nothing to distribute (nothing recorded)")
        try:
            sol = self.market.spot_usd("SOL")
        except MarketError as e:
            raise TokenError(f"source failed, nothing recorded: {e}") from e
        cfg_mod, split_mod = C.optimizer_split()
        legs = {l.name: l for l in split_mod.compute_split(cfg_mod.Config(), profit, Decimal(sol["usd"]), None)}
        owner, holders, desk = legs["owner"], legs["pbot_holders"], legs["trading_desk"]
        price = self._price(st, need=False)
        weights = {}
        for l in st.open_lots():
            if l["asset"] == PBOT:
                w = l["claim_usd"] + (l["units"] * price if price is not None else Decimal(0))
                if w > 0:
                    weights[l["holder"]] = weights.get(l["holder"], Decimal(0)) + w
        total_w = sum(weights.values(), Decimal(0))
        credits, ops, supply, nxt, paid = [], [], st.supply, st.max_lot_no, Decimal(0)
        if total_w > 0:
            for h, w in sorted(weights.items()):
                share = q_usd(holders.usd * w / total_w)
                share = min(share, holders.usd - paid)
                if share <= 0:
                    continue
                units, claim = Decimal(0), share
                if price is not None:
                    u = floor_pbot(share / price)
                    if u > 0:
                        if supply + u > C.MAX_SUPPLY:
                            raise TokenError(f"max supply: crediting {fmt_pbot(u)} pBOT to {h} would exceed {fmt_pbot(C.MAX_SUPPLY)}; refused")
                        units, claim, supply = u, Decimal(0), supply + u
                nxt += 1
                lot = {"id": f"L{nxt:04d}", "holder": h, "asset": PBOT, "units": fmt_pbot(units), "claim_usd": fmt(claim), "principal_usd": "0",
                       "entry_price_usd": fmt(price) if (price is not None and units > 0) else None, "backing": None, "origin": "winnings 50% leg"}
                ops.append({"op": "create", "lot": lot})
                credits.append({"holder": h, "weight_usd": fmt(w), "share_usd": fmt(share), "pbot_units": fmt_pbot(units) if units > 0 else None, "claim_usd": fmt(claim), "lot": lot["id"]})
                paid += share
        retained_holders_usd = holders.usd - paid
        pool = profit - owner.usd - desk.usd
        fields = {"profit_usd": fmt(q_usd(profit)), "profit_source": src, "positions": positions, "split_rule": "25% SOL to owner / 50% to token holders as pBOT / 25% USDC to trading desk (Dec 14 decision)",
                  "owner_leg": {"address": C.OWNER_SOL_ADDRESS, "asset": "SOL", "usd": fmt(q_usd(owner.usd)), "sol": fmt(owner.sol) if owner.sol is not None else None, "sol_usd": fmt(Decimal(sol["usd"])),
                                "sol_usd_source": sol["source"], "sent": False},
                  "desk_leg": {"address": C.DESK_USDC_ADDRESS, "asset": "USDC", "usd": fmt(q_usd(desk.usd)), "sent": False},
                  "holders_leg": {"usd": fmt(q_usd(holders.usd)), "credited": credits, "retained_in_pool_usd": fmt(q_usd(retained_holders_usd)),
                                  "note": "credited as pBOT units at the price in force (owner's $5 start unless changed), or as USD-denominated claims in a pre-t192u ledger with no price; pro rata to holdings (units x price + claims)",
                                  "no_holders": total_w == 0},
                  "deltas": {"pool_usd": fmt(pool), "supply_units": fmt_pbot(supply - st.supply), "lots": ops, "distributed_positions": [p["position_id"] for p in positions]}}
        return {"event": "WINNINGS", "fields": fields}

    # ---- views -----------------------------------------------------------------------------------------------------------------------------
    def market_cap(self) -> dict:
        st = self.state()
        if not st.price_rule:
            return {"status": "n/a: pre-t192u ledger with no price rule defined (no price, no market cap)", "circulating_pbot": fmt_pbot(st.supply), "max_supply": fmt_pbot(C.MAX_SUPPLY)}
        try:
            m = self.market.spot_usd("MSOL")
        except MarketError as e:
            raise TokenError(f"source failed: {e}") from e
        p = st.price_rule["price_usd"]
        circ, fd = st.supply * p, C.MAX_SUPPLY * p
        ms = Decimal(m["usd"])
        return {"status": "ok (paper price: the owner's $5 starting price (t192u) or a later explicit price input; $pBOT is not launched, so not a market price)", "price_usd": fmt(p), "price_label": st.price_rule["label"], "msol_usd": fmt(ms), "msol_source": m["source"],
                "circulating_pbot": fmt_pbot(st.supply), "market_cap_usd": fmt(q_usd(circ)), "market_cap_msol": fmt(q_units(circ / ms)),
                "fully_diluted_usd": fmt(q_usd(fd)), "fully_diluted_msol": fmt(q_units(fd / ms))}

    def summary(self) -> dict:
        st = self.state()
        return {"token": {"name": C.NAME, "symbol": C.SYMBOL, "max_supply": fmt_pbot(C.MAX_SUPPLY), "decimals": C.DECIMALS, "decimals_note": C.DECIMALS_NOTE, "defined": st.defined,
                          "launched": False, "mode": "PAPER"},
                "price_rule": ({"price_usd": fmt(st.price_rule["price_usd"]), "label": st.price_rule["label"]} if st.price_rule else None),
                "circulating_pbot": fmt_pbot(st.supply), "room_to_max_supply": fmt_pbot(st.remaining_supply()), "unpriced_claims_usd": fmt(st.claims_usd()),
                "bet_pool_available_usd": fmt(st.pool_usd), "held_ring_fenced_usd": fmt(st.held_usd), "protected_holders": sorted(st.protected),
                "reserves": {"usd_form": fmt(st.reserves_usd), "backing_units": {t: fmt(u) for t, u in st.reserves_units.items() if u != 0}},
                "open_lots": [{"id": l["id"], "holder": l["holder"], "asset": l["asset"], "units": fp(l["asset"], l["units"]), "claim_usd": fmt(l["claim_usd"]), "principal_usd": fmt(l["principal_usd"]),
                               "entry_price_usd": fmt(l["entry_price_usd"]) if l["entry_price_usd"] is not None else None,
                               "backing": ({"token": l["backing"]["token"], "units": fmt(l["backing"]["units"])} if l["backing"] else None), "origin": l["origin"],
                               "counted_in_bet_pool_usd": fmt(l["pool_usd"]), "held_usd": fmt(l["held_usd"])} for l in st.open_lots()],
                "farm_credits_applied": len(st.farm_keys), "ledger_chain_ok": self.ledger.verify_chain(), "ledger_events": st.events}
