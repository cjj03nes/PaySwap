"""t229u: simple launch UI. The main screens show real-time data only (live status, live prices, balances); explanatory clutter and non-live
panels were removed; secondary tools sit in one collapsed "More tools" section. Static checks of the shipped files (no network)."""
import re

from encreaze_app import config as C
from encreaze_app import zeropoint as Z

DASH = (C.WEB / "dashboard.html").read_text()
JS = (C.WEB / "static" / "dashboard.js").read_text()


def main_screen():
    return DASH[:DASH.index('<details class="more" id="more-tools">')]


def visible_text(h):
    h = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", h, flags=re.S)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", h)).strip()


def test_main_screen_order_is_live_data_first():
    m = main_screen()
    order = [m.index('id="' + i + '"') for i in ("live-status", "balance-card", "actions-card", "prices-card", "personal-wallet")]
    assert order == sorted(order)
    for gone in ("eco-token", "eco-protection", "eco-optimizer", "eco-reserves", "eco-ledgers", "zpl-card", "io-chains", "io-integrations", "io-what", 'id="interop"'):
        assert gone not in DASH, gone


def test_secondary_tools_are_collapsed_not_removed():
    more = DASH[DASH.index('<details class="more" id="more-tools">'):]
    for keep in ("ghostsign-card", "contracts-card", "wallets", "io-agg", "io-route", "io-prot", "activity", "account-card"):
        assert 'id="' + keep + '"' in more, keep
    assert "<details class=\"more\" id=\"more-tools\" open" not in DASH                       # closed by default


def test_main_screen_has_little_explanatory_text():
    m = main_screen()
    words = len(visible_text(m).split())
    assert words < 260, words
    paras = re.findall(r'<p class="small muted">', m)                                        # id-less explanatory paragraphs
    assert len(paras) <= 1, len(paras)
    assert "Prices are live: marketPrice" not in JS and "Existing ecosystem assets kept" not in JS and "This account only. A new account starts" not in JS


def test_live_status_strip_is_driven_by_real_prices_and_says_unavailable():
    assert 'id="live-status"' in DASH and "LIVE TRADING OFF" in DASH and "PAPER" in DASH
    fn = JS[JS.index("function renderStatus"):JS.index("async function liveTick")]
    assert '"Live data unavailable"' in fn and 'x === "ok"' in fn and "unavailable" in fn
    assert "setInterval(liveTick, 60000)" in JS                                               # 60 s refresh (well inside the account live-price limit)
    tick = JS[JS.index("async function liveTick"):JS.index("setInterval(liveTick")]
    assert "renderForms" not in tick and "renderStatus(e)" in tick                            # never resets forms; a failed feed shows unavailable
    assert "Math.random" not in JS                                                            # nothing is simulated


def test_price_cell_never_fills_a_failed_price():
    pc = JS[JS.index("function priceCell"):JS.index("function renderAssets")]
    assert 'p.status === "ok"' in pc and "unavailable" in pc


def test_landing_and_sign_in_pages_are_minimal():
    idx = (C.WEB / "index.html").read_text()
    assert C.HEADLINE in idx and C.LLC in idx and 'id="api-button"' in idx and 'class="pillars"' not in idx
    assert len(visible_text(idx).split()) < 40
    for n in ("login.html", "signup.html"):
        assert len(visible_text((C.WEB / n).read_text()).split()) < 80, n


def test_zeropoint_components_match_the_simple_dashboard():
    ids = {c[0] for c in Z.COMPONENTS}
    assert {"live-status", "prices-card"} <= ids and "zpl-card" not in ids and not any(i.startswith("explore") for i in ids)
    for cid, page, *_ in Z.COMPONENTS:
        assert 'id="' + cid + '"' in (C.WEB / page).read_text(), cid
