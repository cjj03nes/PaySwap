"""t239u: foreign currencies (Fiat category) from Frankfurter (https://frankfurter.dev, public, no key).

Currency list: the Frankfurter v2 currency list (/v2/currencies), recorded live on 2026-12-15 (research/t239u/frankfurter-v2-currencies.json).
Only entries Frankfurter marks type "currency" are fiat; its "crypto" and "metal" entries are not added here. USD is the base.
Rates: GET https://api.frankfurter.dev/v2/rates?base=USD returns [{"date", "base": "USD", "quote": <code>, "rate": <units of quote per 1 USD>}].
Base rate (owner: "USDDenomination / USD") = the USD value of ONE unit of the currency = 1 / rate. Checked live against Frankfurter's own
/v2/rate/<code>/USD (e.g. EUR: 1 / 0.92991 = 1.07537 vs Frankfurter EUR->USD 1.0754). Nothing is invented: if Frankfurter fails or has no
rate for a currency, that currency's price is 'unavailable'."""
from __future__ import annotations

import json
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path

FRANKFURTER_CURRENCIES = "https://api.frankfurter.dev/v2/currencies"
FRANKFURTER_RATES_USD = "https://api.frankfurter.dev/v2/rates?base=USD"
LIST_FILE = Path(__file__).resolve().parents[1] / "research" / "t239u" / "frankfurter-v2-currencies.json"
BASE = "USD"
BASE_RATE_RULE = "base_rate = USDDenomination / USD = USD value of 1 unit of the currency = 1 / Frankfurter rate (units of the currency per 1 USD, /v2/rates?base=USD)"


def fiat_list() -> list[dict]:
    """Frankfurter's fiat currencies (type 'currency'), in Frankfurter's order: USD first among them only if Frankfurter lists it there."""
    rows = json.loads(LIST_FILE.read_text())
    return [r for r in rows if r.get("type") == "currency"]


def base_rate(rate) -> Decimal:
    """USD value of one unit of a currency from Frankfurter's 'units of currency per 1 USD'."""
    r = Decimal(str(rate))
    if not r.is_finite() or r <= 0:
        raise ValueError("Frankfurter rate is not a positive number")
    with localcontext() as ctx:
        ctx.prec = 28
        v = Decimal(1) / r
        return v.quantize(Decimal(1).scaleb(v.adjusted() - 11)).normalize()


def parse_rates(data) -> dict:
    """Frankfurter /v2/rates?base=USD response -> {code: {rate, date}}. Raises ValueError if the shape is not the real API's."""
    if not isinstance(data, list):
        raise ValueError("Frankfurter rates: expected a list of {date, base, quote, rate}")
    out = {}
    for row in data:
        if not isinstance(row, dict) or row.get("base") != BASE or "quote" not in row or "rate" not in row:
            raise ValueError("Frankfurter rates: unexpected row (base must be USD)")
        out[str(row["quote"]).upper()] = {"rate": row["rate"], "date": row.get("date")}
    return out


# t239u (completion): history for the asset graph. GET /v2/rates?base=USD&quotes=<code>&from=<YYYY-MM-DD> returns the daily rows for that currency.
FRANKFURTER_HISTORY = "https://api.frankfurter.dev/v2/rates?base=USD&quotes={code}&from={start}"
MAX_RATE_AGE_DAYS = 7      # reference rates are published per business day; a currency whose newest rate is older than this is 'unavailable' (stale)


def rate_is_stale(date_str, today) -> bool:
    """True when Frankfurter's rate date is more than MAX_RATE_AGE_DAYS before today (or unreadable)."""
    from datetime import date
    try:
        d = date.fromisoformat(str(date_str))
    except (TypeError, ValueError):
        return True
    return (today - d).days > MAX_RATE_AGE_DAYS


def parse_history(data, code: str) -> list:
    """Frankfurter history rows -> sorted [[iso date, base rate as str]] for one currency (base rate = 1 / rate)."""
    if not isinstance(data, list):
        raise ValueError("Frankfurter history: expected a list")
    pts = {}
    for row in data:
        if not isinstance(row, dict) or row.get("base") != BASE or str(row.get("quote", "")).upper() != code.upper() or "rate" not in row:
            continue
        pts[str(row["date"])] = format(base_rate(row["rate"]), "f")
    return [[d, pts[d]] for d in sorted(pts)]
