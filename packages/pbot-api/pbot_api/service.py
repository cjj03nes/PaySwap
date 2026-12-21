"""The API's business layer (HTTP-free, so tests and the server share it). Every call is PAPER: plans are computed from real public data and, unless dry_run, appended to
this package's own hash-chained ledger. Nothing is sent, signed, deployed or placed (no real bets or trades). Partners are isolated by a holder-id prefix."""
from __future__ import annotations

import re
import threading
from decimal import Decimal, InvalidOperation

from . import config as C
from .engine import ApiToken, TokenError, fp, q_usd, sdump
from pbot_token import config as TC
from pbot_token.state import D, fmt, fmt_pbot

HOLDER_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, extra: dict | None = None):
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra or {}


def _dec(body: dict, name: str, required=True, positive=True):
    v = body.get(name)
    if v is None:
        if required:
            raise ApiError(400, "BAD_REQUEST", f"'{name}' is required")
        return None
    if isinstance(v, bool):
        raise ApiError(400, "BAD_REQUEST", f"'{name}' must be a number or numeric string")
    try:
        d = Decimal(str(v))
    except InvalidOperation:
        raise ApiError(400, "BAD_REQUEST", f"'{name}' must be a number or numeric string") from None
    if not d.is_finite() or (positive and d <= 0):
        raise ApiError(400, "BAD_REQUEST", f"'{name}' must be a finite number > 0")
    return d


def _str(body: dict, name: str, required=True, choices=None):
    v = body.get(name)
    if v is None:
        if required:
            raise ApiError(400, "BAD_REQUEST", f"'{name}' is required")
        return None
    if not isinstance(v, str) or not v.strip():
        raise ApiError(400, "BAD_REQUEST", f"'{name}' must be a non-empty string")
    v = v.strip()
    if choices and v.upper().lstrip("$") not in choices and v.lower() not in choices:
        raise ApiError(400, "BAD_REQUEST", f"'{name}' must be one of {list(choices)}")
    return v


class Service:
    def __init__(self, token: ApiToken | None = None):
        self.t = token or ApiToken()
        self.lock = threading.RLock()

    # ---- helpers -----------------------------------------------------------------------------------------------------------------
    @staticmethod
    def _pfx(p: dict) -> str:
        return p["id"] + ":"

    def _holder(self, p: dict, body: dict, name="holder") -> str:
        h = _str(body, name)
        if not HOLDER_RE.match(h):
            raise ApiError(400, "BAD_REQUEST", f"'{name}' must match [A-Za-z0-9_.-]{{1,64}}")
        return self._pfx(p) + h

    def _own_lot(self, p: dict, lot_id: str) -> dict:
        st = self.t.state()
        l = st.lots.get(lot_id)
        if not l or not l["holder"].startswith(self._pfx(p)):
            raise ApiError(404, "NOT_FOUND", f"no lot {lot_id}")     # same answer for another partner's lot: existence is not confirmed
        return l

    def scrub(self, p: dict, x):
        """Strip this partner's holder prefix from every string in a response."""
        pre = self._pfx(p)
        if isinstance(x, str):
            return x[len(pre):] if x.startswith(pre) else x.replace(pre, "")
        if isinstance(x, dict):
            return {self.scrub(p, k): self.scrub(p, v) for k, v in x.items()}
        if isinstance(x, (list, tuple)):
            return [self.scrub(p, v) for v in x]
        return x

    def _run(self, p: dict, plan: dict, dry: bool, extra: dict | None = None, pre_commit=None) -> dict:
        fields = dict(plan["fields"])
        if extra:
            fields.update(extra)
        rec = None
        if not dry and not fields.get("noop"):
            if pre_commit:
                pre_commit(fields)
            rec = self.t.commit({"event": plan["event"], "fields": fields})
        fields.pop("deltas", None)
        out = {"event": plan["event"], "recorded": rec is not None, "seq": rec["seq"] if rec else None, "mode": C.MODE, "sent": False, **sdump(fields)}
        return self.scrub(p, out)

    def _guard(self, fn):
        try:
            return fn()
        except TokenError as e:
            raise ApiError(422, "REFUSED_OR_SOURCE_FAILURE", str(e)) from e

    @staticmethod
    def _dry(body: dict) -> bool:
        return bool(body.get("dry_run", False))

    # ---- meta ----------------------------------------------------------------------------------------------------------------------
    def health(self) -> dict:
        """Public health answer: mode PAPER, loopback bind, no keys."""
        return {"status": "ok", "mode": C.MODE, "api": C.API_NAME, "version": C.API_VERSION, "bind": C.BIND_HOST, "note": "paper / local only: no deploy, no keys, no real bets or trades"}

    def whoami(self, p: dict, **_) -> dict:
        """The calling partner's id, name, scopes and reserve-assist cap."""
        return {"partner_id": p["id"], "name": p["name"], "scopes": p["scopes"], "mode": C.MODE, "reserve_assist_cap_usd": p.get("reserve_assist_cap_usd", "0")}

    def status(self, p: dict, **_) -> dict:
        """Ledger status and this partner's open lots and protected holders (other partners' data is never shown)."""
        with self.lock:
            s = self.t.summary()
            pre = self._pfx(p)
            mine = [l for l in s["open_lots"] if l["holder"].startswith(pre)]
            out = {"token": s["token"], "price_rule": s["price_rule"], "circulating_pbot_all_partners": s["circulating_pbot"], "room_to_max_supply": s["room_to_max_supply"],
                   "reserves": s["reserves"], "protected_holders": [h for h in s["protected_holders"] if h.startswith(pre)], "your_open_lots": mine, "ledger_chain_ok": s["ledger_chain_ok"], "mode": C.MODE}
            return self.scrub(p, out)

    # ---- AREA 1: $pBOT token (buy, sell, swap) -------------------------------------------------------------------------------------------
    def token_info(self, p: dict, **_) -> dict:
        """$pBOT facts (supply cap, price rule, swap targets) for the paper token."""
        s = self.t.summary()
        return {"name": C.NAME, "symbol": C.SYMBOL, "max_supply": fmt_pbot(C.MAX_SUPPLY), "decimals": C.DECIMALS, "form": "custom Solana token (not pump.fun); PAPER model only: not created on-chain",
                "price_rule": s["price_rule"], "price_note": "owner's $5 starting price (paper, not a market price)", "circulating_pbot_all_partners": s["circulating_pbot"],
                "pay_assets": list(TC.PAY_ASSETS), "swap_targets": ["pBOT"] + sorted(TC.SOLANA_TOKENS), "operations": ["buy", "sell", "swap"], "mode": C.MODE}

    def token_buy(self, p: dict, body: dict, **_) -> dict:
        """Paper buy of $pBOT for a holder (price rule, 100M cap, optional principal protection); dry_run computes only."""
        with self.lock:
            holder = self._holder(p, body)
            pay = _str(body, "pay_asset", choices=TC.PAY_ASSETS)
            amount = _dec(body, "amount")
            backing = _str(body, "backing", required=False, choices=C.BACKINGS)
            protect = bool(body.get("principal_protection", True))
            plan = self._guard(lambda: self.t.plan_buy(holder, pay, amount, backing, protect))
            return self._run(p, plan, self._dry(body))

    def token_sell(self, p: dict, body: dict, **_) -> dict:
        """Paper sell of a lot under the t185u settlement rules; dry_run computes only."""
        with self.lock:
            lot = _str(body, "lot")
            self._own_lot(p, lot)
            units = body.get("units")
            plan = self._guard(lambda: self.t.plan_sell(lot, None if units in (None, "all") else str(_dec(body, "units"))))
            return self._run(p, plan, self._dry(body))

    def token_swap(self, p: dict, body: dict, **_) -> dict:
        """Paper swap: settle a lot like a sell, then buy the target asset at a live quote; dry_run computes only."""
        with self.lock:
            lot = _str(body, "lot")
            self._own_lot(p, lot)
            to = _str(body, "to")
            units = body.get("units")
            backing = _str(body, "backing", required=False, choices=C.BACKINGS)
            plan = self._guard(lambda: self.t.plan_swap(lot, to, None if units in (None, "all") else str(_dec(body, "units")), backing))
            res = self._run(p, plan, self._dry(body))
            res["reserves_liquidity_assist"] = "available on request: POST /v1/reserves/swap-liquidity (the reserves provide additional swap liquidity; needs a reserve_assist_cap_usd on your credential)"
            return res

    def token_holder(self, p: dict, holder: str, **_) -> dict:
        """A holder's lots, protection state and held vs available funds."""
        with self.lock:
            if not HOLDER_RE.match(holder or ""):
                raise ApiError(400, "BAD_REQUEST", "'holder' query parameter is required")
            return self.scrub(p, self.t.protection_status(self._pfx(p) + holder))

    # ---- AREA 2: prediction market optimizer (deposit => amount used to trade/gamble/etc => allocation) --------------------------------------
    def opt_deposit(self, p: dict, body: dict, **_) -> dict:
        """Deposit an asset (SOL or USDC). Recorded like a $pBOT buy (owner: the buy money is what the optimizer uses). A holder with principal protection enabled has the deposit
        HELD (ring-fenced): amount_available_for_use is 0 and the funds are never used for trading, gambling or betting."""
        with self.lock:
            holder = self._holder(p, body)
            asset = _str(body, "asset", choices=TC.PAY_ASSETS)
            amount = _dec(body, "amount")
            backing = _str(body, "backing", required=False, choices=C.BACKINGS)
            protect = bool(body.get("principal_protection", True))
            plan = self._guard(lambda: self.t.plan_buy(holder, asset, amount, backing, protect))
            f = plan["fields"]
            hp = f["holder_protection_enabled"]
            usd = f["pay_usd"]
            view = {"deposit_usd": usd, "amount_available_for_use_usd": "0" if hp else usd, "amount_held_protected_usd": usd if hp else "0",
                    "may_be_used_for_trading_gambling_betting": not hp,
                    "rule": ("principal protection is enabled for this holder: the deposit is HELD and never used" if hp else
                             "no principal protection enabled: the full deposit is available to the optimizer (owner: the full buy amount is used); use /v1/optimizer/use to record the use per venue")}
            res = self._run(p, plan, self._dry(body))
            res["optimizer"] = view
            res["event"] = "OPTIMIZER_DEPOSIT" if res["recorded"] else res["event"]
            return res

    def opt_use(self, p: dict, body: dict, **_) -> dict:
        """Record the use of a holder's available funds on paper venues: {holder, purpose, allocations:[{venue, amount_usd}]}. Never places a real bet or trade.
        Refused for a holder with principal protection and for research-only venues."""
        with self.lock:
            holder = self._holder(p, body)
            purpose = _str(body, "purpose", choices=C.PURPOSES).lower()
            allocs = body.get("allocations")
            if not isinstance(allocs, list) or not allocs:
                raise ApiError(400, "BAD_REQUEST", "'allocations' must be a non-empty list of {venue, amount_usd} (the API never invents a venue split)")
            rows, total = [], Decimal(0)
            for a in allocs:
                if not isinstance(a, dict):
                    raise ApiError(400, "BAD_REQUEST", "each allocation is {venue, amount_usd}")
                v = _str(a, "venue").lower()
                if v not in C.VENUES:
                    raise ApiError(400, "BAD_REQUEST", f"venue must be one of {sorted(C.VENUES)}")
                amt = q_usd(_dec(a, "amount_usd"))
                rows.append({"venue": v, "amount_usd": amt})
                total += amt
            st = self.t.state()
            hp = holder in st.protected
            bad = [r["venue"] for r in rows if not C.VENUES[r["venue"]]["usable"]]
            if bad and not hp:
                raise ApiError(422, "VENUE_RESEARCH_ONLY", f"{bad} is research only and never receives funds")
            plan = self._guard(lambda: self.t.plan_use_funds(holder, total, purpose))
            alloc_out = [{"venue": r["venue"], "amount_usd": fmt(r["amount_usd"]), "venue_note": C.VENUES[r["venue"]]["note"]} for r in rows]
            res = self._run(p, plan, self._dry(body), extra={"venue_allocations": alloc_out, "requested_total_usd": fmt(total)})
            if plan["fields"].get("refused"):
                res["http_status_hint"] = 403
            return res

    def opt_status(self, p: dict, holder: str | None = None, **_) -> dict:
        """Optimizer availability and deployment per holder and venue."""
        with self.lock:
            st = self.t.state()
            pre = self._pfx(p)
            if holder is not None and not HOLDER_RE.match(holder):
                raise ApiError(400, "BAD_REQUEST", "bad holder")
            hs = {l["holder"] for l in st.open_lots() if l["holder"].startswith(pre)} | {h for h in st.protected if h.startswith(pre)}
            if holder:
                hs = {pre + holder} & (hs | {pre + holder})
            venues, rows = {}, []
            for e in self.t.ledger.records():
                if e.get("event") == "FUNDS_DEPLOYED" and str(e.get("holder", "")).startswith(pre) and (not holder or e["holder"] == pre + holder):
                    for a in e.get("venue_allocations", []):
                        venues[a["venue"]] = venues.get(a["venue"], Decimal(0)) + D(a["amount_usd"])
            for h in sorted(hs):
                ls = [l for l in st.holder_lots(h)]
                prot = h in st.protected
                rows.append({"holder": h, "protection_enabled": prot, "held_protected_usd": fmt(sum((l["held_usd"] for l in ls), Decimal(0))),
                             "available_for_use_usd": fmt(Decimal(0) if prot else sum((l["pool_usd"] for l in ls), Decimal(0))),
                             "deployed_usd": fmt(sum((l["deployed_usd"] for l in ls), Decimal(0)))})
            return self.scrub(p, {"holders": rows, "used_by_venue_usd": {k: fmt(v) for k, v in sorted(venues.items())}, "venues": {k: v["note"] for k, v in C.VENUES.items()},
                                  "bet_pool_available_usd_all_partners": fmt(st.pool_usd), "mode": C.MODE, "note": "paper: this API never places a real bet or trade"})

    def opt_allocate(self, p: dict, body: dict, **_) -> dict:
        """Winnings allocation (25% $SOL to the owner's Solana address / 50% to $pBOT holders as $pBOT / 25% $USDC to the trading desk). COMPUTED for partners; recording
        credits every holder pro rata and is done by the operator (admin CLI)."""
        with self.lock:
            profit = _dec(body, "profit_usd")
            plan = self._guard(lambda: self.t.plan_winnings(str(profit)))
            res = self._run(p, plan, True)
            hl = res.get("holders_leg", {})
            hl["credited"] = [c for c in hl.get("credited", []) if ":" not in str(c.get("holder", ""))]     # other partners' holders are not shown
            res["recorded"] = False
            res["note"] = "computed only (dry run): the operator records winnings; amounts are never sent"
            return res

    # ---- AREA 3: principal protection (USDY / USYC / OUSG / USDC backing) -------------------------------------------------------------------
    def prot_backings(self, p: dict, **_) -> dict:
        """The four backing assets with addresses, live price (or the failed source) and Jupiter tradability."""
        PU = self.t.market.backing_unavailable_exc()
        rows = []
        for tok in C.BACKINGS:
            r = dict(C.BACKING_REGISTRY[tok])
            r["symbol"] = tok
            try:
                q = self.t.market.backing_quote(tok)
                r["price"] = {"status": "ok", "usd": str(q.usd), "source": q.source, "asof": q.asof, "checks": list(q.checks)}
            except PU as e:
                r["price"] = {"status": "SOURCE FAILED", "reason": e.why}
            if tok == "USDC":
                r["solana_jupiter"] = {"status": "n/a (USDC is the settlement asset)"}
            else:
                jq = self.t.market.quote("USDC", tok, Decimal(1))
                r["solana_jupiter"] = {"status": jq["status"], **({"reason": jq["reason"]} if jq["status"] != "quoted" else {"route": jq.get("route")})}
            r["automatic_choice"] = tok in C.DEFAULT_BACKINGS
            rows.append(r)
        return {"backings": rows, "automatic_order": list(C.DEFAULT_BACKINGS), "note": "USYC/USDY are chosen automatically; OUSG and USDC only when the caller names them in 'backing'", "mode": C.MODE}

    def prot_enable(self, p: dict, body: dict, **_) -> dict:
        """Enable principal protection for a holder: the 20 USD fee is charged once; a second call is refused."""
        with self.lock:
            holder = self._holder(p, body)
            pay = _str(body, "pay_asset", required=False, choices=TC.PROTECTION_PAY_ASSETS) or "USDC"
            backing = _str(body, "backing", required=False, choices=C.BACKINGS)
            plan = self._guard(lambda: self.t.plan_enable_protection(holder, pay, backing))
            return self._run(p, plan, self._dry(body))

    def prot_status(self, p: dict, holder: str | None = None, **_) -> dict:
        """A holder's protection state, held vs available funds and lots that still carry price risk."""
        with self.lock:
            if holder is None:
                s = self.t.protection_status(None)
                s["protected_holders"] = {k: v for k, v in s["protected_holders"].items() if k.startswith(self._pfx(p))}
                return self.scrub(p, s)
            return self.token_holder(p, holder)

    def prot_use_funds(self, p: dict, body: dict, **_) -> dict:
        """Gate for ANY use of a holder's funds for bet/trade/gamble/other: always REFUSED for a protected holder."""
        with self.lock:
            holder = self._holder(p, body)
            purpose = _str(body, "purpose", choices=C.PURPOSES).lower()
            amount = _dec(body, "amount_usd")
            plan = self._guard(lambda: self.t.plan_use_funds(holder, amount, purpose))
            res = self._run(p, plan, self._dry(body))
            if plan["fields"].get("refused"):
                res["http_status_hint"] = 403
            return res

    def prot_exit(self, p: dict, body: dict, **_) -> dict:
        """Protected exit of a lot under the settlement rules (principal never depends on the pool)."""
        with self.lock:
            holder = self._holder(p, body)
            lot = _str(body, "lot", required=False)
            if lot:
                self._own_lot(p, lot)
            units = body.get("units")
            cap = bool(body.get("accept_capped_gain", False))
            ids = self._guard(lambda: self.t.exit_lots(holder, lot))
            out = []
            for lid in ids:
                plan = self._guard(lambda lid=lid: self.t.plan_exit_lot(lid, None if units in (None, "all") else str(_dec(body, "units")), cap))
                out.append(self._run(p, plan, self._dry(body)))
            return {"exits": out, "mode": C.MODE}

    def prot_protect_backing(self, p: dict, body: dict, **_) -> dict:
        """Top up a lot whose backing fell below the principal from the reserves; records any shortfall."""
        with self.lock:
            lot = _str(body, "lot")
            self._own_lot(p, lot)
            plan = self._guard(lambda: self.t.plan_protect_backing(lot))
            return self._run(p, plan, self._dry(body))

    def prot_interest(self, p: dict, body: dict, **_) -> dict:
        """Interest while stored: 25% owner's Solana address as $SOL, 25% Solana $USDC address, 50% to the principal protection reserves (storage model; unchanged).
        Measured interest (no amount_usd) = real backing price growth since the baseline. An explicit amount is dry-run only for partners."""
        with self.lock:
            lot = _str(body, "lot")
            self._own_lot(p, lot)
            amt = body.get("amount_usd")
            dry = self._dry(body)
            if amt is not None and not dry:
                raise ApiError(403, "EXPLICIT_INTEREST_DRY_RUN_ONLY", "an explicit amount_usd can only be computed (dry_run: true); recorded interest must be measured from the backing's price growth, "
                                                                      "so a partner cannot add money to the reserves by assertion")
            plan = self._guard(lambda: self.t.plan_accrue(lot, None if amt is None else str(_dec(body, "amount_usd")), str(body.get("label", ""))))
            return self._run(p, plan, dry)

    # ---- reserves ---------------------------------------------------------------------------------------------------------------------------
    def reserves(self, p: dict, **_) -> dict:
        """Principal-protection reserves (USD form and backing units) and their purposes."""
        with self.lock:
            st = self.t.state()
            return {"reserves": {"usd_form": fmt(st.reserves_usd), "backing_units": {t: fmt(u) for t, u in st.reserves_units.items() if u != 0}},
                    "optional": True, "purposes": ["principal protection", "swap liquidity", "scaling", "future asset categories", "covering a fall in the price of a backing token"],
                    "stored_as": "swap_$USDC($USDY) &| swap_$USDC($USYC)", "mode": C.MODE}

    def reserves_interest(self, p: dict, body: dict, **_) -> dict:
        """Compute a reserve-interest split (never recorded or sent through the partner API)."""
        with self.lock:
            amt = _dec(body, "amount_usd")
            plan = self._guard(lambda: self.t.plan_reserve_interest(str(amt), str(body.get("label", ""))))
            res = self._run(p, plan, True)
            res["recorded"] = False
            res["note"] = "computed only (dry run): reserve interest is an explicit operator input, recorded by the operator; amounts are never sent"
            return res

    def reserves_swap_liquidity(self, p: dict, body: dict, **_) -> dict:
        """The principal protection reserves provide additional swap liquidity (t195u). Recorded only up to the partner credential's reserve_assist_cap_usd (set by the operator, default 0)."""
        with self.lock:
            holder = self._holder(p, body)
            amt = _dec(body, "amount_usd")
            target = _str(body, "target")
            cap = D(p.get("reserve_assist_cap_usd", "0"))
            dry = self._dry(body)
            if not dry and amt > cap:
                raise ApiError(403, "RESERVE_ASSIST_CAP", f"amount {fmt(amt)} exceeds this credential's reserve_assist_cap_usd {fmt(cap)} (set by the operator); use dry_run to compute")
            plan = self._guard(lambda: self.t.plan_liquidity_assist(holder, target, str(amt), str(body.get("reason", ""))))
            return self._run(p, plan, dry)
