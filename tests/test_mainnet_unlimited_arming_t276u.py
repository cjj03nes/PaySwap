"""t276u: Tests for explicit UNLIMITED live caps (no maximums, no minimums) and 3-chain mainnet arming."""
from __future__ import annotations

import os
import pytest

from encreaze_app import live_trading as LT
from encreaze_app import mainnet as MN
from encreaze_app import private_env as PE

_CLEAR_VARS = (
    "ENCREAZE_MODE",
    "ENCREAZE_MAINNET_ARMED",
    "ENCREAZE_SOLANA_MAINNET_ARMED",
    "ENCREAZE_ETH_MAINNET_ARMED",
    "STELLAR_MAINNET_ARMED",
    "ENCREAZE_LIVE_CAPS_MODE",
    "ENCREAZE_LIVE_MAX_TX_USD",
    "ENCREAZE_LIVE_MAX_DAILY_USD",
    "ENCREAZE_LIVE_MAX_SLIPPAGE_BPS",
    "ENCREAZE_PRIVATE_ENV_ENC",
    "ENCREAZE_ENV_MASTER_KEY",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in _CLEAR_VARS:
        monkeypatch.delenv(k, raising=False)


def _arm_all_three_unlimited(monkeypatch):
    monkeypatch.setenv("ENCREAZE_MODE", "LIVE")
    monkeypatch.setenv("ENCREAZE_MAINNET_ARMED", "1")
    monkeypatch.setenv("ENCREAZE_SOLANA_MAINNET_ARMED", "1")
    monkeypatch.setenv("STELLAR_MAINNET_ARMED", "1")
    monkeypatch.setenv("ENCREAZE_ETH_MAINNET_ARMED", "1")
    monkeypatch.setenv("ENCREAZE_LIVE_CAPS_MODE", "UNLIMITED")


def test_default_unset_caps_still_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("ENCREAZE_MODE", "LIVE")
    monkeypatch.setenv("ENCREAZE_MAINNET_ARMED", "1")
    monkeypatch.setenv("ENCREAZE_SOLANA_MAINNET_ARMED", "1")
    monkeypatch.setenv("STELLAR_MAINNET_ARMED", "1")
    monkeypatch.setenv("ENCREAZE_ETH_MAINNET_ARMED", "1")

    st = MN.mainnet_arm_status(data_dir=tmp_path)
    assert st["armed"] is False
    assert st["caps_configured"] is False
    assert st["caps_mode"] == "UNSET"
    assert st["no_maximums"] is False
    assert st["no_minimums"] is False

    with pytest.raises(MN.MainnetError) as exc_mn:
        MN.require_mainnet_armed("solana", data_dir=tmp_path)
    assert exc_mn.value.status == 403
    assert exc_mn.value.code == "MAINNET_BLOCKED"

    with pytest.raises(LT.LiveTradingError) as exc_lt:
        LT.evaluate_live_order(
            {"chain": "solana", "asset": "SOL", "backing_asset": "USDC", "notional_usd": 10.0, "simulated": True},
            data_dir=tmp_path,
        )
    assert exc_lt.value.status == 403
    assert exc_lt.value.code == "LIVE_TRADING_DISARMED"


def test_unlimited_mode_arms_all_three_chains_cleanly(tmp_path, monkeypatch):
    _arm_all_three_unlimited(monkeypatch)
    st = MN.mainnet_arm_status(data_dir=tmp_path)
    assert st["armed"] is True
    assert st["mainnet_writes_blocked"] is False
    assert st["caps_configured"] is True
    assert st["caps_mode"] == "UNLIMITED"
    assert st["no_maximums"] is True
    assert st["no_minimums"] is True
    assert st["max_tx_usd"] is None
    assert st["max_daily_usd"] is None
    assert st["min_tx_usd"] is None
    for ch in ("solana", "stellar", "ethereum"):
        assert st["chains"][ch]["armed"] is True
        info = MN.require_mainnet_armed(ch, data_dir=tmp_path)
        assert info["armed"] is True
        assert info["caps_mode"] == "UNLIMITED"

    lt_st = LT.live_trading_status(data_dir=tmp_path)
    assert lt_st["armed"] is True
    assert lt_st["caps_mode"] == "UNLIMITED"
    assert lt_st["no_maximums"] is True
    assert lt_st["no_minimums"] is True


def test_unlimited_via_both_cap_vars_also_arms(tmp_path, monkeypatch):
    monkeypatch.setenv("ENCREAZE_MODE", "LIVE")
    monkeypatch.setenv("ENCREAZE_MAINNET_ARMED", "1")
    monkeypatch.setenv("ENCREAZE_SOLANA_MAINNET_ARMED", "1")
    monkeypatch.setenv("ENCREAZE_LIVE_MAX_TX_USD", "UNLIMITED")
    monkeypatch.setenv("ENCREAZE_LIVE_MAX_DAILY_USD", "UNLIMITED")

    st = MN.mainnet_arm_status(data_dir=tmp_path)
    assert st["armed"] is True
    assert st["caps_mode"] == "UNLIMITED"
    assert st["chains"]["solana"]["armed"] is True
    assert st["chains"]["stellar"]["armed"] is False


def test_micro_and_large_notionals_pass_in_unlimited_mode(tmp_path, monkeypatch):
    _arm_all_three_unlimited(monkeypatch)

    micro = LT.evaluate_live_order(
        {
            "chain": "solana",
            "asset": "SOL",
            "backing_asset": "USDC",
            "notional_usd": 0.0001,
            "slippage_bps": 10,
            "simulated": True,
            "principal_protected": True,
        },
        data_dir=tmp_path,
    )
    assert micro["allowed"] is True
    assert micro["broadcast"] is False
    assert micro["notional_usd"] == 0.0001
    assert micro["caps_mode"] == "UNLIMITED"
    assert micro["no_maximums"] is True
    assert micro["no_minimums"] is True
    assert micro["max_tx_usd"] is None
    assert micro["max_daily_usd"] is None

    large = LT.evaluate_live_order(
        {
            "chain": "ethereum",
            "asset": "ETH",
            "backing_asset": "USDC",
            "notional_usd": 5_000_000.0,
            "slippage_bps": 25,
            "simulated": True,
            "principal_protected": True,
        },
        data_dir=tmp_path,
    )
    assert large["allowed"] is True
    assert large["broadcast"] is False
    assert large["notional_usd"] == 5_000_000.0
    assert large["caps_mode"] == "UNLIMITED"

    stellar_ok = LT.evaluate_live_order(
        {
            "chain": "stellar",
            "asset": "XLM",
            "backing_asset": "USDC",
            "notional_usd": 250_000.0,
            "slippage_bps": 15,
            "simulated": True,
            "principal_protected": True,
        },
        data_dir=tmp_path,
    )
    assert stellar_ok["allowed"] is True
    assert stellar_ok["broadcast"] is False
    assert len(LT.audit_entries(limit=10, data_dir=tmp_path)) == 3


def test_zeropoint_shield_and_simulation_still_enforce_in_unlimited_mode(tmp_path, monkeypatch):
    _arm_all_three_unlimited(monkeypatch)

    with pytest.raises(LT.LiveTradingError) as exc_sb:
        LT.evaluate_live_order(
            {"chain": "solana", "asset": "SOL", "backing_asset": "SOL", "notional_usd": 100.0, "simulated": True},
            data_dir=tmp_path,
        )
    assert exc_sb.value.status == 422
    assert exc_sb.value.code == "SELF_BACKING_FORBIDDEN"

    with pytest.raises(LT.LiveTradingError) as exc_pp:
        LT.evaluate_live_order(
            {"chain": "solana", "asset": "SOL", "backing_asset": "USDC", "notional_usd": 100.0, "simulated": True, "principal_protected": False},
            data_dir=tmp_path,
        )
    assert exc_pp.value.status == 422
    assert exc_pp.value.code == "PRINCIPAL_PROTECTION_REQUIRED"

    with pytest.raises(LT.LiveTradingError) as exc_sim:
        LT.evaluate_live_order(
            {"chain": "solana", "asset": "SOL", "backing_asset": "USDC", "notional_usd": 100.0, "simulated": False},
            data_dir=tmp_path,
        )
    assert exc_sim.value.status == 422
    assert exc_sim.value.code == "SIMULATION_REQUIRED"


def test_kill_switch_still_blocks_in_unlimited_live_mode(tmp_path, monkeypatch):
    _arm_all_three_unlimited(monkeypatch)
    LT.engage_kill_switch("emergency test halt", actor="owner", data_dir=tmp_path)

    st = MN.mainnet_arm_status(data_dir=tmp_path)
    assert st["armed"] is False
    assert st["kill_switch_active"] is True

    with pytest.raises(LT.LiveTradingError) as exc_ks:
        LT.evaluate_live_order(
            {"chain": "solana", "asset": "SOL", "backing_asset": "USDC", "notional_usd": 50.0, "simulated": True},
            data_dir=tmp_path,
        )
    assert exc_ks.value.status == 403
    assert exc_ks.value.code == "KILL_SWITCH_ACTIVE"


def test_private_env_cannot_set_unlimited_caps_mode(tmp_path, monkeypatch):
    assert "ENCREAZE_LIVE_CAPS_MODE" not in PE.ALLOWED_NAMES
    assert "ENCREAZE_MAINNET_ARMED" not in PE.ALLOWED_NAMES
    key = os.urandom(32)
    with pytest.raises(PE.PrivateEnvError):
        PE.encrypt_private_env({"ENCREAZE_LIVE_CAPS_MODE": "UNLIMITED"}, key)
    # Even with a valid private_env bundle present, unset os.environ caps remain UNSET
    tok = PE.encrypt_private_env({"ENCREAZE_OWNER_EMAIL": "owner@encreaze.example"}, key)
    monkeypatch.setenv("ENCREAZE_ENV_MASTER_KEY", key.hex())
    monkeypatch.setenv("ENCREAZE_PRIVATE_ENV_ENC", tok)
    assert MN.mainnet_arm_status(data_dir=tmp_path)["caps_mode"] == "UNSET"
