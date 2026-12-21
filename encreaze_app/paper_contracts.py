"""t222u / t223u / t240u: PAPER contract models named by the owner (cheesepizzacheesecake, ethereumLoss, encreazeReserves).
Source / paper only: nothing here is deployed, signed, sent or bridged, no real BTC, ETH or USDC moves, and the live desk is not changed.
zeropointLuck is imported as a SCORE ONLY (zeropoint_luck_mode = "score"): it never blocks, never changes a balance, and is never key material.

Credentials: none of the pasted founder credentials, passwords, PINs or override codes is in this file or any ENCREAZE file, test, log or report.
The model holds no username, password, PIN or override code field at all."""
from __future__ import annotations

from decimal import Decimal, localcontext, ROUND_DOWN

from . import config as C
from .math_util import fmt_wide, parse_wide, wide_context

ZEROPOINT_LUCK_MODE = "score"          # import zeropointLuck (score only)
ZEROPOINT_ENCRYPTION = "AES-256-GCM"   # zeropointEncryption at rest for local account metadata
PRINCIPAL_PROTECTION = True
MODE = "PAPER"
DESTINATION = "principal protection reserves"
SETTLE_AS = "USDC"

# t265u: treasury addresses come from ENCREAZE_TREASURY_USDC_ADDRESS / ENCREAZE_TREASURY_BTC_ADDRESS ("" when unset).
def __getattr__(name: str):
    from . import config as _C
    if name == "OWNER_USDC_ADDRESS":
        return _C.treasury_usdc_address()
    if name == "OWNER_BTC_ADDRESS":
        return _C.treasury_btc_address()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _treasury(kind: str) -> str:
    from . import config as _C
    return _C.treasury_usdc_address() if kind == "usdc" else _C.treasury_btc_address()

# t240u: encreazeReserves portfolio slots. Every slot uses a valid non-self backing asset and USDDenomination.
# Notice pr_$yUSDC uses USYC (never yUSDC) to uphold the no-self-backing invariant.
ENCREAZE_RESERVES_PORTFOLIO = [
    {"slot": "pr_$ANT", "asset": "ANT", "backing_asset": C.choose_non_self_backing("ANT", "USYC"), "denomination": "USDDenomination", "stored_as": "pr_$ANT($USYC, USDDenomination)"},
    {"slot": "pr_$NVDA", "asset": "NVDA", "backing_asset": C.choose_non_self_backing("NVDA", "USYC"), "denomination": "USDDenomination", "stored_as": "pr_$NVDA($USYC, USDDenomination)"},
    {"slot": "pr_$BBY", "asset": "BBY", "backing_asset": C.choose_non_self_backing("BBY", "USDY"), "denomination": "USDDenomination", "stored_as": "pr_$BBY($USDY, USDDenomination)"},
    {"slot": "pr_$DELL", "asset": "DELL", "backing_asset": C.choose_non_self_backing("DELL", "USDY"), "denomination": "USDDenomination", "stored_as": "pr_$DELL($USDY, USDDenomination)"},
    {"slot": "pr_$pBOT", "asset": "pBOT", "backing_asset": C.choose_non_self_backing("pBOT", "USYC"), "denomination": "USDDenomination", "stored_as": "pr_$pBOT($USYC, USDDenomination)"},
    {"slot": "pr_$USDC", "asset": "USDC", "backing_asset": C.choose_non_self_backing("USDC", "USYC"), "denomination": "USDDenomination", "stored_as": "pr_$USDC($USYC, USDDenomination)"},
    {"slot": "pr_$yBTC", "asset": "yBTC", "backing_asset": C.choose_non_self_backing("yBTC", "USDY"), "denomination": "USDDenomination", "stored_as": "pr_$yBTC($USDY, USDDenomination)"},
    {"slot": "pr_$yUSDC", "asset": "yUSDC", "backing_asset": C.choose_non_self_backing("yUSDC", "USYC"), "denomination": "USDDenomination", "stored_as": "pr_$yUSDC($USYC, USDDenomination)"},
]

CONTRACTS = {
    "cheesepizzacheesecake": {
        "name": "cheesepizzacheesecake",
        "source": "bitcoin private markets",
        "source_asset": "BTC",
        "share_pct": Decimal(25),
        "transfer_to": DESTINATION,
        "settle_as": SETTLE_AS,
        "owner_rule": "25% of bitcoin private markets transferTo principal protection reserves as $USDC (t222u; confirmed 25% in t223u)",
        "earlier_rule": "Nov 29: sell 5% of BTC private markets to the reserves on deployment and whenever reserves are below principal "
                        "(pdvadsm/private/btc_pm.py BTC_PM_SELL_PCT; unchanged, still the desk's setting)",
        "founder_control": "existing env-only override BTC_PM_OVERRIDE_CODE in pdvadsm/private/btc_pm.py (referenced by name only; no value here)",
    },
    "ethereumLoss": {
        "name": "ethereumLoss",
        "source": "ethereum private markets",
        "source_asset": "ETH",
        "share_pct": Decimal(100),
        "transfer_to": DESTINATION,
        "settle_as": SETTLE_AS,
        "owner_rule": "ethereum private markets transferTo principal protection reserves as $USDC (t222u); share 100% (t223u)",
        "earlier_rule": None,
        "founder_control": "none in this model (no credential field exists)",
    },
    "encreazeReserves": {
        "name": "encreazeReserves",
        "source": "encreazeReserves paper portfolio & yield (paper accounting only; starts at $0.00)",
        "source_asset": "USDC",
        "share_pct": Decimal(100),
        "transfer_to": DESTINATION,
        "settle_as": SETTLE_AS,
        "owner_rule": "t240u: portfolio (pr_$ANT, pr_$NVDA, pr_$BBY, pr_$DELL, pr_$pBOT, pr_$USDC, pr_$yBTC, pr_$yUSDC) with non-self backing + USDDenomination; interest & dividends split 50% principal protection reserves, 25% owner Solana $USDC address, 25% owner $BTC address",
        "earlier_rule": None,
        "founder_control": "owner-only Manage Company (/manage-company, gated to the owner account configured by ENCREAZE_OWNER_EMAIL; paper-only, starts at $0.00)",
        "portfolio": ENCREAZE_RESERVES_PORTFOLIO,
        "interest_dividend_split": {
            "principal_protection_reserves_pct": "50",
            "owner_usdc_pct": "25",
            "owner_usdc_address": _treasury("usdc"),
            "owner_btc_pct": "25",
            "owner_btc_address": _treasury("btc"),
        },
    },
}


def _q(x: Decimal, places: str = "0.000001") -> str:
    s = format(x.quantize(Decimal(places), rounding=ROUND_DOWN).normalize(), "f")
    return "0" if s in ("-0", "") else s


def describe() -> dict:
    """Public, read-only description of the paper contracts (no credentials, no balances)."""
    out = []
    for c in CONTRACTS.values():
        out.append({**{k: v for k, v in c.items() if k != "share_pct"}, "share_pct": str(c["share_pct"]),
                    "principal_protection": PRINCIPAL_PROTECTION, "zeropoint_luck_mode": ZEROPOINT_LUCK_MODE,
                    "zeropoint_encryption": ZEROPOINT_ENCRYPTION,
                    "deployed": False, "on_chain": False, "moves_real_funds": False, "credentials_in_code": False, "mode": MODE})
    return {"mode": MODE, "contracts": out,
            "principal_protection": PRINCIPAL_PROTECTION, "zeropoint_luck_mode": ZEROPOINT_LUCK_MODE,
            "zeropoint_encryption": ZEROPOINT_ENCRYPTION,
            "note": "paper models only: nothing is deployed and no real BTC, ETH or USDC moves. A preview multiplies units by the live price; if the price feed "
                    "fails the preview says unavailable and no number is filled in."}


def preview(name: str, units, price: dict) -> dict:
    """Paper preview of one transfer or encreazeReserves yield distribution. Records nothing.
    price = a PriceBook.spot() answer; when its status is not ok the USDC amount is reported unavailable (never invented)."""
    from .core import SiteError, dec
    c = CONTRACTS.get(str(name or ""))
    if c is None:
        raise SiteError(404, "UNKNOWN_CONTRACT", "contract must be cheesepizzacheesecake, ethereumLoss, or encreazeReserves")
    u = dec(units, "units")
    share = c["share_pct"] / Decimal(100)
    moved = u * share
    base = {"recorded": False, "dry_run": True, "contract": c["name"], "source": c["source"], "source_asset": c["source_asset"], "units": _q(u, "0.00000001"),
            "share_pct": str(c["share_pct"]), "units_to_reserves": _q(moved, "0.00000001"), "transfer_to": c["transfer_to"], "settle_as": c["settle_as"],
            "principal_protection": PRINCIPAL_PROTECTION, "zeropoint_luck_mode": ZEROPOINT_LUCK_MODE, "zeropoint_encryption": ZEROPOINT_ENCRYPTION,
            "sent": False, "signed": False, "mode": MODE}
    if c["name"] == "encreazeReserves":
        with localcontext(wide_context()):
            amt = parse_wide(u, "units")
            to_res = amt * Decimal("0.50")
            to_usdc = amt * Decimal("0.25")
            to_btc = amt - to_res - to_usdc
        return {
            **base,
            "usdc_to_reserves": fmt_wide(to_res, 6),
            "allocation_preview": {
                "principal_protection_reserves_usd": fmt_wide(to_res, 6),
                "owner_usdc_usd": fmt_wide(to_usdc, 6),
                "owner_usdc_address": _treasury("usdc"),
                "owner_btc_usd": fmt_wide(to_btc, 6),
                "owner_btc_address": _treasury("btc"),
            },
            "portfolio_slots": ENCREAZE_RESERVES_PORTFOLIO,
            "note": "paper preview of encreazeReserves 50/25/25 interest & dividend split; nothing recorded, nothing moved",
        }
    if not price or price.get("status") != "ok":
        return {**base, "usdc_to_reserves": None, "price": {"status": "unavailable", "reason": (price or {}).get("reason", "no price")},
                "note": "live price unavailable: the USDC amount is not shown (no number is filled in)"}
    p = Decimal(str(price["usd"]))
    return {**base, "price_usd": _q(p, "0.01"), "price_source": price.get("source"), "usdc_to_reserves": _q(moved * p, "0.01"),
            "note": "paper preview at the live price; nothing recorded, nothing moved"}
