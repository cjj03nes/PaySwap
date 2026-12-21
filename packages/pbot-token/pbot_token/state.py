"""Ledger replay: every state number is derived from the hash-chained paper ledger. Events carry explicit 'deltas'; replay only adds them up."""
from __future__ import annotations

from decimal import Decimal

from . import config as C


def D(x) -> Decimal:
    return Decimal(str(x))


def fmt(x) -> str:
    return format(Decimal(x), "f")


def fmt_pbot(x) -> str:
    """pBOT unit amounts always shown with exactly C.DECIMALS (18) decimals."""
    return format(Decimal(x).quantize(Decimal(1).scaleb(-C.DECIMALS)), "f")


class State:
    def __init__(self):
        self.defined = False
        self.price_rule = None          # {"price_usd": Decimal, "label": str, "seq": int}
        self.legacy_unpriced = False    # old-style ledger (TOKEN_DEFINED without starting price, no PRICE_RULE_SET): keeps the pre-t192u "no price" behaviour
        self.supply = Decimal(0)        # circulating $pBOT units (minted minus returned); never above MAX_SUPPLY
        self.pool_usd = Decimal(0)      # buy money available for prediction-market paper bets (+ retained winnings), minus payouts
        self.reserves_usd = Decimal(0)  # principal protection reserves, USD form
        self.reserves_units = {}        # backing tokens held by the reserves (USYC / USDY units)
        self.held_usd = Decimal(0)      # ring-fenced funds of protected holders (t193u): held, principal-protected, NOT available for trading/betting
        self.protected = {}             # holder -> {"seq", "ts", "fee_usd", "pay_asset", ...} (one-time enablement, t193u)
        self.lots = {}                  # id -> lot dict (Decimal fields)
        self.farm_keys = set()
        self.distributed = set()        # Kalshi paper position ids whose realised pnl was already distributed
        self.max_lot_no = 0
        self.events = 0

    # ---- helpers ----
    def open_lots(self):
        return [l for l in self.lots.values() if l["status"] == "open"]

    def holder_lots(self, holder: str):
        return [l for l in self.open_lots() if l["holder"] == holder]

    def lots_held_sum(self) -> Decimal:
        return sum((l["held_usd"] for l in self.open_lots()), Decimal(0))

    def claims_usd(self) -> Decimal:
        return sum((l["claim_usd"] for l in self.open_lots() if l["asset"] == "pBOT"), Decimal(0))

    def remaining_supply(self) -> Decimal:
        return C.MAX_SUPPLY - self.supply


def _infer_pool(d: dict) -> Decimal:
    """Cash this lot put into the bet pool. Ledgers written before t193u carry no 'pool_usd' on the lot: infer it (buy / swap-into-pBOT lots only)."""
    if d.get("pool_usd") is not None:
        return D(d["pool_usd"])
    if d.get("asset") != "pBOT" or not (str(d.get("origin")) == "buy" or str(d.get("origin")).startswith("swap from")):
        return Decimal(0)
    if d.get("backing"):
        return D(d["principal_usd"])
    ep = d.get("entry_price_usd")
    return D(d["claim_usd"]) + (D(d["units"]) * D(ep) if ep is not None else Decimal(0))


def _lot_from(d: dict) -> dict:
    b = d.get("backing")
    return {"pool_usd": _infer_pool(d), "held_usd": D(d.get("held_usd", 0)), "deployed_usd": Decimal(0), "id": d["id"], "holder": d["holder"], "asset": d["asset"], "units": D(d["units"]), "claim_usd": D(d["claim_usd"]), "principal_usd": D(d["principal_usd"]),
            "entry_price_usd": (D(d["entry_price_usd"]) if d.get("entry_price_usd") is not None else None), "origin": d.get("origin"),
            "backing": ({"token": b["token"], "units": D(b["units"]), "baseline_price_usd": D(b["baseline_price_usd"])} if b else None),
            "status": "open", "created": d.get("created")}


def replay(events: list) -> State:
    st = State()
    for e in events:
        st.events += 1
        ev = e["event"]
        if ev == "TOKEN_DEFINED":
            st.defined = True
            if e.get("starting_price_usd") is not None:
                st.price_rule = {"price_usd": D(e["starting_price_usd"]), "label": e.get("starting_price_label", C.STARTING_PRICE_LABEL), "seq": e["seq"]}
            else:
                st.legacy_unpriced = True          # defined before t192u: history is not rewritten
        elif ev == "PROTECTION_ENABLED":
            st.protected[e["holder"]] = {"seq": e["seq"], "ts": e["ts"], "fee_usd": D(e["fee_usd"]), "pay_asset": e.get("pay_asset")}
        elif ev == "PRICE_RULE_SET":
            st.price_rule = {"price_usd": D(e["price_usd"]), "label": e.get("label", ""), "seq": e["seq"]}
        d = e.get("deltas")
        if not d:
            continue
        st.pool_usd += D(d.get("pool_usd", 0))
        st.supply += D(d.get("supply_units", 0))
        st.held_usd += D(d.get("held_usd", 0))
        st.reserves_usd += D(d.get("reserves_usd", 0))
        for t, u in (d.get("reserves_units") or {}).items():
            st.reserves_units[t] = st.reserves_units.get(t, Decimal(0)) + D(u)
        for op in d.get("lots", []):
            k = op["op"]
            if k == "create":
                l = _lot_from({**op["lot"], "created": e["ts"]})
                st.lots[l["id"]] = l
                st.max_lot_no = max(st.max_lot_no, int(l["id"][1:]))
            else:
                l = st.lots[op["id"]]
                if k == "reduce":
                    before = l["units"]
                    l["units"] -= D(op["units"])
                    if "pool_usd" in op:
                        l["pool_usd"] -= D(op["pool_usd"])
                    elif before > 0:
                        l["pool_usd"] = l["pool_usd"] * (l["units"] / before)      # pre-t193u events: pro rata
                    l["held_usd"] -= D(op.get("held_usd", 0))
                    l["claim_usd"] -= D(op.get("claim_usd", 0))
                    l["principal_usd"] -= D(op.get("principal_usd", 0))
                    if l["backing"]:
                        l["backing"]["units"] -= D(op.get("backing_units", 0))
                    if l["units"] <= 0 and l["claim_usd"] <= 0:
                        l["status"] = "closed"
                elif k == "convert":
                    l["units"] = D(op["units"])
                    l["claim_usd"] = Decimal(0)
                    l["entry_price_usd"] = D(op["entry_price_usd"])
                elif k == "ringfence":          # t193u: cash moves from the bet pool into held (principal-protected) custody
                    l["pool_usd"] -= D(op["usd"])
                    l["held_usd"] += D(op["usd"])
                elif k == "protect":            # t193u: an existing unprotected lot gets principal + backing when the holder enables protection
                    l["principal_usd"] = D(op["principal_usd"])
                    b = op["backing"]
                    l["backing"] = {"token": b["token"], "units": D(b["units"]), "baseline_price_usd": D(b["baseline_price_usd"])}
                elif k == "deploy":             # a NON-protected holder's funds used for paper bets/trades (refused for protected holders)
                    l["pool_usd"] -= D(op["usd"])
                    l["deployed_usd"] += D(op["usd"])
                elif k == "backing_adjust":
                    l["backing"]["units"] += D(op.get("units_delta", 0))
                    if op.get("baseline_price_usd") is not None:
                        l["backing"]["baseline_price_usd"] = D(op["baseline_price_usd"])
        for k in d.get("farm_keys", []):
            st.farm_keys.add(k)
        for p in d.get("distributed_positions", []):
            st.distributed.add(p)
    if st.price_rule is None and not st.legacy_unpriced:
        st.price_rule = {"price_usd": C.STARTING_PRICE_USD, "label": C.STARTING_PRICE_LABEL + ", default for a fresh ledger", "seq": 0}
    return st
