"""Automated rebalancing & yield optimisation (PAPER).

A move is PROPOSED only when the conservative yield spread beats the thresholds AND the real cost of moving (measured gas, LI.FI bridge quote)
pays back within the break-even limit. Every evaluation is logged. 'apply' re-verifies live state, runs the guardrails and records a PAPER move.
"""
from __future__ import annotations

from dataclasses import dataclass

from . import config as C
from .guardrails import Action
from .lending import aave_reserves, find, measured_gas
from .net import EvmRpc, Net, SourceError
from .book import Book
from .yields import Pool, llama_pools

EVM_CHAINS = {"ethereum": "Ethereum", "base": "Base", "arbitrum": "Arbitrum"}


@dataclass
class Params:
    min_spread_pp: float = C.REBALANCE["min_spread_pp"]
    max_breakeven_days: float = C.REBALANCE["max_breakeven_days"]
    min_tvl_usd: float = C.REBALANCE["min_tvl_usd"]
    max_apy_pct: float = C.REBALANCE["max_apy_pct"]
    horizon_days: float = C.REBALANCE["horizon_days"]


def position_view(book_pos: dict, net: Net, reserves=None, refresh: bool = False) -> dict | None:
    """Current live APY + identity for a yield position (Aave supply or a DefiLlama pool position). None = not rebalanceable."""
    if book_pos["event"] == "defi_supply" and book_pos["protocol"] == "aave-v3":
        reserves = reserves or aave_reserves(net, [book_pos["chain"]])
        r = find(reserves, book_pos["chain"], book_pos["asset"])
        return {"id": book_pos["id"], "chain": book_pos["chain"], "symbol": book_pos["asset"].upper(), "usd": book_pos["usd"], "protocol": "aave-v3",
                "apy_now": r.supply_apy_pct, "label": f"Aave V3 {book_pos['chain']} {book_pos['asset']}", "pool_id": None}
    if book_pos["event"] == "defi_stake" and book_pos.get("pool"):
        pl = next((p for p in llama_pools(net, refresh) if p.id == book_pos["pool"]["id"]), None)
        if not pl:
            return None
        return {"id": book_pos["id"], "chain": pl.chain.lower(), "symbol": pl.symbol.upper(), "usd": book_pos["usd"], "protocol": pl.project,
                "apy_now": pl.effective_apy, "label": f"{pl.project} {pl.chain} {pl.symbol}", "pool_id": pl.id}
    return None


class Rebalancer:
    def __init__(self, net: Net, book: Book, params: Params | None = None):
        self.net, self.book, self.p = net, book, params or Params()
        self._gas: dict[str, dict] = {}
        self._reserves = None

    # ---- cost model (real data) ---------------------------------------------------------------------------------------------
    def reserves(self):
        if self._reserves is None:
            self._reserves = aave_reserves(self.net)
        return self._reserves

    def eth_usd(self) -> float:
        return next(r.price_usd for r in self.reserves() if r.symbol == "WETH" and r.chain == "ethereum")

    def gas_usd(self, chain: str, action: str) -> tuple[float, dict]:
        """Cost of one lending-style action on an EVM chain: MEASURED 25th-percentile gas of recent real Aave V3 txs on that chain x live gas price x ETH/USD."""
        if chain not in self._gas:
            pool = next(r.market_address for r in self.reserves() if r.chain == chain)
            self._gas[chain] = measured_gas(self.net, chain, pool)
        units = self._gas[chain][action]["gas_used"]
        gp = EvmRpc(self.net, chain).gas_price()
        usd = units * gp / 1e18 * self.eth_usd()
        return usd, {"gas_units_p25": units, "gas_units_median": self._gas[chain][action]["median_gas"], "samples": self._gas[chain][action]["samples"], "gas_price_gwei": round(gp / 1e9, 6)}

    def bridge_cost(self, src: str, dst: str, symbol: str, usd: float) -> tuple[float, dict]:
        """LI.FI quote (public, keyless; the quote needs an address but nothing is signed or sent). Returns total cost in USD."""
        if symbol not in C.EVM_TOKENS[src] or symbol not in C.EVM_TOKENS[dst]:
            raise ValueError(f"{symbol} is not in the token registry on both {src} and {dst}")
        dec = C.EVM_TOKENS[src][symbol][1]
        q = self.net.get(f"{C.LIFI}/quote", "lifi", {"fromChain": C.CHAIN_ID[src], "toChain": C.CHAIN_ID[dst], "fromToken": C.EVM_TOKENS[src][symbol][0],
                                                         "toToken": C.EVM_TOKENS[dst][symbol][0], "fromAmount": int(usd * 10**dec), "fromAddress": C.EVM_SIM_SENDER})
        e = q["estimate"]
        dec = C.EVM_TOKENS[src][symbol][1]
        px = float(q["action"]["fromToken"].get("priceUSD") or 1.0)
        loss = max(0.0, (int(e["fromAmount"]) - int(e["toAmount"])) / 10**dec * px)      # same token on both sides: raw-unit shortfall, never negative
        gas = sum(float(g.get("amountUSD") or 0) for g in e.get("gasCosts", []))
        fees = [(f["name"], f.get("amountUSD")) for f in e.get("feeCosts", [])]
        return loss + gas, {"tool": q.get("tool"), "amount_loss_usd": round(loss, 4), "bridge_gas_usd": round(gas, 4), "fees": fees,
                            "eta_seconds": e.get("executionDuration")}

    # ---- proposal -------------------------------------------------------------------------------------------------------------
    def evaluate(self, view: dict, cand: Pool) -> dict:
        usd = view["usd"]
        res: dict = {"pool": {"id": cand.id, "project": cand.project, "chain": cand.chain, "symbol": cand.symbol, "tvl_usd": round(cand.tvl_usd), "apy": round(cand.apy, 3),
                              "apy_base": cand.apy_base, "apy_reward": cand.apy_reward, "apy_mean_30d": cand.apy_mean_30d, "effective_apy": round(cand.effective_apy, 3),
                              "kind": cand.kind}, "reasons": []}
        spread = cand.effective_apy - view["apy_now"]
        res["spread_pp"] = round(spread, 3)
        src, dst = view["chain"], cand.chain.lower()
        try:
            if src == "solana" or dst == "solana":
                if src != dst:
                    raise ValueError("Solana <-> EVM moves need a bridge quote that is not wired in; not proposed")
                cost, detail = 2 * 5000 / 1e9 * self._sol_usd(), {"note": "Solana base fee only (2 txs x 5000 lamports); priority fees not included"}
            elif src == dst:
                a, da = self.gas_usd(src, "withdraw")
                b, db = self.gas_usd(dst, "supply")
                cost, detail = a + b, {"withdraw": da, "supply": db, "gas_proxy": "measured Aave V3 p25 gas used as a proxy for any lending-style withdraw/deposit"}
            else:
                a, da = self.gas_usd(src, "withdraw")
                b, db = self.gas_usd(dst, "supply")
                br, dbr = self.bridge_cost(src, dst, view["symbol"], usd)
                cost, detail = a + b + br, {"withdraw": da, "supply": db, "bridge": dbr}
        except (ValueError, SourceError, KeyError, StopIteration) as e:
            res["reasons"].append(f"cost unknown, not proposed: {e}")
            res["decision"] = "reject"
            return res
        res["cost_usd"], res["cost_detail"] = round(cost, 4), detail
        daily_gain = usd * spread / 100 / 365
        res["breakeven_days"] = round(cost / daily_gain, 2) if daily_gain > 0 else None
        res["net_gain_horizon_usd"] = round(daily_gain * self.p.horizon_days - cost, 2)
        if spread < self.p.min_spread_pp:
            res["reasons"].append(f"spread {spread:.2f}pp < min {self.p.min_spread_pp}pp")
        if res["breakeven_days"] is None or res["breakeven_days"] > self.p.max_breakeven_days:
            res["reasons"].append(f"break-even {res['breakeven_days']} days > max {self.p.max_breakeven_days}")
        res["decision"] = "propose" if not res["reasons"] else "reject"
        return res

    def _sol_usd(self) -> float:
        from .swap import SwapEngine
        return SwapEngine(self.net).sol_usd()

    def candidates(self, view: dict, extra_chains: bool = True) -> list[Pool]:
        allowed = {x for x in self.book.policy.allowed_protocols}
        out = []
        for p in llama_pools(self.net):
            ch = p.chain.lower()
            if p.symbol.upper() != view["symbol"] or p.id == view["pool_id"]:
                continue
            if ch not in self.book.policy.allowed_chains or (not extra_chains and ch != view["chain"]):
                continue
            if p.project not in allowed or p.tvl_usd < self.p.min_tvl_usd or not (0 < p.apy <= self.p.max_apy_pct):
                continue
            if p.exposure != "single" or p.il_risk != "no":
                continue
            if view["protocol"] == p.project and view["chain"] == ch:
                continue
            out.append(p)
        out.sort(key=lambda p: -p.effective_apy)
        return out

    def propose(self, position_id: str | None = None, top: int = 8) -> list[dict]:
        proposals = []
        for pos in self.book.positions():
            if position_id and pos["id"] != position_id:
                continue
            if pos["event"] == "defi_borrow" or not pos.get("approved", True):
                continue
            v = position_view(pos, self.net, self.reserves() if pos["event"] == "defi_supply" else None)
            if not v:
                continue
            evals = [self.evaluate(v, c) for c in self.candidates(v)[:top]]
            ok = sorted([e for e in evals if e["decision"] == "propose"], key=lambda e: -e["net_gain_horizon_usd"])
            best = ok[0] if ok else None
            rec = self.book.log_proposal(position=v, thresholds=self.p.__dict__, evaluated=evals, best=best,
                                         decision="propose" if best else "hold", status="proposed" if best else "no_move")
            proposals.append(rec)
        return proposals

    # ---- apply (PAPER move) -----------------------------------------------------------------------------------------------------------
    def apply(self, proposal_id: str) -> dict:
        prop = next((p for p in self.book.proposals() if p["id"] == proposal_id), None)
        if not prop:
            raise ValueError(f"unknown proposal {proposal_id}")
        if not prop.get("best"):
            raise ValueError(f"{proposal_id} has no move to apply (decision={prop['decision']})")
        if any(e["event"] == "defi_rebalance_move" and e.get("proposal") == proposal_id for e in self.book.events()):
            raise ValueError(f"{proposal_id} was already applied")
        pos = self.book.get_position(prop["position"]["id"])
        if not pos:
            raise ValueError("the position was closed or moved since the proposal")
        # state re-check: everything is re-read live, and the move must still clear every threshold
        llama_pools(self.net, refresh=True)
        self._reserves, self._gas = None, {}
        v = position_view(pos, self.net, self.reserves() if pos["event"] == "defi_supply" else None, refresh=False)
        cand = next((p for p in llama_pools(self.net) if p.id == prop["best"]["pool"]["id"]), None)
        if not v or not cand:
            raise SourceError("defillama-yields", "position or candidate pool is no longer listed")
        ev = self.evaluate(v, cand)
        recheck = {"ok": ev["decision"] == "propose", "spread_pp": ev["spread_pp"], "breakeven_days": ev.get("breakeven_days"), "cost_usd": ev.get("cost_usd"),
                   "reasons": ev["reasons"]}
        dst = cand.chain.lower()
        action = Action("rebalance", v["usd"], dst, cand.project, [v["symbol"]], simulated=True, sim_ok=recheck["ok"], sim_kind="state_recheck")
        new_pos = {"protocol": cand.project, "tokens": [v["symbol"]], "chain": dst, "usd": round(v["usd"] - ev.get("cost_usd", 0), 2), "kind": cand.kind,
                   "pool": {"id": cand.id, "project": cand.project, "chain": cand.chain, "symbol": cand.symbol}, "apy_pct": round(cand.effective_apy, 3),
                   "apy_base": cand.apy_base, "apy_reward": cand.apy_reward, "tvl_usd": round(cand.tvl_usd)}
        return self.book.record("defi_rebalance_move", "RM", action, proposal=proposal_id, from_position=pos["id"], new_position=new_pos, recheck=recheck,
                                cost_usd=ev.get("cost_usd"), spread_pp=ev["spread_pp"], breakeven_days=ev.get("breakeven_days"))
