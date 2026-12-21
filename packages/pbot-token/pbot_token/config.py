"""Constants for the PAPER $pBOT model. No credentials of any kind. Public addresses only (labels for computed amounts; nothing is ever sent)."""
from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path


def _treasury_env(name: str) -> str:
    """t265u (public bundle): treasury address from the environment ("" when unset); never hardcoded."""
    import os
    return os.environ.get(name, "").strip()

ROOT = Path(__file__).resolve().parents[1]
LEDGER_PATH = ROOT / "ledger" / "pbot-token-paper.jsonl"

NAME = "Prediction Market Optimizer"
SYMBOL = "$pBOT"
MAX_SUPPLY = Decimal(100_000_000)                 # owner's t188u
DECIMALS = 18                                     # owner decision t192u ("Start the $pBOT price at $5 and with 18 decimals"); was 6 (design parameter) before t192u
DECIMALS_NOTE = "18 decimals: owner decision t192u"
STARTING_PRICE_USD = Decimal("5")                   # owner's defined starting price, t192u
STARTING_PRICE_LABEL = "owner's starting price $5 (t192u)"
PUMPFUN_STANDARD_SUPPLY = Decimal(1_000_000_000)  # public pump.fun docs (see test-runs/pumpfun-supply-finding.md)

OWNER_SOL_ADDRESS = _treasury_env("ENCREAZE_TREASURY_SOL_ADDRESS")     # owner's Solana address (25% of winnings, as SOL)
DESK_USDC_ADDRESS = _treasury_env("ENCREAZE_TREASURY_USDC_ADDRESS")     # trading desk USDC address (25% of winnings, as USDC)

# read-only sources (this package never writes to them)
OPTIMIZER_DIR = ROOT.parent / "pbot-optimizer"            # t265u: sibling folder (bundled packages/ or local parent)
DEFI_LEDGER = OPTIMIZER_DIR / "ledger" / "defi-paper.jsonl"
KALSHI_LEDGER = OPTIMIZER_DIR / "ledger" / "paper-ledger.jsonl"
STORAGE_DIR = next((ROOT.parent / n for n in ("pdvadsm-asset-storage", "pdvadsm/asset-storage") if (ROOT.parent / n).is_dir()), ROOT.parent / "pdvadsm-asset-storage")

JUPITER_QUOTE = "https://lite-api.jup.ag/swap/v1/quote"
JUPITER_PRICE = "https://api.jup.ag/price/v3"
COINGECKO = "https://api.coingecko.com/api/v3/simple/price?ids=solana,marinade-staked-sol&vs_currencies=usd"

SOLANA_TOKENS = {   # symbol -> (mint, decimals); same registry as the DeFi venue (pbot.defi.config.SOLANA_TOKENS) plus the two backing tokens
    "SOL": ("So11111111111111111111111111111111111111112", 9),
    "USDC": ("EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", 6),
    "USDT": ("Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB", 6),
    "JUP": ("JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN", 6),
    "MSOL": ("mSoLzYCxHdYgdzU16g5QSh3i5K3z3KZK7ytfqcJm7So", 9),
    "JITOSOL": ("J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn", 9),
    "BONK": ("DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263", 5),
    "WIF": ("EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm", 6),
    "USDY": ("A1KLoBrKBde8Ty9qtNQUtq3C2ortoC3u7twggz7sEto6", 6),
    "USYC": ("7LWanZteUKtvFjv4MHYgKXXdAuCQYFPJysL9pxxdRQGn", 6),
}
BACKINGS = ("USYC", "USDY")                       # owner's order, same as the DeFi venue
PAY_ASSETS = ("SOL", "USDC")                      # what a buyer can pay with (owner: "buyer pays (SOL/USDC)")
PROTECTION_FEE_USD = Decimal(20)                  # owner decision t193u: "Make the cost $20 to enable principal protection for $pBOT (and allocate the $20 to the principal protection reserves)"
PROTECTION_FEE_NOTE = "owner decision t193u: $20 to enable principal protection, allocated to the principal protection reserves"
PROTECTION_PAY_ASSETS = ("USDC", "SOL")           # the fee can be paid in USDC (par) or SOL (valued at a real SOL price)
USE_PURPOSES = ("bet", "trade", "gamble", "other")  # purposes a holder's funds could be put to (protected holders: all refused)
PLACEHOLDER_SLOT = "_____"                        # the unnamed fifth feature in the owner's list


def storage():
    """Import the PD-VADSM asset storage modules (stdlib only) read-only."""
    p = str(STORAGE_DIR)
    if p not in sys.path:
        sys.path.append(p)
    from asset_storage import denomination, model, prices, settlement
    return denomination, model, prices, settlement


def optimizer_split():
    """Import the optimizer's pbot.split / pbot.config (stdlib-only modules) read-only."""
    p = str(OPTIMIZER_DIR / "src")
    if p not in sys.path:
        sys.path.append(p)
    from pbot import config, split
    return config, split
