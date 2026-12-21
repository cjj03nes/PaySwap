"""t286u: mobile asset list stays horizontal; generated receiving addresses appear in the asset list, Receive pane, and wallet."""
from pathlib import Path

from encreaze_app import config as C


def test_asset_tbody_is_not_display_block_on_mobile():
    css = (C.WEB / "static" / "style.css").read_text(encoding="utf-8")
    assert "#assets,#wl-body table" not in css
    assert "#prices-card tbody{display:table-row-group}" in css
    assert "#prices-card th, #prices-card td" in css
    assert "white-space:nowrap" in css


def test_dashboard_has_receiving_address_places_and_strict_csp():
    html = (C.WEB / "dashboard.html").read_text(encoding="utf-8")
    assert "recv-col" in html and "Receiving address" in html
    assert 'id="pw-generated-rows"' in html
    assert 'id="rc-extra"' in html
    assert " style=" not in html
    assert "<style" not in html
    js = (C.WEB / "static" / "dashboard.js").read_text(encoding="utf-8")
    assert "/api/account/addresses" in js
    assert "recvInline" in js and "recvCell" in js
    assert "USDC-SPL" in js and "USDC-Stellar" in js
    assert "Math.random" not in js


def test_mobile_asset_rows_stack_instead_of_scrolling_sideways():
    css = (C.WEB / "static" / "style.css").read_text(encoding="utf-8")
    assert "#prices-card tbody tr.asset{" in css
    assert "display:grid" in css
    assert "#prices-card tbody tr.asset>td.recv-cell{display:none}" in css
    js = (C.WEB / "static" / "dashboard.js").read_text(encoding="utf-8")
    assert "recv-line" in js
