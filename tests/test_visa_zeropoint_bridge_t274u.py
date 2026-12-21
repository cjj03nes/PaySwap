"""t274u: Verify Visa Developer mTLS bridge wired with zeropointShield, zeropointLuck, zeropointAbilities, and zeropointIntelligence."""
from __future__ import annotations

import pytest

from encreaze_app import (
    live_trading,
    visa,
    visa_adapter,
    zeropointAbilities,
    zeropointIntelligence,
    zeropointLuck,
    zeropointShield,
)


def _clear_visa_env(monkeypatch):
    for k in (
        "ENCREAZE_VISA_API_USER_ID",
        "ENCREAZE_VISA_API_PASSWORD",
        "ENCREAZE_VISA_CERT_PEM",
        "ENCREAZE_VISA_KEY_PEM",
        "ENCREAZE_VISA_CA_BUNDLE_PEM",
        "ENCREAZE_VISA_API_BASE_URL",
        "ENCREAZE_VISA_LIVE_ARMED",
        "ENCREAZE_MAINNET_ARMED",
    ):
        monkeypatch.delenv(k, raising=False)


def test_imports_and_facade_bindings():
    assert visa.zeropointShield is zeropointShield
    assert visa.zeropointLuck is zeropointLuck
    assert visa.zeropointAbilities is zeropointAbilities
    assert visa.zeropointIntelligence is zeropointIntelligence
    assert visa.status is visa_adapter.status
    assert visa.probe_helloworld is visa_adapter.probe_helloworld
    assert visa.connect_visa is visa_adapter.connect_visa
    assert visa.evaluate_visa_transfer is visa_adapter.evaluate_visa_transfer


def test_status_and_probe_honest_not_connected_with_zeropoint_stack(monkeypatch, tmp_path):
    _clear_visa_env(monkeypatch)
    st = visa.status(data_dir=tmp_path)
    assert st["status"] == "NOT_CONNECTED"
    assert st["connected"] is False
    assert st["probed"] is False
    assert len(st["missing_env_vars"]) == 4

    zp = st["zeropoint_stack"]
    assert zp["imports"] == [
        "visa",
        "zeropointShield",
        "zeropointLuck",
        "zeropointAbilities",
        "zeropointIntelligence",
    ]
    assert zp["zeropointShield"]["self_backing_forbidden"] is True
    assert zp["zeropointShield"]["principal_protection"] is True
    assert zp["zeropointLuck"]["blocks"] is False
    assert zp["zeropointLuck"]["mode"] == "score"
    assert zp["zeropointLuck"]["score_only"] is True
    assert zp["zeropointAbilities"]["capabilities"]["visa_connected"] is False
    assert zp["zeropointAbilities"]["capabilities"]["visa_rail"]["mtls_basic_auth"] is True
    assert zp["zeropointAbilities"]["capabilities"]["visa_rail"]["live_host_blocked_by_default"] is True
    assert zp["zeropointIntelligence"]["real_data_only"] is True
    assert zp["zeropointIntelligence"]["fabricated_data_allowed"] is False
    assert zp["zeropointIntelligence"]["status"] == "NOT_CONNECTED"
    assert zp["zeropointIntelligence"]["connected"] is False
    assert zp["zeropointIntelligence"]["probed"] is False

    pr = visa.connect_visa(data_dir=tmp_path)
    assert pr["status"] == "NOT_CONNECTED"
    assert pr["connected"] is False
    assert pr["probed"] is False
    assert pr["zeropoint_stack"]["zeropointLuck"]["blocks"] is False
    assert pr["zeropoint_stack"]["zeropointIntelligence"]["fabricated_data_allowed"] is False


def test_zeropoint_shield_rejects_self_backing_and_disabled_protection(monkeypatch, tmp_path):
    _clear_visa_env(monkeypatch)
    with pytest.raises(visa.VisaAdapterError) as exc_self:
        visa.evaluate_visa_transfer(
            {"asset": "USDC", "backing_asset": "USDC", "principal_protection": True},
            data_dir=tmp_path,
        )
    assert exc_self.value.status == 422
    assert exc_self.value.code == "SELF_BACKING_FORBIDDEN"

    with pytest.raises(visa.VisaAdapterError) as exc_pp:
        visa.evaluate_visa_transfer(
            {"asset": "USDC", "backing_asset": "BTC", "principal_protection": False},
            data_dir=tmp_path,
        )
    assert exc_pp.value.status == 422
    assert exc_pp.value.code == "PRINCIPAL_PROTECTION_REQUIRED"


def test_visa_live_host_blocked_by_default(monkeypatch, tmp_path):
    _clear_visa_env(monkeypatch)
    monkeypatch.setenv("ENCREAZE_VISA_API_BASE_URL", "https://api.visa.com")
    st = visa.status(data_dir=tmp_path)
    assert st["guard"] == "BLOCKED_LIVE_UNARMED"
    assert st["connected"] is False

    with pytest.raises(visa.VisaAdapterError) as exc_live:
        visa.probe_helloworld(data_dir=tmp_path)
    assert exc_live.value.status == 403
    assert exc_live.value.code == "VISA_LIVE_BLOCKED"

    with pytest.raises(visa.VisaAdapterError) as exc_tx:
        visa.evaluate_visa_transfer(
            {"asset": "USDC", "backing_asset": "BTC", "principal_protection": True, "base_url": "https://api.visa.com"},
            data_dir=tmp_path,
        )
    assert exc_tx.value.status == 403
    assert exc_tx.value.code == "VISA_LIVE_BLOCKED"


def test_visa_transfer_preflight_respects_kill_switch_and_honest_not_connected(monkeypatch, tmp_path):
    _clear_visa_env(monkeypatch)
    # Disengaged kill-switch + valid shield -> honest NOT_CONNECTED
    res = visa.evaluate_visa_transfer(
        {"asset": "USDC", "backing_asset": "BTC", "principal_protection": True},
        data_dir=tmp_path,
    )
    assert res["ok"] is False
    assert res["status"] == "NOT_CONNECTED"
    assert res["connected"] is False
    assert res["executed"] is False
    assert res["shield"]["ok"] is True
    assert res["zeropoint_stack"]["zeropointLuck"]["blocks"] is False

    # Engage kill-switch -> 403 LIVE_KILL_SWITCH_ACTIVE
    live_trading.engage_kill_switch(reason="test halt", actor="test", data_dir=tmp_path)
    with pytest.raises(visa.VisaAdapterError) as exc_ks:
        visa.evaluate_visa_transfer(
            {"asset": "USDC", "backing_asset": "BTC", "principal_protection": True},
            data_dir=tmp_path,
        )
    assert exc_ks.value.status == 403
    assert exc_ks.value.code == "LIVE_KILL_SWITCH_ACTIVE"
