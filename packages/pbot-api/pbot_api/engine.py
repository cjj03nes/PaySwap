"""ApiToken: the paper $pBOT engine (the sibling pbot-token project, imported read-only) extended with
  * the four backings of the API (USYC, USDY, OUSG, USDC),
  * protect-backing: the reserves top up a backing whose price fell below its stored value (t186u),
  * reserve interest (25/25/50, the 50% stays in the reserves) and the swap-liquidity assist from the reserves (t195u).
It writes only its own ledger (default ledger/api-paper.jsonl). The token package files are never modified."""
from __future__ import annotations

from decimal import Decimal

from . import config as C
from .market import ApiMarket
from pbot_token import config as TC
from pbot_token.engine import PBOT, Token, TokenError, fp, q_units, q_usd, sdump  # noqa: F401
from pbot_token.state import D, fmt


class ApiToken(Token):
    def __init__(self, ledger_path=None, market=None):
        super().__init__(ledger_path or C.LEDGER_PATH, market or ApiMarket())

    # ---- backing choice: owner's four ---------------------------------------------------------------------------------------------
    def choose_backing(self, usd: Decimal, forced: str | None) -> dict:
        """Pick the backing token (USYC / USDY by default, or the one the caller named) from live, cross-checked prices; refuses when no price source answers."""
        PU = self.market.backing_unavailable_exc()
        prices, bad = {}, {}
        pool = C.BACKINGS if forced else C.DEFAULT_BACKINGS
        for t in pool:
            try:
                prices[t] = self.market.backing_quote(t)
            except PU as e:
                bad[t] = e.why
        jup = {}
        if forced:
            tok = forced.upper().lstrip("$")
            if tok not in C.BACKINGS:
                raise TokenError(f"backing must be one of {list(C.BACKINGS)}")
            if tok not in prices:
                raise TokenError(f"{tok} price unavailable ({bad.get(tok)}); refusing: nothing is estimated")
            rule = "explicit backing named by the caller"
        else:
            cands = [t for t in C.DEFAULT_BACKINGS if t in prices]
            if not cands:
                raise TokenError("neither USYC nor USDY has a live, cross-checked price (" + "; ".join(f"{k}: {v}" for k, v in bad.items()) + "); source failure, refusing")
            for t in cands:
                jup[t] = self.market.quote("USDC", t, usd)
            routable = [t for t in cands if jup[t]["status"] == "quoted"]
            tok = (routable or cands)[0]
            rule = "automatic: prefer USYC/USDY with a real Jupiter USDC->token route; " + ("routable: " + ", ".join(routable) if routable else "none routable, so owner's order USYC then USDY")
        q = prices[tok]
        price = Decimal(q.usd)
        return {"token": tok, "rule": rule, "units": q_units(usd / price), "baseline_price_usd": price, "price_source": q.source, "price_asof": q.asof,
                "price_checks": list(q.checks), "jupiter_usdc_to_token_quotes": jup, "unavailable": bad,
                "note": "backing units are an accounting allocation at the quoted NAV price (asset_storage convention): no token is bought or moved"}

    def _reserve_topup(self, st, amount: Decimal) -> tuple:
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
            take = min(held * p, left)
            units_out[t] = q_units(take / p)
            out_usd += take
            left -= take
        return q_usd(out_usd), units_out, notes

    # ---- protect-backing (t186u): reserves top up a backing that fell below its stored value ------------------------------------------
    def plan_protect_backing(self, lot_id: str) -> dict:
        """Plan the reserve top-up when a lot's backing is worth less than its principal; any uncovered part is recorded as a shortfall."""
        st = self.state()
        lot = self._lot(st, lot_id)
        bk = lot["backing"]
        if not bk:
            raise TokenError(f"{lot_id} is not principal-protected: no backing to protect")
        tok = bk["token"]
        PU = self.market.backing_unavailable_exc()
        try:
            q = self.market.backing_quote(tok)
        except PU as e:
            raise TokenError(f"source failed, nothing recorded: {e}") from e
        price = Decimal(q.usd)
        value = q_usd(bk["units"] * price)
        ref = lot["principal_usd"]
        base = {"lot": lot_id, "holder": lot["holder"], "backing_token": tok, "backing_units": fmt(bk["units"]), "backing_price_now": fmt(price), "backing_price_source": q.source,
                "backing_value_usd": fmt(value), "principal_usd": fmt(ref)}
        if value >= ref:
            return {"event": "BACKING_PROTECTION_NOOP", "fields": {**base, "deficit_usd": "0", "noop": True, "note": "the backing is worth at least the principal: no top-up needed (nothing recorded)"}}
        deficit = q_usd(ref - value)
        out_usd, units_out, notes = self._reserve_topup(st, deficit)
        covered = min(out_usd, deficit)
        usd_part = min(max(st.reserves_usd, Decimal(0)), covered)
        # units of the reserves' own backing tokens that actually leave: scale if covered < out_usd (cannot happen: out_usd <= deficit) -> exact
        add_units = q_units(covered / price)
        d = {"reserves_usd": fmt(-usd_part), "reserves_units": {t: fmt(-u) for t, u in units_out.items()},
             "lots": [{"op": "backing_adjust", "id": lot_id, "units_delta": fmt(add_units)}]}
        return {"event": "BACKING_PROTECTION", "fields": {**base, "deficit_usd": fmt(deficit), "covered_by_reserves_usd": fmt(covered), "uncovered_shortfall_usd": fmt(q_usd(deficit - covered)),
                "backing_units_added": fmt(add_units), "reserve_debits": {"usd_form": fmt(usd_part), "units": sdump(units_out)}, "notes": notes,
                "rule": "t186u: if a backing token is worth less than its value at store time, the principal protection reserves top the backing up; any uncovered part is recorded as a shortfall",
                "deltas": d}}

    # ---- reserves --------------------------------------------------------------------------------------------------------------------
    def plan_reserve_interest(self, amount_usd, label: str = "") -> dict:
        """Plan a reserve-interest allocation (25% owner SOL / 25% owner USDC / 50% reserves) from an explicit operator amount; computed only."""
        if amount_usd is None:
            raise TokenError("reserve interest must be given explicitly (it is not observable from public data)")
        amt = q_usd(D(amount_usd))
        if amt <= 0:
            raise TokenError("interest must be > 0")
        a = TC.storage()[3].split_interest(amt)
        res = Decimal(a["principal_protection_reserves"]["amount_usd"])
        return {"event": "RESERVE_INTEREST", "fields": {"interest_usd": fmt(amt), "basis": "explicit input" + (f": {label}" if label else "") + " (not measured)", "allocation": sdump(a),
                "rule": "reserve interest: 25% to the owner's Solana $SOL address, 25% to the Solana $USDC address, 50% back into the reserves (t186u)",
                "deltas": {"reserves_usd": fmt(res)}}}

    def plan_liquidity_assist(self, holder: str, target: str, amount_usd, reason: str = "") -> dict:
        """The reserves provide USDC-side liquidity for a swap (t195u). Paper: debits the reserves (USD form first, then backing tokens at live prices)."""
        st = self.state()
        amt = q_usd(D(amount_usd))
        if amt <= 0:
            raise TokenError("amount must be > 0")
        out_usd, units_out, notes = self._reserve_topup(st, amt)
        provided = min(out_usd, amt)
        if provided <= 0:
            raise TokenError("the principal protection reserves hold nothing usable: no liquidity can be provided (reserves are optional)")
        usd_part = min(max(st.reserves_usd, Decimal(0)), provided)
        return {"event": "LIQUIDITY_ASSIST", "fields": {"holder": holder, "target": target, "requested_usd": fmt(amt), "provided_usd": fmt(provided), "unmet_usd": fmt(q_usd(amt - provided)),
                "reason": reason or "swap liquidity", "reserve_debits": {"usd_form": fmt(usd_part), "units": sdump(units_out)}, "notes": notes,
                "note": "PAPER: bookkeeping of what the reserves would provide as swap liquidity; no swap is built or sent",
                "deltas": {"reserves_usd": fmt(-usd_part), "reserves_units": {t: fmt(-u) for t, u in units_out.items()}}}}
