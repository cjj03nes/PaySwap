"""ENCREAZE constants and READ-ONLY imports of the existing paper systems.
Nothing here deploys, signs, sends, or uses a wallet/key. The existing projects are imported with bytecode writing disabled and are never written:
every ENCREAZE record goes to this site's own ledgers (default <repo root>/ledger/)."""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

from pathlib import Path  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"
DEFAULT_LEDGER_DIR = ROOT / "ledger"

import os  # noqa: E402

# t265u: the imported paper projects are located without any hardcoded absolute path. Resolution order for each project:
#   1. ENCREAZE_PACKAGES_DIR (optional override; the directory that holds the project folders),
#   2. the bundled ROOT / "packages" (packages/pbot-api, packages/pbot-optimizer, packages/pbot-token, packages/pdvadsm-asset-storage),
#   3. the sibling parent directory ROOT.parent (../pbot-api, ../pbot-optimizer, ../pbot-token, ../pdvadsm/asset-storage) for local development.
_SIBLINGS = {"pbot-api": ("pbot-api",), "pbot-optimizer": ("pbot-optimizer",), "pbot-token": ("pbot-token",),
             "pdvadsm-asset-storage": ("pdvadsm-asset-storage", "pdvadsm/asset-storage")}


def _packages_bases() -> list:
    bases = []
    override = os.environ.get("ENCREAZE_PACKAGES_DIR", "").strip()
    if override:
        bases.append(Path(override).expanduser())
    bases += [ROOT / "packages", ROOT.parent]
    return bases


def _find_sibling(name: str) -> Path:
    bases = _packages_bases()
    for base in bases:
        for rel in _SIBLINGS[name]:
            cand = base / rel
            if cand.is_dir():
                return cand
    return bases[0] / _SIBLINGS[name][0]


PACKAGES_DIR = next((b for b in _packages_bases() if b.is_dir()), ROOT.parent)
API_DIR = _find_sibling("pbot-api")
OPTIMIZER_DIR = _find_sibling("pbot-optimizer")
TOKEN_DIR = _find_sibling("pbot-token")
STORAGE_DIR = _find_sibling("pdvadsm-asset-storage")
for _p in (API_DIR, OPTIMIZER_DIR / "src", TOKEN_DIR, STORAGE_DIR):
    if str(_p) not in sys.path:
        sys.path.append(str(_p))

# t265u: copy whitelisted values from the encrypted ENCREAZE_PRIVATE_ENV_ENC bundle into the process environment (only names not already set),
# so the bundled read-only paper projects, which read ENCREAZE_TREASURY_* from os.environ, see the same values.
from . import private_env as PE  # noqa: E402
for _k, _v in PE.load_private_env().items():
    if _v and not os.environ.get(_k, "").strip():
        os.environ[_k] = _v

from pbot_api import config as AC  # noqa: E402
from pbot_token import config as TC  # noqa: E402

SITE = "ENCREAZE"
HEADLINE = "WELCOME TO ENCREAZE; A WEB3 ECOSYSTEM BUILT UPON PRINCIPAL PROTECTION"
LLC = "Extensive Field Noncustodial Holdings LLC"

# t240u / t265u: owner & founder account (Manage Company + paper revenue attribution). Read from the environment at runtime so
# deployments and tests can set it; the personal address is never hardcoded. Default when unset: "owner@encreaze.example".
DEFAULT_OWNER_EMAIL = "owner@encreaze.example"


def owner_email() -> str:
    return (PE.get_private("ENCREAZE_OWNER_EMAIL").lower() or DEFAULT_OWNER_EMAIL)


def treasury_sol_address() -> str:
    """Owner's Solana $SOL treasury address (ENCREAZE_TREASURY_SOL_ADDRESS); "" when unset."""
    return PE.get_private("ENCREAZE_TREASURY_SOL_ADDRESS")


def treasury_usdc_address() -> str:
    """Owner's Solana $USDC treasury address (ENCREAZE_TREASURY_USDC_ADDRESS); "" when unset."""
    return PE.get_private("ENCREAZE_TREASURY_USDC_ADDRESS")


def treasury_btc_address() -> str:
    """Owner's $BTC treasury address (ENCREAZE_TREASURY_BTC_ADDRESS); "" when unset."""
    return PE.get_private("ENCREAZE_TREASURY_BTC_ADDRESS")


def __getattr__(name: str):
    # PEP 562: C.OWNER_EMAIL is resolved from the environment on every access.
    if name == "OWNER_EMAIL":
        return owner_email()
    if name == "RECEIVE_ADDRESS":
        return treasury_sol_address()
    if name == "DESK_USDC_ADDRESS":
        return treasury_usdc_address()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
MODE = "PAPER"
BIND_HOST = "127.0.0.1"
DEFAULT_PORT = 8795

HOLDER = "christian"                     # the single local dashboard user (paper holder id inside the site's own ledgers)
PARTNER = {"id": "encreaze", "name": "ENCREAZE dashboard (the site's own local paper partner)", "scopes": list(AC.SCOPES), "reserve_assist_cap_usd": "0"}

# t265u: RECEIVE_ADDRESS (owner's Solana address) and DESK_USDC_ADDRESS (trading desk USDC address, allocations only) are resolved at runtime
# from ENCREAZE_TREASURY_SOL_ADDRESS / ENCREAZE_TREASURY_USDC_ADDRESS (see __getattr__ above); "" when unset.

PBOT = "pBOT"
STOCKS = "TOKENIZED-STOCKS"            # a category the owner named (t198u), not one ticker
# Supported assets (t198u): the owner's 42, in his order, then the existing ecosystem assets kept after them (USDY / USYC / OUSG principal protection
# backings and the token's swap targets mSOL, JitoSOL, BONK, WIF). Identifiers come from live sources (see assets.py); nothing here is a price or balance.
from . import assets as A  # noqa: E402

_NAMES = {"SOL": "Solana", "USDC": "USD Coin", "USDT": "Tether USD", "JUP": "Jupiter", "MSOL": "Marinade staked SOL", "JITOSOL": "Jito staked SOL",
          "BONK": "Bonk", "WIF": "dogwifhat"}
_CG = {"SOL": "solana", "USDC": "usd-coin", "USDT": "tether", "JUP": "jupiter-exchange-solana", **A.ECO_CG}


def _existing(s: str, order: int, group: str) -> dict:
    if s in AC.BACKING_REGISTRY:
        r = AC.BACKING_REGISTRY[s]
        return {"symbol": s, "name": r["name"], "kind": "principal protection backing" + (" / pay asset" if s in TC.PAY_ASSETS else ""), "native_chain": A.SOLANA if s != "USDC" else "multi-chain",
                "mint": r["solana"], "decimals": r["solana_decimals"], "ethereum": r.get("ethereum"), "price_source_note": r["price_source"], "cg": _CG.get(s), "order": order, "group": group}
    m, d = TC.SOLANA_TOKENS[s]
    return {"symbol": s, "name": _NAMES[s], "kind": "pay asset" if s in TC.PAY_ASSETS else "swap target", "native_chain": A.SOLANA, "mint": m, "decimals": d, "cg": _CG.get(s),
            "order": order, "group": group}


SUPPORTED = []
for _i, (_s, _name, _chain, _cg, _x) in enumerate(A.OWNER_42, 1):
    if _s == PBOT:
        SUPPORTED.append({"symbol": PBOT, "name": TC.NAME, "kind": "ecosystem token (paper, not launched)", "native_chain": A.SOLANA, "mint": None, "decimals": TC.DECIMALS,
                          "order": _i, "group": "owner-42"})
        continue
    if _x is None:                                   # already in the existing registries (SOL, USDC, USDT, JUP)
        SUPPORTED.append(_existing(_s, _i, "owner-42"))
        continue
    row = {"symbol": _s, "name": _name, "native_chain": _chain, "cg": _cg, "order": _i, "group": "owner-42", "decimals": _x.get("decimals")}
    if _x.get("category"):
        row.update(kind="category (tokenized stocks)", mint=None, category=True)
    elif _x.get("sol_kind") == "native":
        row.update(kind="Solana token" + (" (also issued natively on other chains)" if _x.get("multi_native") else ""), mint=_x["sol"])
        for k in ("mint_verified", "verification"):
            if k in _x:
                row[k] = _x[k]
    else:
        row.update(kind="native to " + _chain, mint=None)
        if _x.get("sol_kind") == "wrapped":
            row["sol_wrapped"] = {"mint": _x["sol"], "name": _x["sol_name"], "decimals": _x["decimals"]}
    for k in ("sol_note", "resolution"):
        if _x.get(k):
            row[k] = _x[k]
    SUPPORTED.append(row)
for _j, _s in enumerate(A.ECOSYSTEM_AFTER, 43):
    SUPPORTED.append(_existing(_s, _j, "ecosystem"))
# t205u: the individual tokenized stocks, each its own supported asset, grouped under the "Tokenized Stocks" category row (#21). They are appended after
# the ecosystem assets so the owner's 42 keep their order and numbers; the dashboard shows them nested under #21 as 21.1, 21.2, ...
STOCK_ORDER0 = 43 + len(A.ECOSYSTEM_AFTER)
for _k, (_s, _name, _mint, _dec, _kp) in enumerate(A.TOKENIZED_STOCKS, 1):
    SUPPORTED.append({"symbol": _s, "name": _name, "kind": "tokenized stock (xStocks, Solana SPL Token-2022)", "native_chain": A.SOLANA, "mint": _mint, "decimals": _dec,
                      "order": STOCK_ORDER0 + _k - 1, "group": "tokenized-stocks", "parent": STOCKS, "sub_order": f"21.{_k}", "kraken_pair": _kp,
                      "verification": "Jupiter verified xStocks token + live Jupiter quote USDC->token + live Kraken " + _kp + " market + on-chain Token-2022 metadata "
                                      "(research/t205u/stocks-verified.json)"})
STOCK_SYMBOLS = [s for s, *_ in A.TOKENIZED_STOCKS]
# t239u: foreign currencies from Frankfurter (owner: "Add all the foreign currencies to the supported asset list ... the foreign currencies plus USD
# under Fiat"). Every Frankfurter v2 entry of type "currency" (161, incl. USD) becomes its own supported asset, appended after the tokenized stocks so
# every existing asset keeps its order and number. Fiat has no chain, mint or contract: nothing is invented. Rates are live (prices.py / fiat.py).
from . import fiat as FIAT  # noqa: E402

FIAT_ORDER0 = STOCK_ORDER0 + len(A.TOKENIZED_STOCKS)
for _n, _c in enumerate(FIAT.fiat_list()):
    SUPPORTED.append({"symbol": _c["iso_code"], "name": _c["name"], "kind": "fiat currency (Frankfurter)" + (" - base" if _c["iso_code"] == FIAT.BASE else ""),
                      "native_chain": None, "mint": None, "decimals": None, "order": FIAT_ORDER0 + _n, "group": "fiat", "fiat": True,
                      "iso_numeric": _c.get("iso_numeric"), "currency_sign": _c.get("symbol"),
                      "verification": "listed by Frankfurter v2 /v2/currencies as type 'currency' (research/t239u/frankfurter-v2-currencies.json)"})
FIAT_SYMBOLS = [a["symbol"] for a in SUPPORTED if a.get("group") == "fiat"]

# t240u: additional principal-protection backing assets ($SUSD, $SUDS, $yUSDC) appended after Fiat so existing asset order stays intact.
# $USDY, $USYC, $OUSG are already present in ECOSYSTEM_AFTER above (never duplicated).
# Real live sources: yUSDC -> DefiLlama ethereum:0xd6aD7a6750A7593E092a9B218d66C0A814a3436e; SUSD -> Synthetix sUSD (cg: nusd / Ethereum contract);
# SUDS -> no verified live backing/oracle feed (reported unavailable, never invented).
EXTRA_BACKING_ASSETS = [
    {"symbol": "SUSD", "name": "Synthetix sUSD", "kind": "principal protection backing", "native_chain": A.ETHEREUM, "mint": None, "decimals": 18,
     "ethereum": "0x57Ab1ec28D129707052df4dF418D58a2D46d5f51", "cg": "nusd", "group": "backing-extra",
     "price_source_note": "DefiLlama / CoinGecko (nusd); reported unavailable if upstream feed returns no price"},
    {"symbol": "SUDS", "name": "SUDS (backing asset)", "kind": "principal protection backing", "native_chain": None, "mint": None, "decimals": None,
     "ethereum": None, "cg": None, "group": "backing-extra",
     "price_source_note": "no verified live oracle or market feed; reported unavailable (never fabricated)"},
    {"symbol": "yUSDC", "name": "Yearn USDC (yUSDC)", "kind": "principal protection backing", "native_chain": A.ETHEREUM, "mint": None, "decimals": 6,
     "ethereum": "0xd6aD7a6750A7593E092a9B218d66C0A814a3436e", "cg": None, "llama_key": "ethereum:0xd6aD7a6750A7593E092a9B218d66C0A814a3436e",
     "group": "backing-extra", "price_source_note": "DefiLlama coins API (ethereum:0xd6aD7a6750A7593E092a9B218d66C0A814a3436e)"},
]
BACKING_ORDER0 = FIAT_ORDER0 + len(FIAT_SYMBOLS)
for _m, _eb in enumerate(EXTRA_BACKING_ASSETS):
    SUPPORTED.append({**_eb, "order": BACKING_ORDER0 + _m})
EXTRA_BACKING_SYMBOLS = [a["symbol"] for a in EXTRA_BACKING_ASSETS]

BACKING_ASSETS = ("USYC", "USDY", "OUSG", "SUSD", "SUDS", "yUSDC")
BACKING_ASSETS_UPPER = {s.upper() for s in BACKING_ASSETS}


def is_self_backing(asset: str | None, backing: str | None) -> bool:
    """t240u: a backing asset in [$USYC, $USDY, $OUSG, $SUSD, $SUDS, $yUSDC] cannot back itself."""
    if not asset or not backing:
        return False
    a = str(asset).strip().lstrip("$").upper()
    b = str(backing).strip().lstrip("$").upper()
    return a in BACKING_ASSETS_UPPER and a == b


def choose_non_self_backing(asset: str | None, preferred: str | None = None) -> str:
    """Return a valid backing asset that is guaranteed not to be the asset itself."""
    a = str(asset or "").strip().lstrip("$").upper()
    if preferred:
        p = str(preferred).strip().lstrip("$").upper()
        if p and not is_self_backing(a, p):
            return p
    for cand in ("USYC", "USDY", "OUSG", "SUSD", "yUSDC"):
        if cand.upper() != a:
            return cand
    return "USDY"
# t239u: [Categories] on the supported assets: Cryptocurrencies, Stocks, Fiat.
CATEGORIES = ("Cryptocurrencies", "Stocks", "Fiat")


def category_of(a: dict) -> str:
    if a.get("group") == "fiat":
        return "Fiat"
    if a.get("group") == "tokenized-stocks" or a["symbol"] == STOCKS:
        return "Stocks"
    return "Cryptocurrencies"


for _a in SUPPORTED:
    _a["asset_category"] = category_of(_a)
BY_SYMBOL = {a["symbol"]: a for a in SUPPORTED}
BY_KEY = {a["symbol"].upper(): a["symbol"] for a in SUPPORTED}
WALLET_ASSETS = [a["symbol"] for a in SUPPORTED if a["symbol"] not in (PBOT, STOCKS) and a.get("group") not in ("fiat", "backing-extra")]   # t239u: fiat is listed, priced and protection-quotable, but is not a wallet / swap asset   # pBOT exists only as paper lots; Tokenized Stocks is a category

EXISTING_LEDGERS = [   # read-only display of the existing projects' paper ledgers
    ("pbot-api (Prediction Market Optimizer API)", API_DIR / "ledger" / "api-paper.jsonl", "pbot"),
    ("pbot-token ($pBOT paper token)", TOKEN_DIR / "ledger" / "pbot-token-paper.jsonl", "pbot"),
    ("optimizer: Kalshi", OPTIMIZER_DIR / "ledger" / "paper-ledger.jsonl", "pbot"),
    ("optimizer: DeFi venue (farm / stake)", OPTIMIZER_DIR / "ledger" / "defi-paper.jsonl", "pbot"),
    ("optimizer: sportsbook", OPTIMIZER_DIR / "ledger" / "sportsbook-paper.jsonl", "pbot"),
    ("optimizer: pump.fun", OPTIMIZER_DIR / "ledger" / "pumpfun-paper.jsonl", "pbot"),
    ("optimizer: Polymarket (research only)", OPTIMIZER_DIR / "ledger" / "polymarket-paper.jsonl", "pbot"),
    ("PD-VADSM asset storage", STORAGE_DIR / "var" / "ledger.jsonl", "storage"),
]
