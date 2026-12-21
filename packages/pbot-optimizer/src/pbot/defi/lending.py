"""Lending & positions (PAPER): real Aave V3 market data (Aave's public GraphQL API) and Compound III (on-chain, public RPC).

Paper positions are simulated against the LIVE reserve state (frozen/paused flags, caps, liquidity, LTV, liquidation threshold, prices) and a
simulated health factor. Nothing is ever deposited, borrowed or approved on chain.
"""
from __future__ import annotations

import statistics
from dataclasses import dataclass, field

from . import config as C
from .keccak import selector, topic
from .net import EvmRpc, Net, SourceError, addr_word, decode_string, words, word

AAVE_CHAINS = {"ethereum": 1, "base": 8453, "arbitrum": 42161}
_RES = """underlyingToken{symbol address decimals} usdExchangeRate isFrozen isPaused size{usd}
 supplyInfo{apy{value} maxLTV{value} liquidationThreshold{value} liquidationBonus{value} canBeCollateral supplyCapReached total{value}}
 borrowInfo{apy{value} utilizationRate{value} availableLiquidity{usd} total{usd} borrowCapReached reserveFactor{value}}"""


@dataclass
class Reserve:
    protocol: str
    chain: str
    symbol: str
    address: str
    decimals: int
    price_usd: float
    supply_apy_pct: float
    borrow_apy_pct: float | None
    utilization_pct: float | None
    ltv_pct: float
    liq_threshold_pct: float
    liq_bonus_pct: float
    can_collateral: bool
    size_usd: float
    available_liquidity_usd: float | None
    borrowable: bool
    frozen: bool
    paused: bool
    supply_cap_reached: bool
    market: str = ""
    market_address: str = ""

    @property
    def active(self) -> bool:
        return not self.frozen and not self.paused


def _pct(x) -> float:
    return float(x["value"]) * 100


CORE_MARKETS = {"ethereum": "AaveV3Ethereum", "base": "AaveV3Base", "arbitrum": "AaveV3Arbitrum"}


def aave_reserves(net: Net, chains: list[str] | None = None, core_only: bool = True) -> list[Reserve]:
    chains = chains or list(AAVE_CHAINS)
    ids = ",".join(str(AAVE_CHAINS[c]) for c in chains)
    d = net.graphql("{ markets(request:{chainIds:[%s]}){ name address chain{chainId} reserves{ %s } } }" % (ids, _RES))
    inv = {v: k for k, v in AAVE_CHAINS.items()}
    out: list[Reserve] = []
    for m in d["markets"]:
        chain = inv[m["chain"]["chainId"]]
        if core_only and m["name"] != CORE_MARKETS[chain]:
            continue                          # Aave also runs isolated/other instances (Prime, EtherFi, ...) with the same symbols
        for r in m["reserves"]:
            s, b, t = r["supplyInfo"], r.get("borrowInfo"), r["underlyingToken"]
            out.append(Reserve("aave-v3", chain, t["symbol"], t["address"], t["decimals"], float(r["usdExchangeRate"]), _pct(s["apy"]),
                               _pct(b["apy"]) if b else None, _pct(b["utilizationRate"]) if b else None, _pct(s["maxLTV"]), _pct(s["liquidationThreshold"]),
                               _pct(s["liquidationBonus"]),
                               bool(s["canBeCollateral"]), float(r["size"]["usd"]), float(b["availableLiquidity"]["usd"]) if b else None,
                               bool(b) and not b.get("borrowCapReached", False), bool(r["isFrozen"]), bool(r["isPaused"]), bool(s["supplyCapReached"]), m["name"], m["address"]))
    return out


# ---- Compound III (Comet) ------------------------------------------------------------------------------------------------------------
S = {n: selector(n) for n in ["baseToken()", "totalSupply()", "totalBorrow()", "getUtilization()", "getSupplyRate(uint256)", "getBorrowRate(uint256)",
                              "numAssets()", "getAssetInfo(uint8)", "baseTokenPriceFeed()", "getPrice(address)", "symbol()", "decimals()"]}


@dataclass
class CometCollateral:
    symbol: str
    address: str
    price_usd: float
    borrow_cf_pct: float
    liquidate_cf_pct: float
    supply_cap_raw: int
    scale: int


@dataclass
class Comet:
    chain: str
    name: str
    address: str
    base_symbol: str
    base_address: str
    base_decimals: int
    base_price_usd: float
    utilization_pct: float
    supply_apr_pct: float
    supply_apy_pct: float
    borrow_apr_pct: float
    borrow_apy_pct: float
    total_supply_usd: float
    total_borrow_usd: float
    collaterals: list[CometCollateral] = field(default_factory=list)


def comet_markets(net: Net, chains: list[str] | None = None, eth_usd: float | None = None) -> list[Comet]:
    out = []
    for m in C.COMET:
        if chains and m["chain"] not in chains:
            continue
        rpc = EvmRpc(net, m["chain"])
        a = m["address"]
        call = lambda sig, data="": rpc.eth_call(a, S[sig] + data)          # noqa: E731
        base = "0x" + call("baseToken()")[-40:]
        dec = words(call("decimals()"))[0]
        util = words(call("getUtilization()"))[0]
        sr = words(call("getSupplyRate(uint256)", word(util)))[0] / 1e18
        br = words(call("getBorrowRate(uint256)", word(util)))[0] / 1e18
        feed = "0x" + call("baseTokenPriceFeed()")[-40:]
        unit = 1.0
        if m["base"] == "WETH":                # the WETH comet prices everything in ETH; convert with the Aave oracle's ETH/USD
            if not eth_usd:
                continue
            unit = eth_usd
        price = words(call("getPrice(address)", addr_word(feed)))[0] / 1e8 * unit
        ts, tb = words(call("totalSupply()"))[0], words(call("totalBorrow()"))[0]
        known = C.EVM_TOKENS[m["chain"]].get(m["base"], (None,))[0]
        if known and base.lower() != known.lower():
            raise SourceError("compound-onchain", f"{m['name']} baseToken {base} != expected {known}")
        sym = decode_string(rpc.eth_call(base, S["symbol()"]))
        cols = []
        for i in range(words(call("numAssets()"))[0]):
            w = words(call("getAssetInfo(uint8)", word(i)))
            ca, pf = "0x" + f"{w[1]:040x}", "0x" + f"{w[2]:040x}"
            cs = decode_string(rpc.eth_call(ca, S["symbol()"]))
            cp = words(call("getPrice(address)", addr_word(pf)))[0] / 1e8 * unit
            cols.append(CometCollateral(cs, ca, cp, w[4] / 1e18 * 100, w[5] / 1e18 * 100, w[7], w[3]))
        apy = lambda r: ((1 + r) ** C.SECONDS_PER_YEAR - 1) * 100          # noqa: E731
        out.append(Comet(m["chain"], m["name"], a, sym, base, dec, price, util / 1e18 * 100, sr * C.SECONDS_PER_YEAR * 100, apy(sr),
                         br * C.SECONDS_PER_YEAR * 100, apy(br), ts / 10**dec * price, tb / 10**dec * price, cols))
    return out


# ---- health factor -------------------------------------------------------------------------------------------------------------------
@dataclass
class Collateral:
    symbol: str
    amount: float
    price_usd: float
    ltv_pct: float
    liq_threshold_pct: float

    @property
    def usd(self) -> float:
        return self.amount * self.price_usd


def health_factor(collaterals: list[Collateral], debt_usd: float) -> float:
    if debt_usd <= 0:
        return float("inf")
    return sum(c.usd * c.liq_threshold_pct / 100 for c in collaterals) / debt_usd


def max_borrow_usd(collaterals: list[Collateral]) -> float:
    return sum(c.usd * c.ltv_pct / 100 for c in collaterals)


def liquidation_drop_pct(collaterals: list[Collateral], debt_usd: float) -> float | None:
    """How far (uniformly) collateral prices can fall before HF hits 1.0."""
    cap = sum(c.usd * c.liq_threshold_pct / 100 for c in collaterals)
    return None if debt_usd <= 0 or cap <= 0 else max(0.0, (1 - debt_usd / cap) * 100)


def find(res: list[Reserve], chain: str, symbol: str) -> Reserve:
    """Aave can list two reserves with the same symbol on a chain (e.g. frozen bridged USDC.e and native USDC): prefer active, then largest."""
    m = sorted([r for r in res if r.chain == chain and r.symbol.upper() == symbol.upper()], key=lambda r: (not r.active, -r.size_usd))
    if not m:
        raise ValueError(f"{symbol} is not an Aave V3 reserve on {chain}")
    return m[0]


def plan_supply(res: list[Reserve], chain: str, symbol: str, amount: float) -> dict:
    r = find(res, chain, symbol)
    problems = []
    if not r.active:
        problems.append(f"reserve is {'frozen' if r.frozen else 'paused'}")
    if r.supply_cap_reached:
        problems.append("supply cap reached")
    return {"reserve": r, "usd": amount * r.price_usd, "problems": problems, "apy_pct": r.supply_apy_pct}


def plan_borrow(res: list[Reserve], chain: str, collateral: dict[str, float], borrow_symbol: str, borrow_amount: float) -> dict:
    cols, problems = [], []
    for sym, amt in collateral.items():
        r = find(res, chain, sym)
        if not r.active or not r.can_collateral or r.ltv_pct <= 0:
            problems.append(f"{sym} cannot be used as collateral right now (frozen/paused/LTV 0)")
        cols.append(Collateral(sym.upper(), amt, r.price_usd, r.ltv_pct, r.liq_threshold_pct))
    b = find(res, chain, borrow_symbol)
    debt = borrow_amount * b.price_usd
    if not b.active or not b.borrowable or b.borrow_apy_pct is None:
        problems.append(f"{borrow_symbol} is not borrowable right now")
    if b.available_liquidity_usd is not None and debt > b.available_liquidity_usd:
        problems.append(f"only ${b.available_liquidity_usd:,.0f} of {borrow_symbol} liquidity is available")
    if debt > max_borrow_usd(cols):
        problems.append(f"borrow ${debt:,.0f} exceeds the max LTV capacity ${max_borrow_usd(cols):,.0f}")
    hf = health_factor(cols, debt)
    return {"collateral": cols, "borrow": b, "debt_usd": debt, "hf": hf, "liq_drop_pct": liquidation_drop_pct(cols, debt), "problems": problems,
            "collateral_usd": sum(c.usd for c in cols), "carry_apy_pct": None}


# ---- measured gas for Aave V3 actions (real recent transactions, not constants) ----------------------------------------------------------
EVENTS = {"supply": "Supply(address,address,address,uint256,uint16)", "borrow": "Borrow(address,address,address,uint256,uint8,uint256,uint16)",
          "withdraw": "Withdraw(address,address,address,uint256)", "repay": "Repay(address,address,address,uint256,bool)"}


LOG_WINDOW = {"ethereum": 600, "base": 900, "arbitrum": 8000}      # ~20 / ~30 / ~33 minutes of blocks


def measured_gas(net: Net, chain: str, pool: str, blocks: int | None = None, per_event: int = 12) -> dict:
    """gasUsed of recent real Aave V3 transactions per action (receipts from public RPCs); `gas_used` is the 25th percentile = a plain direct call."""
    rpc = EvmRpc(net, chain, C.EVM_RPC_LOGS.get(chain))
    head = int(rpc.call("eth_blockNumber", []), 16)
    blocks = blocks or LOG_WINDOW[chain]
    res = {}
    for name, sig in EVENTS.items():
        logs = rpc.call("eth_getLogs", [{"address": pool, "fromBlock": hex(head - blocks), "toBlock": "latest", "topics": [topic(sig)]}])
        txs = list(dict.fromkeys(l["transactionHash"] for l in logs))[-per_event:]
        used = []
        for h in txs:
            rc = rpc.call("eth_getTransactionReceipt", [h])
            if rc and rc.get("status") == "0x1":
                used.append(int(rc["gasUsed"], 16))
        used.sort()
        res[name] = {"gas_used": int(used[max(0, (len(used) - 1) // 4)]) if used else None, "median_gas": int(statistics.median(used)) if used else None,
                     "min_gas": used[0] if used else None, "samples": len(used),
                     "basis": "25th percentile of recent real receipts (the median is inflated by router/leverage/bot transactions)"}
    return res
