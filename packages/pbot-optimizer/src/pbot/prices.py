"""Public SOL / mSOL USD prices for DISPLAY ONLY. Fails loudly: never returns a made-up price."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import httpx

SOL_MINT = "So11111111111111111111111111111111111111112"
MSOL_MINT = "mSoLzYCxHdYgdzU16g5QSh3i5K3z3KZK7ytfqcJm7So"


class PriceUnavailable(RuntimeError):
    pass


def fetch_prices(client: httpx.Client | None = None) -> dict:
    """Primary: Jupiter Price API v3 (public). Fallback: CoinGecko simple/price. Returns Decimals + source + timestamp."""
    c = client or httpx.Client(timeout=20)
    errors = []
    try:
        r = c.get("https://api.jup.ag/price/v3", params={"ids": f"{SOL_MINT},{MSOL_MINT}"})
        r.raise_for_status()
        d = r.json()
        return {"sol_usd": Decimal(str(d[SOL_MINT]["usdPrice"])), "msol_usd": Decimal(str(d[MSOL_MINT]["usdPrice"])),
                "source": "Jupiter Price API v3 (api.jup.ag/price/v3)", "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    except Exception as e:  # noqa: BLE001
        errors.append(f"jupiter: {e!r}")
    try:
        r = c.get("https://api.coingecko.com/api/v3/simple/price", params={"ids": "solana,marinade-staked-sol", "vs_currencies": "usd"})
        r.raise_for_status()
        d = r.json()
        return {"sol_usd": Decimal(str(d["solana"]["usd"])), "msol_usd": Decimal(str(d["marinade-staked-sol"]["usd"])),
                "source": "CoinGecko simple/price", "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    except Exception as e:  # noqa: BLE001
        errors.append(f"coingecko: {e!r}")
    raise PriceUnavailable("; ".join(errors))


def usd_to_msol(usd: Decimal, msol_usd: Decimal) -> Decimal:
    return Decimal(usd) / Decimal(msol_usd)


def pbot_market_cap(cfg, pbot_price_usd: Decimal | None, msol_usd: Decimal | None) -> dict:
    """pBOT does not exist yet: returns n/a until a supply AND a price are supplied."""
    if cfg.pbot_total_supply is None or pbot_price_usd is None:
        return {"status": "n/a: pBOT not launched (no supply/price)"}
    usd = cfg.pbot_total_supply * pbot_price_usd
    return {"status": "ok", "usd": usd, "msol": (usd / msol_usd) if msol_usd else None}
