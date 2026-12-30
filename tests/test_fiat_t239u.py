"""t239u: foreign currencies (Fiat) from Frankfurter on the supported asset list, base rate = USDDenomination / USD, and the [Categories] list.
Offline: the Frankfurter responses used here are REAL responses recorded on 2026-12-20 (tests/recorded/*t239u.json), test fixtures only, never served."""
import json
import urllib.error
import urllib.request
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from encreaze_app import config as C
from encreaze_app import fiat as FIAT
from encreaze_app.core import SiteError
from encreaze_app.prices import PriceBook

REC = Path(__file__).parent / "recorded"
RATES = json.loads((REC / "frankfurter-v2-rates-usd-t239u.json").read_text())
HIST = json.loads((REC / "frankfurter-v2-history-t239u.json").read_text())
LIST = json.loads(FIAT.LIST_FILE.read_text())


class FrankfurterFetch:
    def __init__(self, fail=False):
        self.fail, self.calls = fail, []

    def __call__(self, url, timeout=20):
        self.calls.append(url)
        if self.fail:
            raise OSError("fixture: Frankfurter down")
        if url == FIAT.FRANKFURTER_RATES_USD:
            return RATES
        if "from=" in url and "quotes=" in url:
            code = url.split("quotes=")[1].split("&")[0]
            return [r for r in HIST if r["quote"] == code]
        raise OSError("not recorded: " + url)


def pb(mk, fetch):
    return PriceBook(mk, fetch=fetch, ttl=0, hist_ttl=0, fail_ttl=0, extra_sources=False)


def test_every_frankfurter_fiat_currency_is_supported_and_usd_is_the_base():
    fiat = [r["iso_code"] for r in LIST if r["type"] == "currency"]
    assert C.FIAT_SYMBOLS == fiat and "USD" in fiat
    assert len(fiat) == 161 and len(fiat) - 1 == 160                      # 160 foreign currencies + USD
    others = {r["iso_code"] for r in LIST if r["type"] != "currency"}
    assert not (others & set(C.FIAT_SYMBOLS))                              # Frankfurter's crypto / metal entries are not added as fiat
    syms = [a["symbol"].upper() for a in C.SUPPORTED]
    assert len(syms) == len(set(syms))


def test_categories_cover_every_supported_asset():
    assert C.CATEGORIES == ("Cryptocurrencies", "Stocks", "Fiat")
    by = {c: [a["symbol"] for a in C.SUPPORTED if a["asset_category"] == c] for c in C.CATEGORIES}
    assert sum(len(v) for v in by.values()) == len(C.SUPPORTED)
    assert set(by["Fiat"]) == set(C.FIAT_SYMBOLS) and "USD" in by["Fiat"]
    assert "TOKENIZED-STOCKS" in by["Stocks"] and set(C.STOCK_SYMBOLS) <= set(by["Stocks"])
    assert {"BTC", "SOL", "USDC", "pBOT", "USYC"} <= set(by["Cryptocurrencies"])
    assert not set(C.FIAT_SYMBOLS) & set(C.WALLET_ASSETS)


def test_base_rate_is_usd_denomination_over_usd(mk, monkeypatch):
    monkeypatch.setattr(FIAT, "rate_is_stale", lambda *a, **k: False)
    p = pb(mk, FrankfurterFetch())
    rates = {r["quote"]: r for r in RATES}
    for code in ("EUR", "JPY", "GBP", "IRR", "USD"):
        s = p.spot(code)
        assert s["status"] == "ok", s
        want = Decimal(1) / Decimal(str(rates[code]["rate"]))
        assert abs(Decimal(s["usd"]) - want) <= abs(want) * Decimal("1e-10")
        assert s["frankfurter_rate_per_usd"] == str(rates[code]["rate"])
    assert Decimal(p.spot("USD")["usd"]) == 1
    assert Decimal(p.spot("EUR")["usd"]) > 1 > Decimal(p.spot("JPY")["usd"])


def test_frankfurter_failure_is_unavailable_never_invented(mk):
    s = pb(mk, FrankfurterFetch(fail=True)).spot("EUR")
    assert s["status"] != "ok" and "usd" not in s and "Frankfurter" in s["reason"]
    with pytest.raises(ValueError):
        FIAT.parse_rates({"rates": {}})
    with pytest.raises(ValueError):
        FIAT.base_rate(0)


def test_stale_reference_rate_is_unavailable():
    assert not FIAT.rate_is_stale("2026-12-18", date(2026, 12, 20))
    assert FIAT.rate_is_stale("2026-12-01", date(2026, 12, 20))
    assert FIAT.rate_is_stale(None, date(2026, 12, 20))


def test_fiat_history_is_base_rate(mk):
    g = pb(mk, FrankfurterFetch()).history("EUR")
    assert g["status"] == "ok" and g["points"]
    first = next(r for r in HIST if r["quote"] == "EUR")
    assert g["points"][0][0] == first["date"]
    assert abs(Decimal(g["points"][0][1]) - Decimal(1) / Decimal(str(first["rate"]))) < Decimal("1e-9")


def test_default_principal_protection_quote_for_fiat(app, monkeypatch):
    monkeypatch.setattr(FIAT, "rate_is_stale", lambda *a, **k: False)
    app.prices = pb(app.prices.market, FrankfurterFetch())
    app.interop.prices = app.prices
    q = app.interop_protection({"asset": "EUR", "units": "100"})
    assert q["eligible"] is True and q["asset"] == "EUR"
    assert abs(Decimal(q["principal_usd"]) - 100 * Decimal(app.prices.spot("EUR")["usd"])) < Decimal("1e-6")


def test_fiat_is_not_a_wallet_swap_or_chain_asset(app):
    with pytest.raises(SiteError) as e:
        app.record_receive({"asset": "EUR", "units": "1"})
    assert e.value.code == "NOT_RECEIVABLE"
    with pytest.raises(SiteError) as e:
        app.send({"asset": "JPY", "units": "1", "to_address": "x"})
    assert e.value.code == "NOT_TRANSFERABLE"
    with pytest.raises(SiteError) as e:
        app.swap({"source": "wallet:SOL", "to": "EUR", "units": "1"})
    assert e.value.code == "NOT_SWAPPABLE"
    with pytest.raises(SiteError):
        app.farm_deposit("farm", {"asset": "EUR", "units": "1"})
    from encreaze_app import xchain as X
    assert X.resolve("EUR") is None and X.resolve("SOL") == "SOL"
    assert app.receive_info("EUR")["address"] is None
    from encreaze_app import hdwallet as H
    assert not [s for s in H.specs() if s.get("symbol") in C.FIAT_SYMBOLS]


def test_overview_and_api_show_categories(tmp_path, mk, fetch):
    from test_accounts_t205u import Client
    from test_launch_t227u import serve
    s, base, pool, auth = serve(tmp_path, mk, fetch)
    try:
        try:
            urllib.request.urlopen(base + "/api/assets", timeout=10)
            assert False, "login required"
        except urllib.error.HTTPError as e:
            assert e.code == 401
        c = Client(base).signup_login("fiat-t239u@example.com")
        st, ov = c.call("/api/overview")
        assert st == 200 and [x["category"] for x in ov["categories"]] == list(C.CATEGORIES)
        assert all(a.get("asset_category") in C.CATEGORIES for a in ov["assets"])
        st, d = c.call("/api/assets?category=fiat")
        assert st == 200 and d["count"] == len(C.FIAT_SYMBOLS) and all(a["asset_category"] == "Fiat" for a in d["assets"])
        assert "USDDenomination / USD" in d["base_rate_rule"]
        assert c.call("/api/assets?category=bonds")[0] == 400
        st, a = c.call("/api/asset/EUR")
        assert st == 200 and a["stats"]["asset_category"] == "Fiat"
    finally:
        s.shutdown()


def test_dashboard_has_categories_list():
    html = (C.WEB / "dashboard.html").read_text()
    js = (C.WEB / "static" / "dashboard.js").read_text()
    assert 'id="asset-categories"' in html
    assert "[Categories]" in js and "OV.categories" in js and "asset_category === ASSET_CAT" in js
