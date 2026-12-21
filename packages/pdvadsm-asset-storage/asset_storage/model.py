"""Core storage model: protected records pr_$asset with default/fallback backing, views, floor, ledger replay.

Everything here is bookkeeping. It never signs, sends, buys or deploys anything; backing "units" are
accounting allocations valued at public NAV/price quotes.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_EVEN, getcontext
from pathlib import Path
from typing import Optional

from .denomination import denominate
from .ledger import Ledger, LedgerError
from .prices import PriceUnavailable, Quote
from .registry import VIEW_TOKENS, load_registry

getcontext().prec = 50
UNIT_QUANT = Decimal("1e-12")   # accounting precision of backing units / token amounts
USD_QUANT = Decimal("1e-8")

# --- The deck's backing specification -------------------------------------------------------------
#   default : pr_$asset($USYC, $USDY, USDDenomination)
#   fallback: pr_$asset($USDY, USDDenomination)
# The deck does not give weights inside the default basket. ASSUMPTION (flagged in the report): equal
# weights across the listed tokens; override with default_weights_bps.
DENOMINATION = "USDDenomination"
DEFAULT_TOKENS = ("USYC", "USDY")
FALLBACK_TOKENS = ("USDY",)
FLOOR_NOTE = ("Principal floor is an accounting record of the USD value deposited. It is not a guarantee: backing tokens "
              "carry issuer, smart-contract, price/depeg and eligibility risk, so backing value can fall below the floor.")


class StorageError(Exception):
    pass


class Dec(Decimal):
    """Decimal that prints in plain fixed notation (so zero shows as 0.00000000, not 0E-8)."""
    def __str__(self):
        return format(self, "f")


def q_units(x: Decimal) -> Decimal:
    return Dec(x.quantize(UNIT_QUANT, rounding=ROUND_HALF_EVEN))


def q_usd(x: Decimal) -> Decimal:
    return Dec(x.quantize(USD_QUANT, rounding=ROUND_HALF_EVEN))


def record_id(asset: str) -> str:
    return "pr_$%s" % asset.upper()


def attached_location(rid: str) -> str:
    return "offchain_ledger:attached_to:%s" % rid


def backing_entry_id(asset: str) -> str:
    return "backedby_$%s" % asset.upper()


def marketcap_id(asset: str) -> str:
    return "marketcap_$%s" % asset.upper()


def make_spec(default_weights_bps: Optional[dict] = None) -> dict:
    n = len(DEFAULT_TOKENS)
    w = dict(default_weights_bps) if default_weights_bps else {t: 10000 // n for t in DEFAULT_TOKENS}
    if default_weights_bps is None:
        w[DEFAULT_TOKENS[0]] += 10000 - sum(w.values())
    if set(w) != set(DEFAULT_TOKENS) or sum(w.values()) != 10000 or any(v <= 0 for v in w.values()):
        raise StorageError("default weights must cover exactly %s, be > 0 and sum to 10000 bps" % (list(DEFAULT_TOKENS),))
    return {
        "default": {"tokens": list(DEFAULT_TOKENS), "denomination": DENOMINATION, "weights_bps": w},
        "fallback": {"tokens": list(FALLBACK_TOKENS), "denomination": DENOMINATION, "weights_bps": {"USDY": 10000}},
    }


@dataclass
class Record:
    id: str
    asset: str
    holder: dict
    spec: dict
    price_ref: dict
    quantity: Decimal = Decimal(0)
    floor_usd: Decimal = Decimal(0)
    active: str = "default"
    units: dict = field(default_factory=dict)
    deposits: list = field(default_factory=list)
    last_asset_price: Optional[Decimal] = None
    last_asset_price_source: str = ""
    switches: int = 0
    # on-chain side: the pr_$asset token (1 token per unit of stored asset, paper bookkeeping)
    onchain_units: Decimal = Decimal(0)
    onchain_sales: list = field(default_factory=list)
    # off-chain side: the backedby_$asset / marketcap_$asset ledger entry (the Treasury-backed units in `units`)
    backing_attached: bool = True
    backing_location: str = ""
    moves: int = 0
    realized_profit_usd: Decimal = Decimal(0)       # sum of positive realized spreads (arbitrage profit events)
    realized_net_spread_usd: Decimal = Decimal(0)   # sum of all realized spreads, negatives included
    last_spread_usd: Optional[Decimal] = None
    settled: bool = False
    settled_units: Decimal = Decimal(0)          # pr units whose sale has been settled
    settlements: list = field(default_factory=list)
    store_prices: dict = field(default_factory=dict)       # token -> price recorded when the backing was stored
    reference_usd: Decimal = Decimal(0)                    # backing value at store time (plus later deposits), the protection reference
    protection_added: dict = field(default_factory=dict)   # token -> units added by reserve top-ups
    protection_events: list = field(default_factory=list)
    interest_baseline: dict = field(default_factory=dict)   # token -> price at last interest accrual (or allocation)
    allocated_interest_usd: Decimal = Decimal(0)


@dataclass
class State:
    records: dict = field(default_factory=dict)
    flags: dict = field(default_factory=dict)          # token -> {"available": bool, "reason": str, "seq": int}
    last_known: dict = field(default_factory=dict)     # token -> {"usd": Decimal, "source": str, "seq": int}
    reserves: object = None


def replay(events: list) -> State:
    from .settlement import Reserves, apply_reserve_event
    st = State()
    st.reserves = Reserves()
    for ev in events:
        t, d, seq = ev["type"], ev["data"], ev["seq"]
        if t == "STORE":
            rid = d["record_id"]
            r = st.records.get(rid)
            if r is None:
                r = Record(rid, d["asset"], d["holder"], d["spec"], d["price_ref"])
                st.records[rid] = r
            r.quantity += Decimal(d["quantity"])
            r.onchain_units += Decimal(d["quantity"])
            if not r.backing_location:
                r.backing_location = attached_location(rid)
            r.deposits.append({"seq": seq, "ts": ev["ts"], "quantity": d["quantity"], "asset_price_usd": d["asset_price_usd"],
                               "price_source": d["price_source"], "deposit_value_usd": d["deposit_value_usd"]})
            r.last_asset_price, r.last_asset_price_source = Decimal(d["asset_price_usd"]), d["price_source"]
        elif t == "PRINCIPAL_FLOOR":
            st.records[d["record_id"]].floor_usd = Decimal(d["floor_usd"])
        elif t == "BACKING_ALLOCATED":
            r = st.records[d["record_id"]]
            r.active = d["backing_kind"]
            r.reference_usd += Decimal(d["value_usd"])
            for c in d["components"]:
                r.units[c["token"]] = r.units.get(c["token"], Decimal(0)) + Decimal(c["units"])
                st.last_known[c["token"]] = {"usd": Decimal(c["price_usd"]), "source": c["price_source"], "seq": seq}
                r.interest_baseline.setdefault(c["token"], Decimal(c["price_usd"]))
                r.store_prices.setdefault(c["token"], Decimal(c["price_usd"]))
        elif t == "BACKING_SWITCHED":
            r = st.records[d["record_id"]]
            r.active, r.units, r.switches = d["to"], {c["token"]: Decimal(c["units"]) for c in d["components"]}, r.switches + 1
            for c in d["components"]:
                st.last_known[c["token"]] = {"usd": Decimal(c["price_usd"]), "source": c["price_source"], "seq": seq}
                r.store_prices[c["token"]] = Decimal(c["price_usd"])
                r.interest_baseline[c["token"]] = Decimal(c["price_usd"])
            for c in d.get("released", []):
                if c.get("price_basis") == "live":
                    st.last_known[c["token"]] = {"usd": Decimal(c["price_usd"]), "source": c["price_source"], "seq": seq}
        elif t == "PRICE_OBSERVED":
            r = st.records[d["record_id"]]
            r.last_asset_price, r.last_asset_price_source = Decimal(d["price_usd"]), d["price_source"]
        elif t == "PR_TOKEN_SOLD":
            r = st.records[d["record_id"]]
            u = Decimal(d["units"])
            if u > r.onchain_units:
                raise LedgerError("PR_TOKEN_SOLD at seq %d sells more than the on-chain units outstanding" % seq)
            r.onchain_units -= u
            r.onchain_sales.append({"seq": seq, "ts": ev["ts"], "units": d["units"], "price_usd": d["price_usd"], "proceeds_usd": d["proceeds_usd"]})
        elif t == "BACKING_CARRIED":
            r = st.records[d["record_id"]]
            held = {c["token"]: Decimal(c["units"]) for c in d["components"]}
            if held != r.units or r.backing_attached:
                raise LedgerError("BACKING_CARRIED at seq %d must carry detached backing with unchanged units" % seq)
            r.backing_location = d["to"]
        elif t == "ARBITRAGE_SPREAD":
            r = st.records[d["record_id"]]
            r.moves += 1
            r.last_spread_usd = Decimal(d["spread_usd"])
            r.realized_net_spread_usd += Decimal(d.get("realized_spread_usd", d["spread_usd"]))
            if d.get("arbitrage_profit_usd") is not None:      # legacy events written before t185u
                r.realized_profit_usd += Decimal(d["arbitrage_profit_usd"])
        elif t == "BACKING_DETACHED":
            r = st.records[d["record_id"]]
            held = {c["token"]: Decimal(c["units"]) for c in d["components"]}
            if held != r.units:
                raise LedgerError("BACKING_DETACHED at seq %d changes the backing units (it must carry them unchanged)" % seq)
            r.backing_attached, r.backing_location = False, d["to"]
        elif t == "SETTLEMENT":
            r = st.records[d["record_id"]]
            r.settled_units += Decimal(d.get("units_sold", 0))
            r.settled = r.settled_units >= r.quantity
            for tok, u in d.get("backing_units_leaving_record", {}).items():
                if tok in r.units:
                    r.units[tok] = r.units[tok] - Decimal(u)
                    if abs(r.units[tok]) < Decimal("1e-9"):
                        r.units[tok] = Decimal(0)
            r.settlements.append({"seq": seq, "outcome": d["outcome"], "user_receives": d["user_receives"], "reserves_receive": d["reserves_receive"]})
            apply_reserve_event(st, t, d, seq)
        elif t == "INTEREST_ALLOCATED":
            r = st.records[d["record_id"]]
            r.allocated_interest_usd += Decimal(d["interest_usd"])
            for tok, p in d.get("baseline_after", {}).items():
                r.interest_baseline[tok] = Decimal(p)
            # interest is distributed, so the backing units shrink by the distributed value (pro rata by component value)
            for c in d.get("units_released", []):
                r.units[c["token"]] = r.units.get(c["token"], Decimal(0)) - Decimal(c["units"])
            apply_reserve_event(st, t, d, seq)
        elif t == "BACKING_PROTECTION":
            r = st.records[d["record_id"]]
            for c in d.get("topup_units", []):
                r.units[c["token"]] = r.units.get(c["token"], Decimal(0)) + Decimal(c["units"])
                r.protection_added[c["token"]] = r.protection_added.get(c["token"], Decimal(0)) + Decimal(c["units"])
            r.protection_events.append({"seq": seq, "covered_usd": d["covered_usd"], "shortfall_usd": d["shortfall_usd"]})
            apply_reserve_event(st, t, d, seq)
        elif t in ("RESERVE_LIQUIDITY_ADDED", "RESERVE_INTEREST_ALLOCATED"):
            apply_reserve_event(st, t, d, seq)
        elif t == "AVAILABILITY":
            st.flags[d["token"]] = {"available": d["available"], "reason": d.get("reason", ""), "seq": seq}
        else:
            raise LedgerError("unknown event type %r at seq %d" % (t, seq))
    return st


class Storage:
    def __init__(self, ledger_path, prices, registry: Optional[dict] = None, quotes=None):
        self.ledger = Ledger(ledger_path)
        self.prices = prices
        self.quotes = quotes
        self.registry = registry or load_registry()

    # ---- state / availability
    def state(self) -> State:
        events = self.ledger.read()
        Ledger.verify_events(events)   # refuse to act on a ledger whose hash chain is broken
        return replay(events)

    def _quote(self, tok: str, st: State) -> Quote:
        fl = st.flags.get(tok)
        if fl and not fl["available"]:
            raise PriceUnavailable(tok, "marked unavailable by operator: %s" % (fl["reason"] or "no reason given"))
        return self.prices.quote(tok)

    def _try_quotes(self, toks, st: State):
        ok, bad = {}, {}
        for t in toks:
            try:
                ok[t] = self._quote(t, st)
            except PriceUnavailable as e:
                bad[t] = e.why
        return ok, bad

    def token_availability(self, st: Optional[State] = None) -> dict:
        st = st or self.state()
        out = {}
        for t in sorted(set(DEFAULT_TOKENS) | set(FALLBACK_TOKENS) | set(VIEW_TOKENS.values())):
            ok, bad = self._try_quotes([t], st)
            out[t] = ({"available": True, **ok[t].to_dict()} if t in ok else {"available": False, "reason": bad[t]})
        return out

    def set_availability(self, tok: str, available: bool, reason: str = "") -> dict:
        if tok not in self.registry["tokens"]:
            raise StorageError("token %r is not in the verified registry" % tok)
        return self.ledger.append("AVAILABILITY", {"token": tok, "available": bool(available), "reason": reason})

    # ---- allocation helpers
    def _allocate(self, spec_kind: dict, value_usd: Decimal, quotes: dict, price_for) -> list:
        comps = []
        for tok in spec_kind["tokens"]:
            share = Decimal(spec_kind["weights_bps"][tok]) / Decimal(10000)
            q = price_for(tok)
            comps.append({"token": tok, "weight_bps": spec_kind["weights_bps"][tok], "units": str(q_units(value_usd * share / q["usd"])),
                          "price_usd": str(q["usd"]), "price_source": q["source"], "price_asof": q.get("asof"), "price_basis": q["basis"]})
        return comps

    @staticmethod
    def _live(quotes: dict):
        def f(tok):
            q = quotes[tok]
            return {"usd": q.usd, "source": q.source, "asof": q.asof, "basis": "live"}
        return f

    def _mixed(self, quotes: dict, st: State):
        """Live quote when available, else the last price this ledger recorded for the token (flagged)."""
        def f(tok):
            if tok in quotes:
                q = quotes[tok]
                return {"usd": q.usd, "source": q.source, "asof": q.asof, "basis": "live"}
            lk = st.last_known.get(tok)
            if lk is None:
                raise StorageError("no live price and no previously recorded price for %s" % tok)
            return {"usd": lk["usd"], "source": lk["source"], "asof": None, "basis": "last_recorded_in_ledger"}
        return f

    # ---- operations
    def store(self, asset: str, quantity, *, price_usd=None, coingecko_id: Optional[str] = None, holder: Optional[dict] = None,
              default_weights_bps: Optional[dict] = None) -> dict:
        asset = asset.upper().lstrip("$")
        qty = Decimal(str(quantity))
        if qty <= 0:
            raise StorageError("quantity must be > 0")
        if (price_usd is None) == (coingecko_id is None):
            raise StorageError("give exactly one of price_usd (user supplied) or coingecko_id (live); no price is ever assumed")
        if coingecko_id:
            aq = self.prices.coingecko_usd(coingecko_id)
            ap, src, ref = aq.usd, aq.source, {"coingecko_id": coingecko_id}
        else:
            ap, src, ref = Decimal(str(price_usd)), "user_supplied", {"user_supplied": True}
        if ap <= 0:
            raise StorageError("asset price must be > 0")
        deposit = q_usd(qty * ap)
        holder = {"account": (holder or {}).get("account"), "wallet": (holder or {}).get("wallet"), "msg_sender": (holder or {}).get("msg_sender")}
        st = self.state()
        rid = record_id(asset)
        existing = st.records.get(rid)
        spec = existing.spec if existing else make_spec(default_weights_bps)
        if existing and existing.settled_units > 0:
            raise StorageError("record %s has settled sales; store into a new record" % rid)
        if existing and not existing.backing_attached:
            raise StorageError("record %s was detached after a price decrease (pr token sold, backing kept separate); "
                               "a top-up would mix attached and detached backing, so use a new record" % rid)
        if existing and default_weights_bps:
            raise StorageError("record %s already exists; its backing spec is fixed" % rid)
        if existing and any(holder[k] and holder[k] != existing.holder.get(k) for k in holder):
            raise StorageError("holder labels differ from the existing record %s" % rid)
        # choose backing: default if every default token is available, else fallback
        dq, dbad = self._try_quotes(spec["default"]["tokens"], st)
        if existing and existing.active == "default" and dbad:
            # top-up while default is down: first move the existing units to fallback so the record is never mixed
            self.switch_backing(rid, "fallback", reason="auto: default backing unavailable at top-up: " + "; ".join("%s (%s)" % kv for kv in dbad.items()))
            st = self.state()
            existing = st.records[rid]
        kind, reason = "default", "default_available"
        quotes = dq
        if existing and existing.active == "fallback":
            kind, reason = "fallback", "record_already_on_fallback"
        if kind == "default" and dbad:
            kind, reason = "fallback", "default_unavailable: " + "; ".join("%s (%s)" % kv for kv in dbad.items())
        if kind == "fallback":
            quotes, fbad = self._try_quotes(spec["fallback"]["tokens"], st)
            if fbad:
                raise StorageError("neither backing is available; refusing to store (fallback: %s)" % fbad)
        comps = self._allocate(spec[kind], deposit, quotes, self._live(quotes))
        new_floor = (existing.floor_usd if existing else Decimal(0)) + deposit
        events = [
            ("STORE", {"record_id": rid, "asset": asset, "quantity": str(qty), "asset_price_usd": str(ap), "price_source": src,
                       "deposit_value_usd": str(deposit), "holder": existing.holder if existing else holder,
                       "spec": spec, "price_ref": existing.price_ref if existing else ref}),
            ("PRINCIPAL_FLOOR", {"record_id": rid, "floor_usd": str(new_floor), "added_usd": str(deposit),
                                 "basis": "USD value of deposit at deposit time (%s)" % src, "guaranteed": False}),
            ("BACKING_ALLOCATED", {"record_id": rid, "backing_kind": kind, "reason": reason, "components": comps,
                                   "value_usd": str(deposit), "denomination": DENOMINATION}),
        ]
        self.ledger.append_many(events)
        return {"record_id": rid, "active_backing": kind, "reason": reason, "deposit_value_usd": str(deposit),
                "principal_floor_usd": str(new_floor), "components": comps}

    def _backing_value(self, r: Record, st: State):
        """USD value of the units held, using live quotes where available, else last-recorded prices (flagged)."""
        toks = list(r.units)
        quotes, bad = self._try_quotes(toks, st)
        price_for = self._mixed(quotes, st)
        comps, total = [], Decimal(0)
        for tok in toks:
            p = price_for(tok)
            val = r.units[tok] * p["usd"]
            total += val
            comps.append({"token": tok, "units": str(r.units[tok]), "price_usd": str(p["usd"]), "value_usd": str(q_usd(val)),
                          "price_source": p["source"], "price_basis": p["basis"], **({"unavailable_reason": bad[tok]} if tok in bad else {})})
        return total, comps, bad

    def switch_backing(self, asset_or_id: str, to: str, *, reason: str = "manual") -> dict:
        if to not in ("default", "fallback"):
            raise StorageError("to must be 'default' or 'fallback'")
        st = self.state()
        r = self._rec(st, asset_or_id)
        if r.active == to:
            return {"record_id": r.id, "switched": False, "active_backing": to, "note": "already on %s backing" % to}
        value, released, _bad = self._backing_value(r, st)
        quotes, bad = self._try_quotes(r.spec[to]["tokens"], st)
        if bad:
            if to == "default":
                raise StorageError("cannot switch to default: %s" % bad)
            # fallback target needs a price: use last recorded only if the operator is forcing a switch
            raise StorageError("cannot switch to fallback: %s" % bad)
        comps = self._allocate(r.spec[to], q_usd(value), quotes, self._live(quotes))
        ev = self.ledger.append("BACKING_SWITCHED", {"record_id": r.id, "from": r.active, "to": to, "reason": reason,
                                "released": released, "released_value_usd": str(q_usd(value)), "components": comps,
                                "denomination": DENOMINATION})
        return {"record_id": r.id, "switched": True, "from": r.active, "to": to, "reason": reason,
                "value_usd": str(q_usd(value)), "components": comps, "seq": ev["seq"]}

    def reconcile(self, only: Optional[str] = None) -> list:
        """Auto-fallback: any record on default whose default tokens are unavailable moves to fallback."""
        out = []
        st = self.state()
        for r in list(st.records.values()):
            if r.active != "default" or (only and r.id != only):
                continue
            _q, bad = self._try_quotes(r.spec["default"]["tokens"], st)
            if not bad:
                continue
            reason = "auto: default backing unavailable: " + "; ".join("%s (%s)" % kv for kv in bad.items())
            try:
                out.append(self.switch_backing(r.id, "fallback", reason=reason))
            except StorageError as e:
                out.append({"record_id": r.id, "switched": False, "error": str(e)})
            st = self.state()
        return out

    def observe_price(self, asset_or_id: str, *, price_usd=None, coingecko_id: Optional[str] = None, threshold_bps: int = 0,
                      sell_fraction_bps: int = 10000, buyer: Optional[str] = None) -> dict:
        """Record a new asset price. On ANY move (increase or decrease, beyond threshold_bps; default any change):
          1. the on-chain token pr_$asset is sold / recirculated (paper: units x new price, nothing settles);
          2. the off-chain backing entry backedby_$asset / marketcap_$asset is NOT sold: it is detached from the token on
             the first move and carried unchanged (same units) in the holder's protected off-chain ledger account;
          3. the dual values are recorded side by side in USDDenomination: on-chain value of pr_$asset (total pr supply x
             new price) and off-chain backing value (Treasury units x real quotes). Their difference is the arbitrage
             spread. If the spread is positive and the pr tokens were actually sold in this move, the realized part is
             recorded as arbitrage profit (gross, before any fees or taxes, none of which are modeled); a zero or
             negative spread is recorded as is and no profit is claimed.
        All events of a move are appended atomically. No reserve is involved."""
        if (price_usd is None) == (coingecko_id is None):
            raise StorageError("give exactly one of price_usd (user supplied) or coingecko_id (live)")
        if not (0 < sell_fraction_bps <= 10000) or threshold_bps < 0:
            raise StorageError("sell_fraction_bps must be in (0,10000] and threshold_bps >= 0")
        st = self.state()
        r = self._rec(st, asset_or_id)
        if coingecko_id:
            aq = self.prices.coingecko_usd(coingecko_id)
            newp, src = aq.usd, aq.source
        else:
            newp, src = Decimal(str(price_usd)), "user_supplied"
        if newp <= 0:
            raise StorageError("price must be > 0")
        prev = r.last_asset_price
        change_bps = q_usd((newp - prev) / prev * 10000)
        direction = "increase" if newp > prev else ("decrease" if newp < prev else "unchanged")
        moved = abs(change_bps) > threshold_bps and direction != "unchanged"
        events = [("PRICE_OBSERVED", {"record_id": r.id, "price_usd": str(newp), "price_source": src, "previous_price_usd": str(prev),
                                      "change_bps": str(change_bps), "direction": direction, "moved": moved})]
        out = {"record_id": r.id, "previous_price_usd": str(prev), "new_price_usd": str(newp), "direction": direction,
               "change_bps": str(change_bps), "moved": moved, "pr_token_sold": None, "backing": None, "dual_value": None}
        if not moved:
            out["note"] = "no move beyond threshold (unchanged price or below threshold): price recorded, no settlement, nothing sold or moved"
            out["settlement"] = {"outcome": "none", "reason": "unchanged price: no settlement"}
            written = self.ledger.append_many(events)
            out["ledger_seqs"] = [e["seq"] for e in written]
            return out
        # --- on-chain side: sell / recirculate pr_$asset
        sell_units = Decimal(0)
        if r.onchain_units > 0:
            sell_units = q_units(r.onchain_units * Decimal(sell_fraction_bps) / Decimal(10000))
            proceeds = q_usd(sell_units * newp)
            events.append(("PR_TOKEN_SOLD", {"record_id": r.id, "token": r.id, "units": str(sell_units), "price_usd": str(newp),
                                             "proceeds_usd": str(proceeds), "mode": "sale_or_recirculation", "buyer": buyer,
                                             "reason": "asset price %s %s bps" % (direction, change_bps),
                                             "settled": False, "note": "paper bookkeeping: no on-chain sale was executed"}))
            out["pr_token_sold"] = {"units": str(sell_units), "price_usd": str(newp), "proceeds_usd": str(proceeds)}
        # --- off-chain side: backing kept separate (detached on first move, carried on later moves), never sold with the token
        value, comps, _bad = self._backing_value(r, st)
        backing_usd = q_usd(value)
        dest = r.backing_location if not r.backing_attached else "offchain_ledger:protected:account=%s" % (r.holder.get("account") or "unassigned")
        bev = {"record_id": r.id, "entry": backing_entry_id(r.asset), "marketcap_entry": marketcap_id(r.asset),
               "from": r.backing_location, "to": dest, "components": comps, "value_usd_before": str(backing_usd),
               "value_usd_after": str(backing_usd), "sold_with_token": False, "denomination": DENOMINATION,
               "reason": "asset price %s: the token is resold/recirculated; the backing is kept and carried separately" % direction}
        events.append(("BACKING_DETACHED" if r.backing_attached else "BACKING_CARRIED", bev))
        out["backing"] = {"entry": backing_entry_id(r.asset), "event": events[-1][0], "location": dest,
                          "units": {c["token"]: c["units"] for c in comps}, "value_usd": str(backing_usd)}
        # --- dual-value record and arbitrage spread (USDDenomination)
        onchain_usd = q_usd(r.quantity * newp)                  # total pr_$asset supply at the new price
        spread = q_usd(onchain_usd - backing_usd)
        fraction = (sell_units / r.quantity) if r.quantity else Decimal(0)
        realized = q_usd(spread * fraction)
        sp = {"record_id": r.id, "direction": direction, "price_usd": str(newp), "previous_price_usd": str(prev), "price_source": src,
              "onchain_value_usd": str(onchain_usd), "onchain_denomination": denominate(onchain_usd).to_dict(),
              "offchain_backing_value_usd": str(backing_usd), "offchain_denomination": denominate(backing_usd).to_dict(),
              "spread_usd": str(spread), "spread_definition": "on-chain value of pr_$asset supply at the new price minus off-chain backing value",
              "units_sold": str(sell_units), "purpose": "reference only: payouts are decided by the SETTLEMENT event (t185u)",
              "backing_price_basis": sorted({c["price_basis"] for c in comps}), "paper": True}
        events.append(("ARBITRAGE_SPREAD", sp))
        out["dual_value"] = {k: sp[k] for k in ("onchain_value_usd", "offchain_backing_value_usd", "spread_usd")}
        # --- settlement (t185u), only when pr_$asset units were actually sold in this move
        if sell_units > 0 and r.settled_units < r.quantity:
            events.append(("SETTLEMENT", self._settle(r, st, sell_units, proceeds, backing_usd, comps, direction)))
            out["settlement"] = events[-1][1]
        elif sell_units == 0:
            out["settlement"] = {"outcome": "none", "reason": "no pr_$asset units left to sell, so nothing to settle"}
        written = self.ledger.append_many(events)
        out["ledger_seqs"] = [e["seq"] for e in written]
        return out


    # ---- t185u: settlement, interest, reserves ------------------------------------------------------
    def _quote_provider(self):
        if self.quotes is None:
            from .settlement import JupiterQuoteProvider
            self.quotes = JupiterQuoteProvider()
        return self.quotes

    def _reserve_prices(self, st: State) -> dict:
        out = {}
        for t in ("USYC", "USDY"):
            try:
                out[t] = self._quote(t, st).usd
            except PriceUnavailable:
                pass
        return out

    def _settle(self, r: Record, st: State, sell_units: Decimal, proceeds: Decimal, backing_usd: Decimal, comps: list, direction: str) -> dict:
        """Build the SETTLEMENT event. Principal = principal floor recorded at store time (pro rata to the units sold)."""
        principal = q_usd(r.floor_usd * sell_units / r.quantity)
        remaining_units = r.quantity - r.settled_units
        frac = min(Decimal(1), sell_units / remaining_units) if remaining_units > 0 else Decimal(1)
        proceeds = q_usd(proceeds)
        held_units = {c["token"]: Decimal(c["units"]) for c in comps}
        price_of = {c["token"]: Decimal(c["price_usd"]) for c in comps}
        basis_of = {c["token"]: c["price_basis"] for c in comps}
        outcome = "loss" if proceeds < principal else ("gain" if proceeds > principal else "flat")
        d = {"record_id": r.id, "outcome": outcome, "direction": direction, "principal_usd": str(principal),
             "principal_basis": "principal floor recorded at store time, pro rata to units sold (%s of %s)" % (sell_units, r.quantity),
             "backing_share_of_remaining": str(frac),
             "sale_proceeds_usd": str(proceeds), "backing_value_usd": str(q_usd(backing_usd * frac)),
             "units_sold": str(sell_units), "paper": True, "funds_moved": False,
             "reserve_inflows": [], "reserve_outflows": [], "shortfall_usd": "0.00000000"}
        portion = {t: q_units(u * frac) for t, u in held_units.items()}
        portion_value = sum((portion[t] * price_of[t] for t in portion), Decimal(0))
        if outcome == "loss":
            # user gets principal as $USDC, paid from the backing; the sale proceeds go to the reserves
            paid_from_backing = min(principal, portion_value)
            short = q_usd(principal - paid_from_backing)
            from_reserves = Decimal(0)
            if short > 0:
                from .settlement import reserve_usd_available, plan_reserve_debit
                prices = self._reserve_prices(st)
                avail, _unpriced = reserve_usd_available(st.reserves, prices)
                from_reserves = min(short, max(q_usd(avail), Decimal(0)))
                if from_reserves > 0:
                    loss_debits = plan_reserve_debit(st.reserves, from_reserves, prices)
            shortfall = q_usd(short - from_reserves)
            delivered = q_usd(paid_from_backing + from_reserves)
            # backing units handed to the user (converted to USDC), pro rata by component value
            user_units = {}
            if portion_value > 0:
                for t in portion:
                    user_units[t] = q_units(portion[t] * paid_from_backing / portion_value)
            conv = []
            for t, u in user_units.items():
                if u > 0:
                    q = self._quote_provider().quote_to_usdc(t, u)
                    conv.append({"token": t, "units": str(u), "usd_value_at_backing_price": str(q_usd(u * price_of[t])), **q})
            quoted = [c for c in conv if c["status"] == "quoted"]
            d["user_receives"] = {"recipient": "user", "asset": "$USDC", "amount_usd": str(delivered), "entitlement_usd": str(principal),
                                  "from_backing_usd": str(q_usd(paid_from_backing)), "from_reserves_usd": str(q_usd(from_reserves)),
                                  "conversion_to_usdc": conv,
                                  "usdc_quoted_total": (str(q_usd(sum((Decimal(c["usdc_out"]) for c in quoted), Decimal(0)))) if conv and len(quoted) == len(conv) else None),
                                  "conversion_status": ("quoted" if conv and len(quoted) == len(conv) else "not quoted")}
            if from_reserves > 0:
                d["reserve_outflows"].append({"amount_usd": str(q_usd(from_reserves)), "purpose": "principal protection top-up", "debits": loss_debits})
            d["shortfall_usd"] = str(shortfall)
            # remainder of the backing (interest accrued above principal, if any) stays with the principal backing -> reserves
            rest = []
            for t in portion:
                left = portion[t] - user_units.get(t, Decimal(0))
                if left > 0:
                    rest.append({"token": t, "units": str(left), "price_usd": str(price_of[t]), "price_basis": basis_of[t], "value_usd": str(q_usd(left * price_of[t]))})
            d["reserve_inflows"].append({"form": "usd", "amount_usd": str(proceeds), "source": "pr_$asset sale proceeds",
                                         "note": "recorded in USD; the token form of the proceeds is not specified"})
            if rest:
                d["reserve_inflows"].append({"form": "backing_units", "components": rest, "source": "backing above principal (interest accrued)"})
            d["reserves_receive"] = {"recipient": "principal_protection_reserves", "sale_proceeds_usd": str(proceeds),
                                     "backing_above_principal": rest}
        else:
            # gain (or flat): user receives the sale proceeds; reserves receive the principal backing
            d["user_receives"] = {"recipient": "user", "asset": "sale proceeds (asset amount sold for)", "amount_usd": str(proceeds),
                                  "gain_over_principal_usd": str(q_usd(proceeds - principal))}
            comps_to_res = [{"token": t, "units": str(portion[t]), "price_usd": str(price_of[t]), "price_basis": basis_of[t],
                             "value_usd": str(q_usd(portion[t] * price_of[t]))} for t in portion]
            d["reserve_inflows"].append({"form": "backing_units", "components": comps_to_res, "source": "principal backing"})
            d["reserves_receive"] = {"recipient": "principal_protection_reserves", "principal_backing": comps_to_res,
                                     "principal_backing_value_usd": str(q_usd(portion_value))}
            if outcome == "flat":
                d["note"] = "sale proceeds equal principal: treated as a gain with zero gain (user gets proceeds, reserves get principal backing)"
        d["backing_units_leaving_record"] = {t: str(portion[t]) for t in portion}
        return d

    def accrue_interest(self, asset_or_id: str, *, amount_usd=None, label: str = "", since: Optional[str] = None) -> dict:
        """Allocate interest earned while stored: 25% SOL address, 25% USDC address, 50% reserves.

        Measured interest = sum over held backing tokens of units x (price now - price at the start of the window).
        The window starts at the last accrual, or at store time. With since=<ISO time> the window starts there and the
        start price is the USYC price report in effect then (public history); only USYC has public history here, so if the
        record holds other backing tokens the measurement is refused and an explicit --amount-usd (labelled) is required.
        Interest already distributed is not counted twice because the baseline moves to the current price after each accrual."""
        from .settlement import split_interest
        st = self.state()
        r = self._rec(st, asset_or_id)
        if r.settled:
            raise StorageError("record %s is settled; interest while stored no longer applies" % r.id)
        released, baseline_after, detail = [], {}, []
        if amount_usd is not None:
            amount = q_usd(Decimal(str(amount_usd)))
            if amount < 0:
                raise StorageError("interest amount must be >= 0")
            basis = "explicit_input" + (": " + label if label else "")
            value, comps, _ = self._backing_value(r, st)
            if amount > value:
                raise StorageError("interest input %s exceeds the backing value %s" % (amount, q_usd(value)))
            for c in comps:
                share = (Decimal(c["value_usd"]) / value) if value else Decimal(0)
                released.append({"token": c["token"], "units": str(q_units(amount * share / Decimal(c["price_usd"])))})
                baseline_after[c["token"]] = c["price_usd"]
        else:
            start_prices = dict(r.interest_baseline)
            if since:
                from datetime import datetime, timezone
                from .history import usyc_price_at
                if set(r.units) != {"USYC"}:
                    raise StorageError("--since needs public price history for every held backing token; only USYC has it here "
                                       "(held: %s). Pass an explicit --amount-usd, which is labelled as explicit input." % sorted(r.units))
                when = datetime.fromisoformat(since.replace("Z", "+00:00"))
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
                h = usyc_price_at(when)
                if h is None:
                    raise StorageError("USYC price history does not reach back to %s" % since)
                start_prices["USYC"] = h["price"]
                basis_since = "window starts %s; USYC start price from %s" % (since, h["source"])
            basis = "observed NAV/price growth of held backing tokens" + (" (" + basis_since + ")" if since else " since last accrual")
            amount = Decimal(0)
            for tok, units in r.units.items():
                try:
                    q = self._quote(tok, st)
                except PriceUnavailable as e:
                    raise StorageError("cannot measure interest: %s price unavailable (%s); pass an explicit --amount-usd" % (tok, e.why))
                base_p = start_prices.get(tok)
                if base_p is None:
                    raise StorageError("no baseline price recorded for %s" % tok)
                growth = units * (q.usd - base_p)
                detail.append({"token": tok, "units": str(units), "baseline_price_usd": str(base_p), "current_price_usd": str(q.usd),
                               "price_source": q.source, "growth_usd": str(q_usd(growth))})
                if growth > 0:
                    released.append({"token": tok, "units": str(q_units(growth / q.usd))})
                amount += growth
                baseline_after[tok] = str(q.usd)
            amount = q_usd(amount)
        if amount <= 0:
            return {"record_id": r.id, "interest_usd": str(amount), "basis": basis, "components": detail,
                    "allocated": False, "note": "no positive interest measured; nothing allocated"}
        alloc = split_interest(amount)
        ev = self.ledger.append("INTEREST_ALLOCATED", {"record_id": r.id, "interest_usd": str(amount), "basis": basis, "components": detail,
                                                        "allocation": alloc, "units_released": released, "baseline_after": baseline_after,
                                                        "sent": False, "paper": True})
        return {"record_id": r.id, "interest_usd": str(amount), "basis": basis, "components": detail, "allocation": alloc,
                "units_released_from_backing": released, "seq": ev["seq"], "note": "allocations computed only; nothing is sent"}

    def add_reserve_liquidity(self, *, usdc_usdy=None, usdy=None, usdc_usyc=None, usyc=None, label: str = "") -> dict:
        """Paper: record liquidity put into the reserve swap pairs. Inputs are explicit amounts (no funds move)."""
        credits = []
        for pair_tok, asset, amt in (("USDY", "USDC", usdc_usdy), ("USDY", "USDY", usdy), ("USYC", "USDC", usdc_usyc), ("USYC", "USYC", usyc)):
            if amt is not None:
                v = Decimal(str(amt))
                if v < 0:
                    raise StorageError("liquidity amounts must be >= 0")
                credits.append({"pair_token": pair_tok, "asset": asset, "units": str(v)})
        if not credits:
            raise StorageError("give at least one liquidity amount")
        ev = self.ledger.append("RESERVE_LIQUIDITY_ADDED", {"credits": credits, "label": label or "explicit input", "paper": True})
        return {"credits": credits, "seq": ev["seq"], "reserves": self.reserves()}

    def allocate_reserve_interest(self, *, amount_usd=None, label: str = "") -> dict:
        """Allocate interest earned by the reserves: 25% SOL address, 25% USDC address, 50% back into the reserves.
        Explicit input (labelled). Reserve interest is not auto-measured: swap-pair fee income is not observable here."""
        from .settlement import split_interest
        if amount_usd is None:
            raise StorageError("reserve interest must be given explicitly (--amount-usd); it is not observable from public data here")
        amount = q_usd(Decimal(str(amount_usd)))
        if amount <= 0:
            raise StorageError("reserve interest must be > 0")
        alloc = split_interest(amount)
        ev = self.ledger.append("RESERVE_INTEREST_ALLOCATED", {"interest_usd": str(amount), "basis": "explicit_input" + (": " + label if label else ""),
                                                                "allocation": alloc, "sent": False, "paper": True})
        return {"interest_usd": str(amount), "allocation": alloc, "seq": ev["seq"], "reserves": self.reserves(),
                "note": "allocations computed only; nothing is sent"}

    def reserves(self) -> dict:
        st = self.state()
        return st.reserves.to_dict(self._reserve_prices(st))


    def protect_backing(self, asset_or_id: str) -> dict:
        """t186u: if a backing token (USYC or USDY) is worth less than at store time, the reserves top up the backing.
        Reference = the backing units' value at the prices recorded when they were stored. Any part the reserves cannot
        cover is recorded as an explicit shortfall. Nothing is moved; paper bookkeeping only."""
        from .settlement import reserve_usd_available, plan_reserve_debit
        st = self.state()
        r = self._rec(st, asset_or_id)
        if r.settled:
            raise StorageError("record %s is settled; backing protection applies while stored" % r.id)
        value, comps, bad = self._backing_value(r, st)
        deficits, current = [], Decimal(0)
        reference = r.reference_usd
        for c in comps:
            tok = c["token"]
            base_p = r.store_prices.get(tok, r.interest_baseline.get(tok))
            units = Decimal(c["units"])
            cur_v = units * Decimal(c["price_usd"])
            current += cur_v
            deficits.append({"token": tok, "units": str(units), "store_price_usd": str(base_p), "current_price_usd": c["price_usd"],
                             "price_basis": c["price_basis"], "current_value_usd": str(q_usd(cur_v)),
                             "below_store_value_usd": str(q_usd(max(units * base_p - cur_v, Decimal(0)))) if base_p is not None else "0"})
        deficit = q_usd(max(reference - current, Decimal(0)))
        out = {"record_id": r.id, "reference_value_usd": str(q_usd(reference)), "current_value_usd": str(q_usd(current)),
               "deficit_usd": str(deficit), "components": deficits}
        if deficit <= 0:
            out.update({"protected": False, "note": "backing is not below its value at store time; no top-up needed"})
            return out
        prices = self._reserve_prices(st)
        avail, unpriced = reserve_usd_available(st.reserves, prices)
        covered = min(deficit, max(q_usd(avail), Decimal(0)))
        shortfall = q_usd(deficit - covered)
        debits = plan_reserve_debit(st.reserves, covered, prices) if covered > 0 else []
        topup = []
        if covered > 0:
            # add backing units to the tokens that fell below their store-time value, pro rata to that drop
            tot_drop = sum((Decimal(x["below_store_value_usd"]) for x in deficits), Decimal(0))
            for x in deficits:
                share = (Decimal(x["below_store_value_usd"]) / tot_drop) if tot_drop > 0 else Decimal(0)
                add_val = covered * share
                if add_val > 0:
                    topup.append({"token": x["token"], "units": str(q_units(add_val / Decimal(x["current_price_usd"]))), "value_usd": str(q_usd(add_val))})
        d = {"record_id": r.id, "reference_value_usd": str(q_usd(reference)), "current_value_usd": str(q_usd(current)), "deficit_usd": str(deficit),
             "components": deficits, "covered_usd": str(q_usd(covered)), "shortfall_usd": str(shortfall), "topup_units": topup,
             "reserve_outflows": ([{"amount_usd": str(q_usd(covered)), "purpose": "cover decrease in backing token price", "debits": debits}] if covered > 0 else []),
             "reserves_available_usd": str(q_usd(avail)), "unpriced_reserve_tokens": unpriced, "paper": True}
        ev = self.ledger.append("BACKING_PROTECTION", d)
        out.update({"protected": covered > 0, "covered_usd": d["covered_usd"], "shortfall_usd": d["shortfall_usd"], "topup_units": topup,
                    "reserve_debits": debits, "reserves_available_usd": d["reserves_available_usd"], "seq": ev["seq"]})
        if shortfall > 0:
            out["note"] = "reserves could not cover the full deficit; shortfall recorded"
        return out

    # ---- reads
    def _rec(self, st: State, asset_or_id: str) -> Record:
        rid = asset_or_id if asset_or_id.startswith("pr_$") else record_id(asset_or_id.lstrip("$"))
        if rid not in st.records:
            raise StorageError("no record %s" % rid)
        return st.records[rid]

    def balance(self, asset_or_id: str, *, auto_fallback: bool = True, asset_price_usd=None) -> dict:
        st = self.state()
        r = self._rec(st, asset_or_id)
        applied = None
        if auto_fallback and r.active == "default":
            sw = self.reconcile(only=r.id)
            applied = next((s for s in sw if s["record_id"] == r.id), None)
            if applied and applied.get("switched"):
                st = self.state()
                r = st.records[r.id]
        # regular view: balance(usd amount)
        if asset_price_usd is not None:
            ap, basis = Decimal(str(asset_price_usd)), "caller_supplied"
        elif r.price_ref.get("coingecko_id"):
            try:
                ap, basis = self.prices.coingecko_usd(r.price_ref["coingecko_id"]).usd, "live (CoinGecko)"
            except PriceUnavailable:
                ap, basis = r.last_asset_price, "last_recorded_at_deposit (live price unavailable)"
        else:
            ap, basis = r.last_asset_price, "last_recorded_at_deposit (user supplied)"
        regular = {"view": "balance(usd amount)", "asset": r.asset, "quantity": str(r.quantity), "asset_price_usd": str(ap),
                   "price_basis": basis, "usd_amount": str(q_usd(r.quantity * ap))}
        value, comps, bad = self._backing_value(r, st)
        value = q_usd(value)
        views = {}
        vq, vbad = self._try_quotes(sorted(set(VIEW_TOKENS.values())), st)
        for name, tok in VIEW_TOKENS.items():
            holder_label = r.holder.get({"account": "account", "wallet": "wallet", "msg.sender": "msg_sender"}[name])
            if tok in vq:
                amt = q_units(value / vq[tok].usd)
                views[name] = {"holder": holder_label, "token": "$" + tok, "balance": str(amt), "token_price_usd": str(vq[tok].usd),
                               "price_source": vq[tok].source, "usd_value": str(value), "denomination": denominate(value).to_dict()}
            else:
                views[name] = {"holder": holder_label, "token": "$" + tok, "balance": None, "unavailable_reason": vbad[tok]}
        usdy = views["account"]
        treasury = {"view": "balance($USDY, USDDenomination)", "token": "$USDY", "denomination": DENOMINATION,
                    "usdy_amount": usdy.get("balance"), "usd_denominated": denominate(value).to_dict()}
        floor = r.floor_usd
        status = "AT_FLOOR" if value == q_usd(floor) else ("ABOVE_FLOOR" if value > floor else "BELOW_FLOOR")
        return {
            "record_id": r.id, "asset": r.asset, "holder": r.holder,
            "backing": {"active": r.active, "spec": r.spec[r.active], "components": comps, "value_usd": str(value),
                        "unavailable_tokens": bad, "switches": r.switches},
            "onchain_pr_token": {"token": r.id, "units_held": format(r.onchain_units, "f"), "units_sold_or_recirculated": format(sum((Decimal(s["units"]) for s in r.onchain_sales), Decimal(0)), "f"),
                                 "sales": r.onchain_sales, "last_asset_price_usd": str(r.last_asset_price)},
            "offchain_backing_entry": {"entry": "%s / %s" % (backing_entry_id(r.asset), marketcap_id(r.asset)), "denomination": DENOMINATION,
                                       "attached_to_pr_token": r.backing_attached, "location": r.backing_location,
                                       "backedby_value_usd": str(value), "marketcap_usd": regular["usd_amount"],
                                       "units": {k: str(v) for k, v in r.units.items()}},
            "dual_value": {
                "denomination": DENOMINATION,
                "onchain_pr_value_usd": regular["usd_amount"],
                "offchain_backing_value_usd": str(value),
                "current_spread_usd": str(q_usd(Decimal(regular["usd_amount"]) - value)),
                "moves": r.moves,
                "ledger_realized_net_spread_usd": str(q_usd(r.realized_net_spread_usd)),
                "note": "reference only; payouts follow the settlement rules (see settlements)",
            },
            "settlement": {"settled": r.settled, "settlements": r.settlements, "allocated_interest_usd": str(q_usd(r.allocated_interest_usd)),
                           "backing_units_remaining": {k: str(v) for k, v in r.units.items()}},
            "regular_view": regular,
            "treasury_backed_view": treasury,
            "holder_views": views,
            "principal_floor": {"floor_usd": str(floor), "backing_value_usd": str(value), "headroom_usd": str(q_usd(value - floor)),
                                "status": status, "guaranteed": False, "note": FLOOR_NOTE},
            "auto_fallback_applied": applied,
            "default_available_again": (r.active == "fallback" and not self._try_quotes(r.spec["default"]["tokens"], st)[1]),
        }

    def list(self) -> list:
        st = self.state()
        return [{"record_id": r.id, "asset": r.asset, "quantity": str(r.quantity), "principal_floor_usd": str(r.floor_usd),
                 "active_backing": r.active, "backing_units": {k: str(v) for k, v in r.units.items()}, "deposits": len(r.deposits),
                 "holder": r.holder} for r in st.records.values()]

    def status(self) -> dict:
        try:
            chain = self.ledger.verify()
        except LedgerError as e:
            return {"ledger": {"path": str(self.ledger.path), "ok": False, "error": str(e)}, "records": None,
                    "note": "hash chain broken: refusing to replay state"}
        st = self.state()
        return {"ledger": {"path": str(self.ledger.path), **chain}, "records": len(st.records),
                "operator_flags": {k: v for k, v in st.flags.items()},
                "token_availability": self.token_availability(st),
                "record_summary": [{"record_id": r.id, "active": r.active,
                                    "default_unavailable": self._try_quotes(r.spec["default"]["tokens"], st)[1]} for r in st.records.values()]}
