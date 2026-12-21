"""Per-source health probe (live) and product research notes. No keys, no accounts."""
from __future__ import annotations

import time

from . import config as C
from .net import EvmRpc, Net, SolRpc, SourceError
from .yields import llama_pools


def _probe(name: str, fn) -> dict:
    t0 = time.perf_counter()
    try:
        detail = fn()
        return {"source": name, "status": "working", "latency_ms": round((time.perf_counter() - t0) * 1000), "detail": detail}
    except SourceError as e:
        needs_key = any(x in e.msg for x in ("HTTP 401", "HTTP 402", "HTTP 403"))
        return {"source": name, "status": "needs key / blocks keyless" if needs_key else "FAILED", "latency_ms": round((time.perf_counter() - t0) * 1000), "detail": e.msg[:200]}
    except Exception as e:                                       # noqa: BLE001 - a probe must never crash the report
        return {"source": name, "status": "FAILED", "latency_ms": round((time.perf_counter() - t0) * 1000), "detail": repr(e)[:200]}


def probe_all(net: Net) -> list[dict]:
    sol, usdc = C.SOLANA_TOKENS["SOL"][0], C.SOLANA_TOKENS["USDC"][0]
    eth_usdc = C.EVM_TOKENS["ethereum"]["USDC"][0]
    weth = C.EVM_TOKENS["ethereum"]["WETH"][0]
    probes = {
        "jupiter quote (lite-api.jup.ag)": lambda: f"1 SOL -> {int(net.get(f'{C.JUPITER}/quote', 'jupiter', {'inputMint': sol, 'outputMint': usdc, 'amount': 10**9})['outAmount']) / 1e6:.4f} USDC",
        "dflow dev quote+tx (dev-quote-api.dflow.net)": lambda: "outAmount=" + net.get(f"{C.DFLOW_DEV}/order", "dflow-dev", {"inputMint": sol, "outputMint": usdc, "amount": 10**9, "userPublicKey": C.SOL_SIM_PAYERS[0]})["outAmount"],
        "dflow PRODUCTION (quote-api.dflow.net)": lambda: net.get("https://quote-api.dflow.net/quote", "dflow-prod", {"inputMint": sol, "outputMint": usdc, "amount": 10**9}, tries=1) and "ok",
        "paraswap (api.paraswap.io)": lambda: "1 WETH -> " + str(int(net.get(f"{C.PARASWAP}/prices", "paraswap", {"srcToken": weth, "srcDecimals": 18, "destToken": eth_usdc, "destDecimals": 6, "amount": 10**18, "side": "SELL", "network": 1})["priceRoute"]["destAmount"]) / 1e6) + " USDC",
        "kyberswap aggregator": lambda: "1 WETH -> " + str(int(net.get(f"{C.KYBER}/ethereum/api/v1/routes", "kyberswap", {"tokenIn": weth, "tokenOut": eth_usdc, "amountIn": 10**18}, {"x-client-id": "pbot-paper"})["data"]["routeSummary"]["amountOut"]) / 1e6) + " USDC",
        "fibrous / FibX router API (Base)": lambda: "outputAmount=" + net.get(f"{C.FIBROUS}/base/route", "fibrous", {"amount": 10**18, "tokenInAddress": C.EVM_TOKENS["base"]["WETH"][0], "tokenOutAddress": C.EVM_TOKENS["base"]["USDC"][0]})["outputAmount"],
        "li.fi bridge quote": lambda: "toAmountUSD=" + net.get(f"{C.LIFI}/quote", "lifi", {"fromChain": 1, "toChain": 8453, "fromToken": eth_usdc, "toToken": C.EVM_TOKENS["base"]["USDC"][0], "fromAmount": 1000 * 10**6, "fromAddress": C.EVM_SIM_SENDER})["estimate"]["toAmountUSD"],
        "aave v3 GraphQL (api.v3.aave.com)": lambda: f"{sum(len(m['reserves']) for m in net.graphql('{ markets(request:{chainIds:[1]}){ reserves{ isFrozen } } }')['markets'])} reserves (chain 1)",
        "defillama yields (yields.llama.fi)": lambda: f"{len(llama_pools(net))} pools",
        "defillama protocols (api.llama.fi)": lambda: f"{len(net.get(f'{C.LLAMA_API}/protocols', 'defillama-protocols', tries=2))} protocols",
        "marinade api": lambda: f"30d APY {net.get(f'{C.MARINADE}/msol/apy/30d', 'marinade-api')['value'] * 100:.3f}%",
        "jito kobe api": lambda: f"APY {net.post_read(f'{C.JITO}/stake_pool_stats', {'bucket_type': 'Daily', 'range_filter': {'start': '2026-12-10T00:00:00Z'}, 'sort_by': {'field': 'BlockTime', 'order': 'Desc'}}, 'jito-kobe')['apy'][-1]['data'] * 100:.3f}%",
        "solana public RPC": lambda: f"slot {SolRpc(net).call('getSlot', [])}",
        "ethereum public RPC (publicnode)": lambda: f"block {int(EvmRpc(net, 'ethereum').call('eth_blockNumber', []), 16)}",
        "base public RPC (publicnode)": lambda: f"block {int(EvmRpc(net, 'base').call('eth_blockNumber', []), 16)}",
        "arbitrum public RPC (publicnode)": lambda: f"block {int(EvmRpc(net, 'arbitrum').call('eth_blockNumber', []), 16)}",
        "bitcoin.com explorer JSON API": lambda: "block 840000 -> " + net.get("https://www.bitcoin.com/explorer/btc/block/840000/", "bitcoin.com-explorer", {"format": "json"})["data"]["hash"][:20] + "...",
        "nirholas/defi-agents JSON API (sperax.click)": lambda: f"{len(net.get('https://sperax.click/index.json', 'defi-agents')['agents'])} agent definitions",
        "odos quote (api.odos.xyz)": lambda: net.get("https://api.odos.xyz/info/chains", "odos", tries=1) and "ok",
    }
    return [_probe(k, v) for k, v in probes.items()]


PRODUCTS = [
    {"name": "nirholas/defi-agents", "what": "44 ready-made DeFi agent definitions (system prompts for yield, risk, trading, security) in 18 languages, served as a plain JSON API plus a Claude Code plugin.",
     "keyless_api": "yes: GET https://sperax.click/index.json, no key", "paper_use": "Yes as prompt/reference data only. It holds prompts, not market data or execution, so it adds no quotes or simulation.",
     "source": "github.com/nirholas/defi-agents (README, docs/API.md)"},
    {"name": "Orbs Agentic", "what": "Execution layer for AI agents: an agent submits an intent (autoswap, autolimit, secureswap, TWAP); an Orbs oracle verifies and cosigns, then the Orbs network executes and broadcasts. Ethereum, BNB, Polygon, Arbitrum, Base, Avalanche, Sonic, Linea.",
     "keyless_api": "NO: the product page says 'Get your API Key'; execution means signing and broadcasting", "paper_use": "No. It only executes (it cannot be used for read-only paper quotes without a key) and I did not request a key.",
     "source": "orbs.com/Introducing-Orbs-Agentic, docs.orbs.network/v3/protocols/orbs-agentic"},
    {"name": "FibX (Fibrous)", "what": "CLI + MCP server + agent-skill framework for swaps, transfers, balances and Aave V3 position management on Base, HyperEVM and Monad, powered by Fibrous routing. Signing goes through WalletConnect, a Privy server wallet, or an imported private key, bounded by a local signing-policy file.",
     "keyless_api": "PARTLY: the Fibrous router/quote API answers keyless (verified: Base WETH->USDC route). The FibX CLI itself manages wallets/keys.", "paper_use": "Yes, the Fibrous quote API only (used as a third quote on Base). The FibX CLI is not installed: it creates or imports wallets.",
     "source": "docs.fibrous.finance/fibx-agent, docs.fibrous.finance/api-reference/introduction"},
    {"name": "MoonPay CLI / MoonAgents (@moonpay/cli)", "what": "Non-custodial local HD wallets (OS keychain), swaps, bridges, DCA, limit orders, market data, fiat on/off-ramp via CLI (mp), local MCP server or REST API. Some features need a MoonPay account and KYC. MoonAgents is the desktop app bundling the CLI.",
     "keyless_api": "NO for anything useful: it needs a MoonPay login and creates local wallets", "paper_use": "Not installed (it would create a wallet and requires an account). Nothing in the paper path needs it.",
     "source": "support.moonpay.com articles 586583 and 586487"},
    {"name": "PayBox (MoonPay)", "what": "Payment vault / non-custodial wallet for AI agents: wallets, cards and secrets stay in the vault; agents get one-time cards or signed transactions behind passkey approval above a threshold; MCP connector, SDK and CLI; OAuth 2.1.",
     "keyless_api": "NO: OAuth/MCP account required; it exists to hold credentials and sign", "paper_use": "No. It is the opposite of paper mode (it signs and pays). Its design (limits, approvals, audit events) is mirrored in this package's guardrails instead.",
     "source": "docs.paybox.sh"},
    {"name": "DFlow", "what": "Solana trading infrastructure (spot swaps, prediction markets, tokenized equities).",
     "keyless_api": "YES for the developer endpoint https://dev-quote-api.dflow.net (rate-limited, testing only); production quote-api.dflow.net needs an x-api-key (the probe got HTTP 403)",
     "paper_use": "Yes: wired in as a second Solana quote + unsigned-tx source, simulated with simulateTransaction.", "source": "pond.dflow.net/get-started/endpoints, /api-key; live probe"},
    {"name": "Sodot", "what": "MPC key-management infrastructure (SDKs and a self-hosted 'vertex' signer) for custody and wallet companies.",
     "keyless_api": "NO: enterprise SDK/signer, not a data or quote API", "paper_use": "No. It is signing infrastructure; paper mode has no keys to protect.", "source": "docs.sodot.dev/mpc-infra/intro"},
    {"name": "bitcoin.com Explorer API", "what": "Free Bitcoin blockchain JSON ( ?format=json on tx/block/address pages) plus an MCP server.",
     "keyless_api": "YES (verified: block 840000 JSON)", "paper_use": "Yes as a read-only ledger/data source (BTC); not a trading venue.", "source": "bitcoin.com/explorer/api; live probe"},
]
