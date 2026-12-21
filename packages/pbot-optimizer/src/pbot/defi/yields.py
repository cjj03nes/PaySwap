"""Staking / farming / lending yield data (PAPER): DefiLlama yields + Marinade + Jito, plus RWA (tokenized treasuries) as data sources."""
from __future__ import annotations

from dataclasses import dataclass

from . import config as C
from .net import Net, SourceError

STABLES = {"USDC", "USDT", "DAI", "USDS", "PYUSD", "FDUSD", "USDE", "USD1", "GHO", "LUSD"}
RWA_SYMBOLS = {"USDY", "OUSG", "BUIDL", "USTB", "USYC", "BENJI", "TBILL", "USDTB", "STBT", "WTGXX", "JTRSY", "ACRED", "VBILL", "BUIDL-I"}


@dataclass
class Pool:
    id: str
    chain: str
    project: str
    symbol: str
    tvl_usd: float
    apy: float
    apy_base: float | None
    apy_reward: float | None
    apy_mean_30d: float | None
    stablecoin: bool
    il_risk: str
    exposure: str

    @property
    def effective_apy(self) -> float:
        """Conservative: base APY + half of reward APY (rewards are volatile), capped by the 30-day mean when available."""
        e = (self.apy_base or 0.0) + 0.5 * (self.apy_reward or 0.0) if (self.apy_base is not None or self.apy_reward) else self.apy
        return min(e, self.apy_mean_30d) if self.apy_mean_30d is not None else e

    @property
    def kind(self) -> str:
        if self.exposure == "multi" or self.il_risk == "yes":
            return "farming"
        if self.project in ("lido", "rocket-pool", "marinade-liquid-staking", "jito-liquid-staking", "binance-staked-eth", "coinbase-wrapped-staked-eth", "ether.fi-stake"):
            return "staking"
        return "lending/yield"


def _pool(p: dict) -> Pool:
    return Pool(p["pool"], p["chain"], p["project"], p["symbol"], float(p.get("tvlUsd") or 0), float(p.get("apy") or 0), p.get("apyBase"), p.get("apyReward"),
                p.get("apyMean30d"), bool(p.get("stablecoin")), str(p.get("ilRisk")), str(p.get("exposure")))


_CACHE: dict[int, list[Pool]] = {}


def llama_pools(net: Net, refresh: bool = False) -> list[Pool]:
    if refresh or id(net) not in _CACHE:
        d = net.get(f"{C.LLAMA_YIELDS}/pools", "defillama-yields", tries=2)
        if d.get("status") != "success":
            raise SourceError("defillama-yields", f"status={d.get('status')}")
        _CACHE[id(net)] = [_pool(p) for p in d["data"]]
    return _CACHE[id(net)]


def get_pool(net: Net, pool_id: str, refresh: bool = False) -> Pool:
    m = [p for p in llama_pools(net, refresh) if p.id == pool_id]
    if not m:
        raise ValueError(f"DefiLlama pool {pool_id} not found")
    return m[0]


def scan(net: Net, min_tvl: float = 50e6, max_apy: float = 40.0, chains: tuple = ("Ethereum", "Base", "Arbitrum", "Solana"), stable_only: bool = False,
         protocols: set | None = None, symbol: str | None = None, top: int = 15) -> list[Pool]:
    out = [p for p in llama_pools(net) if p.chain in chains and p.tvl_usd >= min_tvl and 0 < p.apy <= max_apy and (not stable_only or p.stablecoin)
           and (protocols is None or p.project in protocols) and (symbol is None or p.symbol.upper() == symbol.upper())]
    out.sort(key=lambda p: -p.effective_apy)
    return out[:top]


def staking_rates(net: Net) -> dict:
    """Solana liquid staking: Marinade (mSOL) and Jito (JitoSOL) from their own public APIs, cross-checked against DefiLlama."""
    out: dict = {}
    try:
        m30 = net.get(f"{C.MARINADE}/msol/apy/30d", "marinade-api")
        m7 = net.get(f"{C.MARINADE}/msol/apy/7d", "marinade-api")
        out["marinade"] = {"apy_30d_pct": m30["value"] * 100, "apy_7d_pct": m7["value"] * 100, "msol_price_sol": m30["end_price"], "as_of": m30["end_time"]}
    except SourceError as e:
        out["marinade"] = {"error": str(e)}
    try:
        j = net.post_read(f"{C.JITO}/stake_pool_stats", {"bucket_type": "Daily", "range_filter": {"start": "2026-12-01T00:00:00Z"},
                                                          "sort_by": {"field": "BlockTime", "order": "Desc"}}, "jito-kobe")
        last = j["apy"][-1]
        out["jito"] = {"apy_pct": last["data"] * 100, "as_of": last["date"], "tvl_sol": j["tvl"][-1]["data"] / 1e9}
    except SourceError as e:
        out["jito"] = {"error": str(e)}
    try:
        ps = llama_pools(net)
        out["llama_cross_check"] = {p.project + ":" + p.symbol: round(p.apy, 3) for p in ps if p.chain == "Solana" and ("marinade" in p.project or p.project == "jito-liquid-staking")
                                    and p.symbol.upper() in ("MSOL", "JITOSOL") and p.tvl_usd > 1e6}
    except SourceError as e:
        out["llama_cross_check"] = {"error": str(e)}
    return out


def rwa_sources(net: Net, top: int = 8) -> dict:
    """RWA as paper data: DefiLlama's RWA category (protocols/TVL) and any yield pools on tokenized-treasury symbols."""
    prot = net.get(f"{C.LLAMA_API}/protocols", "defillama-protocols", tries=2)
    rwa = sorted([p for p in prot if p.get("category") == "RWA" and (p.get("tvl") or 0) > 0], key=lambda p: -(p["tvl"] or 0))
    pools = [p for p in llama_pools(net) if p.symbol.upper() in RWA_SYMBOLS and p.tvl_usd > 1e6]
    pools.sort(key=lambda p: -p.tvl_usd)
    return {"rwa_protocols_total": len(rwa), "top_by_tvl": [(p["name"], round(p["tvl"] / 1e6, 1)) for p in rwa[:top]],
            "tokenized_treasury_pools": [(p.project, p.chain, p.symbol, round(p.tvl_usd / 1e6, 1), round(p.apy, 2)) for p in pools[:top]],
            "other_public_sources": ["DefiLlama RWA protocols (api.llama.fi/protocols, category RWA)", "DefiLlama yields (yields.llama.fi/pools)",
                                     "Issuer sites for NAV / yield of tokenized funds (not scraped here)"]}
