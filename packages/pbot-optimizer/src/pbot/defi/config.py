"""Endpoints, token registry and default policy values for the PAPER-ONLY DeFi venue. No credentials of any kind."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
LEDGER_PATH = ROOT / "ledger" / "defi-paper.jsonl"
POLICY_PATH = ROOT / "ledger" / "defi-policy.json"
OUT_DIR = ROOT / "test-runs" / "defi"

# ---- public, keyless endpoints ----------------------------------------------------------------------------------------
JUPITER = "https://lite-api.jup.ag/swap/v1"            # quote (GET) + unsigned swap tx builder (POST /swap)
DFLOW_DEV = "https://dev-quote-api.dflow.net"          # keyless developer endpoint (rate-limited, testing only per DFlow docs)
PARASWAP = "https://api.paraswap.io"
KYBER = "https://aggregator-api.kyberswap.com"
FIBROUS = "https://api.fibrous.finance"                # FibX's router API (Base / HyperEVM / Monad / Citrea / Starknet)
LIFI = "https://li.quest/v1"
AAVE_GQL = "https://api.v3.aave.com/graphql"
LLAMA_YIELDS = "https://yields.llama.fi"
LLAMA_API = "https://api.llama.fi"
MARINADE = "https://api.marinade.finance"
JITO = "https://kobe.mainnet.jito.network/api/v1"
SOLANA_RPC = "https://api.mainnet-beta.solana.com"
EVM_RPC = {"ethereum": "https://ethereum-rpc.publicnode.com", "base": "https://base-rpc.publicnode.com",
           "arbitrum": "https://arbitrum-one-rpc.publicnode.com"}
EVM_RPC_LOGS = {"arbitrum": "https://arb1.arbitrum.io/rpc"}   # publicnode's Arbitrum endpoint only serves ~100 blocks of logs; Arbitrum's own public RPC serves more
CHAIN_ID = {"ethereum": 1, "base": 8453, "arbitrum": 42161}
CHAIN_ALIASES = {"eth": "ethereum", "mainnet": "ethereum", "ethereum": "ethereum", "base": "base", "arb": "arbitrum",
                 "arbitrum": "arbitrum", "sol": "solana", "solana": "solana"}
NATIVE_EVM = "0xEeeeeEeeeEeEeeEeEeEeeEEEeeeeEeeeeeeeEEeE"

# Public, well-funded ADDRESSES used only as the payer/sender of an UNSIGNED transaction that is simulated. Public exchange wallets;
# nobody's key is involved and nothing is signed. The user's own pump.fun wallet (6hf5...) holds ~0.004 SOL so it cannot pass a swap simulation.
SOL_SIM_PAYERS = ["5tzFkiKscXHK5ZXCGbXZxdw7gTjjD1mBwuoFbhUvuAi9", "GJRs4FwHtemZ5ZE9x3FNvJ8TMwitKTh21yxdRPqn7npE",
                  "H8sMJSCQxfKiFTCfDR3DUMLPwcRbM61LGFJ8N4dK3WjS", "AC5RDfQFmDS1deWZos921JfqscXdByf8BKHs5ACWjtW2",
                  "53unSgGWqEWANcPYRF35B2Bgf8BkszUtcccKiXwGGLyr", "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM"]
EVM_SIM_SENDER = "0xd8dA6BF26964aF9D7eEd9e03E53415D37aA96045"      # public address; balance is topped up via an eth_call state override if needed

# ---- token registry: symbol -> (address/mint, decimals). Decimals are re-verified on chain by `./pbot-defi tokens`. -------------------
SOLANA_TOKENS = {
    "SOL": ("So11111111111111111111111111111111111111112", 9),
    "USDC": ("EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", 6),
    "USDT": ("Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB", 6),
    "JUP": ("JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN", 6),
    "MSOL": ("mSoLzYCxHdYgdzU16g5QSh3i5K3z3KZK7ytfqcJm7So", 9),
    "JITOSOL": ("J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn", 9),
    "BONK": ("DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263", 5),
    "WIF": ("EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm", 6),
}
EVM_TOKENS = {
    "ethereum": {
        "ETH": (NATIVE_EVM, 18), "WETH": ("0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2", 18),
        "USDC": ("0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48", 6), "USDT": ("0xdAC17F958D2ee523a2206206994597C13D831ec7", 6),
        "DAI": ("0x6B175474E89094C44Da98b954EedeAC495271d0F", 18), "WBTC": ("0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599", 8),
        "LINK": ("0x514910771AF9Ca656af840dff83E8264EcF986CA", 18), "AAVE": ("0x7Fc66500c84A76Ad7e9c93437bFc5Ac33E2DDaE9", 18),
        "UNI": ("0x1f9840a85d5aF5bf1D1762F925BDADdC4201F984", 18),
    },
    "base": {
        "ETH": (NATIVE_EVM, 18), "WETH": ("0x4200000000000000000000000000000000000006", 18),
        "USDC": ("0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913", 6),
    },
    "arbitrum": {
        "ETH": (NATIVE_EVM, 18), "WETH": ("0x82aF49447D8a07e3bd95BD0d56f35241523fBab1", 18),
        "USDC": ("0xaf88d065e77c8cC2239327C5EDb3A432268e5831", 6),
    },
}

# ---- Compound III (Comet) markets (addresses from Compound's published deployments; verified on chain by the snapshot) ------------
COMET = [
    {"chain": "ethereum", "name": "cUSDCv3", "address": "0xc3d688B66703497DAA19211EEdff47f25384cdc3", "base": "USDC"},
    {"chain": "ethereum", "name": "cWETHv3", "address": "0xA17581A9E3356d9A858b789D68B4d866e593aE94", "base": "WETH"},
    {"chain": "base", "name": "cUSDCv3", "address": "0xb125E6687d4313864e53df431d5425969c15Eb2F", "base": "USDC"},
    {"chain": "arbitrum", "name": "cUSDCv3", "address": "0x9c4ec768c28520B50860ea7a15bd7213a9fF58bf", "base": "USDC"},
]
AAVE_POOL = {"ethereum": "0x87870Bca3F3fD6335C3F4ce8392D69350B4fA4E2"}   # Aave V3 Ethereum Pool (also returned by the Aave API as market address)
SECONDS_PER_YEAR = 365 * 24 * 3600

# ---- default policy (editable through ledger/defi-policy.json; see guardrails.py) ----------------------------------------------------
DEFAULT_POLICY = {
    "per_trade_max_usd": 5000.0,
    "daily_max_usd": 15000.0,
    "approval_over_usd": 2500.0,          # above this a paper action stays 'pending_approval' until `./pbot-defi approve <id>`
    "max_price_impact_pct": 1.0,
    "min_health_factor": 1.5,
    "require_simulation": True,
    "allowed_chains": ["solana", "ethereum", "base", "arbitrum"],
    "allowed_tokens": ["SOL", "USDC", "USDT", "DAI", "JUP", "MSOL", "JITOSOL", "ETH", "WETH", "WBTC", "WSTETH", "BONK", "WIF", "LINK", "AAVE", "UNI"],
    "allowed_protocols": ["jupiter", "dflow", "paraswap", "kyberswap", "fibrous", "aave-v3", "compound-v3", "marinade", "marinade-finance", "marinade-liquid-staking", "jito",
                          "jito-liquid-staking", "lido", "rocket-pool", "morpho-blue", "morpho-v1", "spark-savings", "sparklend", "fluid-lending",
                          "kamino-lend", "jupiter-lend", "sky-lending", "pbot-farm", "pbot-pstake"],
}
REBALANCE = {"min_spread_pp": 1.0, "max_breakeven_days": 30.0, "min_tvl_usd": 50_000_000.0, "max_apy_pct": 40.0, "horizon_days": 90.0}
