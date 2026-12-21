"""Swaps & routing (PAPER): quote from real keyless aggregators, build an UNSIGNED transaction, simulate it, never sign or send.

Solana : Jupiter (lite-api) quote + unsigned /swap tx, DFlow developer API as a second quote + unsigned tx; simulateTransaction(sigVerify=false).
EVM    : ParaSwap + KyberSwap (+ Fibrous on Base) quotes; unsigned calldata from ParaSwap/KyberSwap builders; eth_call + eth_estimateGas.
         ERC-20 inputs can't be simulated without a signed approval, so those are quote-only and the guardrails refuse to record them.
"""
from __future__ import annotations

import base64
import time
from dataclasses import asdict, dataclass, field
from decimal import Decimal

from ..pumptx.solana import ata_address, parse_tx
from . import config as C
from .net import EvmRpc, Net, SolRpc, SourceError, words
from .nlp import SwapIntent, parse_swap


def to_raw(amount: Decimal, decimals: int) -> int:
    raw = amount * (Decimal(10) ** decimals)
    if raw != raw.to_integral_value():
        raise ValueError(f"{amount} has more than {decimals} decimal places")
    return int(raw)


def from_raw(raw: int, decimals: int) -> Decimal:
    return Decimal(raw) / (Decimal(10) ** decimals)


@dataclass
class Quote:
    source: str
    chain: str
    in_raw: int
    out_raw: int
    in_dec: int
    out_dec: int
    min_out_raw: int | None = None
    price_impact_pct: float | None = None        # as reported by the API (units checked: Jupiter reports a fraction, shown here as %)
    route: list[str] = field(default_factory=list)
    in_usd: float | None = None
    out_usd: float | None = None
    gas_usd: float | None = None                 # EVM: aggregator's gas estimate in USD
    latency_ms: float = 0.0
    unsigned_tx: str | None = None               # base64 (Solana) -- UNSIGNED
    builder_note: dict = field(default_factory=dict)
    raw: dict = field(default_factory=dict, repr=False)

    @property
    def out_amount(self) -> Decimal:
        return from_raw(self.out_raw, self.out_dec)


@dataclass
class SwapResult:
    intent: SwapIntent
    quotes: list[Quote]
    failures: dict[str, str]
    best: Quote | None
    sim: dict
    fees: dict
    notional_usd: float | None
    price_impact_pct: float | None

    def to_dict(self) -> dict:
        d = asdict(self)
        for q in d["quotes"]:
            q.pop("raw", None)
            if q.get("unsigned_tx"):
                q["unsigned_tx"] = f"<unsigned tx, {len(q['unsigned_tx'])} b64 chars>"
        d["intent"]["amount"] = str(self.intent.amount)
        return d


def _tok(chain: str, sym: str) -> tuple[str, int]:
    return (C.SOLANA_TOKENS if chain == "solana" else C.EVM_TOKENS[chain])[sym]


class SwapEngine:
    def __init__(self, net: Net | None = None):
        self.net = net or Net()
        self.sol = SolRpc(self.net)
        self._sol_usd: float | None = None

    # ---- public API ---------------------------------------------------------------------------------------------------
    def run(self, prompt: str | SwapIntent, simulate: bool = True) -> SwapResult:
        intent = parse_swap(prompt) if isinstance(prompt, str) else prompt
        return self._solana(intent, simulate) if intent.chain == "solana" else self._evm(intent, simulate)

    # ---- Solana ---------------------------------------------------------------------------------------------------------------
    def sol_usd(self) -> float:
        if self._sol_usd is None:
            sol, usdc = C.SOLANA_TOKENS["SOL"][0], C.SOLANA_TOKENS["USDC"][0]
            q = self.net.get(f"{C.JUPITER}/quote", "jupiter", {"inputMint": sol, "outputMint": usdc, "amount": 10**9, "slippageBps": 50})
            self._sol_usd = int(q["outAmount"]) / 1e6
        return self._sol_usd

    def pick_sol_payer(self, in_mint: str, in_raw: int, in_is_sol: bool, out_mint: str, out_is_sol: bool) -> str:
        """A public address that can actually fund the simulated swap (real on-chain balances and frozen-state checked)."""
        need_sol = 50_000_000 + (in_raw if in_is_sol else 0)
        skipped = []
        for a in C.SOL_SIM_PAYERS:
            if self.sol.balance(a) < need_sol:
                skipped.append((a[:6], "SOL balance"))
                continue
            if not in_is_sol:
                bal, frozen = self.sol.token_balance(a, in_mint)
                if frozen or bal < in_raw:
                    skipped.append((a[:6], "input token frozen/insufficient"))
                    continue
            if not out_is_sol and self.sol.token_balance(a, out_mint)[1]:
                skipped.append((a[:6], "output token account frozen"))
                continue
            return a
        raise SourceError("sim-payer", f"none of the {len(C.SOL_SIM_PAYERS)} public simulation addresses can fund this swap ({skipped}); "
                                       "simulation would fail for balance/freeze reasons, not route reasons")

    def _solana(self, it: SwapIntent, simulate: bool) -> SwapResult:
        mi, di = _tok("solana", it.token_in)
        mo, do = _tok("solana", it.token_out)
        raw = to_raw(it.amount, di)
        payer = self.pick_sol_payer(mi, raw, it.token_in == "SOL", mo, it.token_out == "SOL")
        quotes: list[Quote] = []
        fails: dict[str, str] = {}
        # Jupiter: quote, then the unsigned swap tx
        try:
            t0 = time.perf_counter()
            j = self.net.get(f"{C.JUPITER}/quote", "jupiter", {"inputMint": mi, "outputMint": mo, "amount": raw, "slippageBps": it.slippage_bps})
            q = Quote("jupiter", "solana", int(j["inAmount"]), int(j["outAmount"]), di, do, int(j["otherAmountThreshold"]),
                      float(j["priceImpactPct"]) * 100, [f"{p['swapInfo']['label']} {p['percent']}%" for p in j["routePlan"]],
                      in_usd=float(j["swapUsdValue"]) if j.get("swapUsdValue") else None, raw=j)
            q.latency_ms = (time.perf_counter() - t0) * 1000
            if simulate:
                b = self.net.post_builder(f"{C.JUPITER}/swap", {"quoteResponse": j, "userPublicKey": payer, "dynamicComputeUnitLimit": True}, "jupiter-swap-builder")
                q.unsigned_tx = b["swapTransaction"]
                q.builder_note = {"prioritizationFeeLamports": b.get("prioritizationFeeLamports"), "computeUnitLimit": b.get("computeUnitLimit"),
                                  "builder_own_simulation_error": b.get("simulationError")}
            quotes.append(q)
        except SourceError as e:
            fails["jupiter"] = e.msg
        # DFlow developer endpoint (keyless): quote + unsigned tx in one call
        try:
            t0 = time.perf_counter()
            d = self.net.get(f"{C.DFLOW_DEV}/order", "dflow-dev", {"inputMint": mi, "outputMint": mo, "amount": raw, "userPublicKey": payer,
                                                                  "slippageBps": it.slippage_bps})
            q = Quote("dflow", "solana", int(d["inAmount"]), int(d["outAmount"]), di, do, int(d.get("minOutAmount") or d["otherAmountThreshold"]),
                      None, [f"{p.get('venue')}" for p in d.get("routePlan", [])], unsigned_tx=d.get("transaction") if simulate else None,
                      builder_note={"prioritizationFeeLamports": d.get("prioritizationFeeLamports"), "reported_priceImpactPct": d.get("priceImpactPct")}, raw=d)
            q.latency_ms = (time.perf_counter() - t0) * 1000
            quotes.append(q)
        except SourceError as e:
            fails["dflow"] = e.msg
        if not quotes:
            return SwapResult(it, [], fails, None, {"ok": False, "reason": "no quote source answered"}, {}, None, None)
        best = max(quotes, key=lambda q: q.out_raw)
        notional = self._sol_notional(it, quotes)
        sim: dict = {"ok": False, "kind": "tx_simulation", "reason": "simulation not requested"}
        fees: dict = {}
        if simulate and best.unsigned_tx:
            sim, fees = self._simulate_sol(best, payer, mo, it.token_out == "SOL", notional)
        elif simulate:
            sim = {"ok": False, "kind": "tx_simulation", "reason": f"{best.source} returned no unsigned transaction"}
        impact = next((q.price_impact_pct for q in quotes if q.source == "jupiter"), None)
        if best.source == "jupiter":
            impact = best.price_impact_pct
        return SwapResult(it, quotes, fails, best, sim, fees, notional, impact)

    def _sol_notional(self, it: SwapIntent, quotes: list[Quote]) -> float | None:
        for q in quotes:
            if q.in_usd:
                return q.in_usd
        if it.token_in in ("USDC", "USDT"):
            return float(it.amount)
        if it.token_in == "SOL":
            return float(it.amount) * self.sol_usd()
        return None

    def _simulate_sol(self, q: Quote, payer: str, out_mint: str, out_native: bool, notional: float | None) -> tuple[dict, dict]:
        rawtx = base64.b64decode(q.unsigned_tx)
        p = parse_tx(rawtx)
        out_acct = payer if out_native else ata_address(payer, out_mint)
        pre = self.sol.call("getAccountInfo", [out_acct, {"encoding": "base64"}])["value"]
        pre_amt = (pre["lamports"] if out_native else int.from_bytes(base64.b64decode(pre["data"][0])[64:72], "little")) if pre else 0
        v = self.sol.simulate(q.unsigned_tx, [out_acct])
        err = v.get("err")
        post = (v.get("accounts") or [None])[0]
        post_amt = 0
        if post:
            post_amt = post["lamports"] if out_native else int.from_bytes(base64.b64decode(post["data"][0])[64:72], "little")
        base_fee = 5000 * p.num_signatures
        prio = int(q.builder_note.get("prioritizationFeeLamports") or 0)
        delta = post_amt - pre_amt + ((base_fee + prio) if out_native else 0)
        rent = None
        if not pre and not out_native:
            rent = self.sol.call("getMinimumBalanceForRentExemption", [165])
        sol_usd = self.sol_usd()
        sim = {"ok": err is None, "kind": "tx_simulation", "payer": payer, "err": err, "units_consumed": v.get("unitsConsumed"),
               "tx": {"version": p.version, "unsigned": p.signatures_all_zero, "fee_payer_matches": p.fee_payer == payer, "size_bytes": p.size,
                      "instructions": len(p.instructions), "address_lookup_tables": p.lookup_tables},
               "simulated_out_raw": delta if err is None else None, "quoted_out_raw": q.out_raw,
               "quote_vs_sim_pct": (round((delta - q.out_raw) / q.out_raw * 100, 4) if err is None and q.out_raw else None),
               "out_measure": "SOL balance delta + network fee added back" if out_native else "output token account balance after simulation",
               "log_tail": (v.get("logs") or [])[-3:]}
        if p.fee_payer != payer or not p.signatures_all_zero:
            sim["ok"] = False
            sim["err"] = "builder returned a transaction that is not an unsigned tx for the requested payer"
        fees = {"network_base_fee_lamports": base_fee, "priority_fee_lamports": prio, "network_fee_usd": round((base_fee + prio) / 1e9 * sol_usd, 6),
                "ata_rent_deposit_lamports": rent, "ata_rent_deposit_usd": round(rent / 1e9 * sol_usd, 4) if rent else 0.0,
                "platform_fee": q.raw.get("platformFee"),
                "dex_lp_fees": "inside the route's output (the APIs do not itemize them separately)", "sol_usd": round(sol_usd, 4)}
        return sim, fees

    # ---- EVM ------------------------------------------------------------------------------------------------------------------
    def _evm(self, it: SwapIntent, simulate: bool) -> SwapResult:
        chain = it.chain
        ai, di = _tok(chain, it.token_in)
        ao, do = _tok(chain, it.token_out)
        raw = to_raw(it.amount, di)
        nid = C.CHAIN_ID[chain]
        quotes: list[Quote] = []
        fails: dict[str, str] = {}
        try:
            t0 = time.perf_counter()
            r = self.net.get(f"{C.PARASWAP}/prices", "paraswap", {"srcToken": ai, "srcDecimals": di, "destToken": ao, "destDecimals": do, "amount": raw,
                                                                   "side": "SELL", "network": nid})["priceRoute"]
            ex = [f"{s['exchange']} {s['percent']}%" for br in r["bestRoute"] for sw in br["swaps"] for s in sw["swapExchanges"]]
            quotes.append(Quote("paraswap", chain, raw, int(r["destAmount"]), di, do, None, None, ex, float(r["srcUSD"]), float(r["destUSD"]),
                                float(r.get("gasCostUSD") or 0), (time.perf_counter() - t0) * 1000, raw=r))
        except SourceError as e:
            fails["paraswap"] = e.msg
        try:
            t0 = time.perf_counter()
            k = self.net.get(f"{C.KYBER}/{chain}/api/v1/routes", "kyberswap", {"tokenIn": ai, "tokenOut": ao, "amountIn": raw}, {"x-client-id": "pbot-paper"})["data"]
            rs = k["routeSummary"]
            ex = [f"{s['exchange']}" for leg in rs["route"] for s in leg]
            quotes.append(Quote("kyberswap", chain, raw, int(rs["amountOut"]), di, do, None, None, ex, float(rs["amountInUsd"]), float(rs["amountOutUsd"]),
                                float(rs["gasUsd"]), (time.perf_counter() - t0) * 1000, raw={"routeSummary": rs, "routerAddress": k.get("routerAddress")}))
        except SourceError as e:
            fails["kyberswap"] = e.msg
        if chain == "base":
            try:
                t0 = time.perf_counter()
                f = self.net.get(f"{C.FIBROUS}/base/route", "fibrous", {"amount": raw, "tokenInAddress": ai, "tokenOutAddress": ao})
                if not f.get("success", True):
                    raise SourceError("fibrous", str(f)[:160])
                quotes.append(Quote("fibrous", chain, raw, int(f["outputAmount"]), di, do, None, None,
                                    [f"{s['poolName']}" for leg in f.get("route", []) for sw in leg.get("swaps", []) for s in sw],
                                    gas_usd=float(f.get("estimatedGasUsedInUsd") or 0), latency_ms=(time.perf_counter() - t0) * 1000, raw={"route": "(not built: no unsigned-tx builder wired)"}))
            except SourceError as e:
                fails["fibrous"] = e.msg
        if not quotes:
            return SwapResult(it, [], fails, None, {"ok": False, "reason": "no quote source answered"}, {}, None, None)
        best = max(quotes, key=lambda q: q.out_raw)
        usd_src = next((q for q in quotes if q.in_usd), None)
        notional = usd_src.in_usd if usd_src else None
        implied = None
        if usd_src and usd_src.out_usd and usd_src.in_usd:
            implied = max(0.0, (usd_src.in_usd - usd_src.out_usd) / usd_src.in_usd * 100)
        sim: dict = {"ok": False, "kind": "tx_simulation", "reason": "simulation not requested"}
        fees: dict = {}
        if simulate:
            buildable = [q for q in quotes if q.source in ("paraswap", "kyberswap")]
            if not buildable:
                sim = {"ok": False, "kind": "tx_simulation", "reason": "no quote source with an unsigned-tx builder answered"}
            else:
                sq = max(buildable, key=lambda q: q.out_raw)       # simulate the best route that has a builder (Fibrous is quote-only here)
                sim, fees = self._simulate_evm(sq, it, ai, ao, raw, usd_src, di)
                if sq is not best:
                    sim["note"] = f"best quote ({best.source}) has no builder; simulated {sq.source} instead"
        return SwapResult(it, quotes, fails, best, sim, fees, notional, implied)

    def _simulate_evm(self, best: Quote, it: SwapIntent, ai: str, ao: str, raw: int, usd_src: Quote | None, di: int) -> tuple[dict, dict]:
        chain = it.chain
        if ai.lower() != C.NATIVE_EVM.lower():
            return ({"ok": False, "kind": "tx_simulation", "reason": f"ERC-20 input ({it.token_in}) needs an on-chain approval signed by the owner before the swap can be "
                     "simulated; paper mode never signs, so this route is quote-only and cannot be recorded"}, {})
        rpc = EvmRpc(self.net, chain)
        sender = C.EVM_SIM_SENDER
        nid = C.CHAIN_ID[chain]
        try:
            if best.source == "paraswap":
                b = self.net.post_builder(f"{C.PARASWAP}/transactions/{nid}", {"srcToken": ai, "destToken": ao, "srcAmount": str(raw), "slippage": it.slippage_bps,
                                          "priceRoute": best.raw, "userAddress": sender, "srcDecimals": di, "destDecimals": C.EVM_TOKENS[chain][it.token_out][1]},
                                          "paraswap-builder", params={"ignoreChecks": "true"})
                to, data, value = b["to"], b["data"], int(b["value"])
            elif best.source == "kyberswap":
                b = self.net.post_builder(f"{C.KYBER}/{chain}/api/v1/route/build", {"routeSummary": best.raw["routeSummary"], "sender": sender, "recipient": sender,
                                          "slippageTolerance": it.slippage_bps}, "kyberswap-builder")["data"]
                to, data, value = b["routerAddress"], b["data"], int(best.raw["routeSummary"]["amountIn"])
            else:
                return ({"ok": False, "kind": "tx_simulation", "reason": f"{best.source} has no unsigned-tx builder wired in; quote-only"}, {})
        except SourceError as e:
            return ({"ok": False, "kind": "tx_simulation", "reason": f"builder failed: {e.msg}"}, {})
        bal = rpc.balance(sender)
        override = None if bal >= value else {sender: {"balance": hex(value + 10**18)}}
        out_hex = rpc.eth_call(to, data, sender, value, override)
        ret = words(out_hex)
        sim_out = ret[0] if ret else None
        gas = int(rpc.call("eth_estimateGas", [dict(to=to, data=data, **{"from": sender}, value=hex(value))] + ([override] if override else [])), 16)
        gp = rpc.gas_price()
        native_usd = (usd_src.in_usd / float(from_raw(raw, 18))) if usd_src and usd_src.in_usd else None
        gas_usd = gas * gp / 1e18 * native_usd if native_usd else None
        sim = {"ok": sim_out is not None and sim_out > 0, "kind": "tx_simulation", "sender": sender, "router": to, "builder": best.source,
               "balance_override_used": override is not None, "simulated_out_raw": sim_out, "quoted_out_raw": best.out_raw,
               "quote_vs_sim_pct": round((sim_out - best.out_raw) / best.out_raw * 100, 4) if sim_out and best.out_raw else None,
               "gas_used_estimate": gas, "gas_price_wei": gp, "unsigned": True}
        fees = {"gas_units": gas, "gas_price_gwei": round(gp / 1e9, 6), "gas_usd": round(gas_usd, 4) if gas_usd else None,
                "aggregator_gas_estimate_usd": best.gas_usd, "dex_lp_fees": "inside the route's output (not itemized by the APIs)",
                "l1_data_fee": "not included (L2 chains add an L1 data fee the public RPC does not itemize)" if chain != "ethereum" else None}
        return sim, fees
