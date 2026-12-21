"""Constants + read-only imports for the PAPER Prediction Market Optimizer API.
Nothing here deploys, signs, sends or uses a wallet/key. the sibling pbot-token, pbot-optimizer and pdvadsm asset-storage projects are imported READ-ONLY
(bytecode writing is disabled so no __pycache__ is created inside them)."""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

from decimal import Decimal  # noqa: E402
from pathlib import Path  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
LEDGER_PATH = ROOT / "ledger" / "api-paper.jsonl"
VAR = ROOT / "var"
PARTNERS_FILE = VAR / "partners.json"
CRED_DIR = VAR / "credentials"
IDEM_FILE = VAR / "idempotency.json"

# t265u: sibling folders relative to this project (bundled packages/ or the local parent directory).
TOKEN_DIR = ROOT.parent / "pbot-token"
OPTIMIZER_DIR = ROOT.parent / "pbot-optimizer"
STORAGE_DIR = next((ROOT.parent / n for n in ("pdvadsm-asset-storage", "pdvadsm/asset-storage") if (ROOT.parent / n).is_dir()), ROOT.parent / "pdvadsm-asset-storage")
for p in (TOKEN_DIR, STORAGE_DIR):
    if str(p) not in sys.path:
        sys.path.append(str(p))

from pbot_token import config as TC  # noqa: E402  (read-only reuse of the paper token package)

API_NAME = "Prediction Market Optimizer API"
API_VERSION = "v1"
MODE = "PAPER"
BIND_HOST = "127.0.0.1"                 # the server refuses any other host: no public exposure
SCOPES = ("token", "optimizer", "protection")

NAME, SYMBOL, MAX_SUPPLY, DECIMALS, STARTING_PRICE_USD = TC.NAME, TC.SYMBOL, TC.MAX_SUPPLY, TC.DECIMALS, TC.STARTING_PRICE_USD
PROTECTION_FEE_USD = TC.PROTECTION_FEE_USD
OWNER_SOL_ADDRESS, DESK_USDC_ADDRESS = TC.OWNER_SOL_ADDRESS, TC.DESK_USDC_ADDRESS

# Backing assets for principal protection (owner t195u: $USDY, $USYC, $OUSG or $USDC). Addresses as verified by the owner / the asset-storage token registry.
BACKINGS = ("USYC", "USDY", "OUSG", "USDC")
DEFAULT_BACKINGS = ("USYC", "USDY")      # automatic choice (same rule as the token + DeFi venue); OUSG / USDC only when the caller names them
BACKING_REGISTRY = {
    "USDY": {"name": "Ondo US Dollar Yield", "solana": "A1KLoBrKBde8Ty9qtNQUtq3C2ortoC3u7twggz7sEto6", "solana_decimals": 6, "ethereum": "0x96F6eF951840721AdBF46Ac996b59E0235CB985C",
             "price_source": "Ondo USDYOracleWrapper (Ethereum) via asset_storage LivePriceProvider"},
    "USYC": {"name": "Hashnote / Circle USYC", "solana": "7LWanZteUKtvFjv4MHYgKXXdAuCQYFPJysL9pxxdRQGn", "solana_decimals": 6, "ethereum": "0x136471a34f6ef19fE571EFFC1CA711fdb8E49f2b",
             "price_source": "usyc.hashnote.com/api/price + Circle-listed Ethereum oracle (asset_storage LivePriceProvider)"},
    "OUSG": {"name": "Ondo Short-Term US Government Treasuries", "solana": "i7u4r16TcsJTgq1kAG8opmVZyVnAKBwLKu6ZPMwzxNc", "solana_decimals": None,
             "ethereum": "0x1B19C19393e2d034D8Ff31ff34c81252FcBbee92", "price_source": "Ondo OndoOracle getAssetPrice(OUSG) on Ethereum, single source (asset_storage LivePriceProvider)"},
    "USDC": {"name": "USD Coin", "solana": TC.SOLANA_TOKENS["USDC"][0], "solana_decimals": 6, "ethereum": None,
             "price_source": "par assumption: USDC is counted at 1.00 USD (not a measured price)"},
}

VENUES = {   # paper venues tested by the optimizer (owner's list)
    "kalshi": {"usable": True, "note": "Kalshi paper venue (public data, no account)"},
    "polymarket": {"usable": False, "note": "research only (not open to US traders): never receives funds"},
    "sportsbook": {"usable": True, "note": "sportsbook-odds paper venue"},
    "pumpfun": {"usable": True, "note": "pump.fun paper venue (GeckoTerminal + DexScreener public data)"},
    "defi": {"usable": True, "note": "DeFi paper venue (farm / stake / swap)"},
    "casino": {"usable": True, "note": "casino paper venue (exact-math simulation only)"},
}
PURPOSES = TC.USE_PURPOSES                # bet, trade, gamble, other
