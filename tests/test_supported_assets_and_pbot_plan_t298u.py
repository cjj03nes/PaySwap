"""t298u tests: ENCREAZE supported assets (Solana + Ethereum) buy/sell/swap/transfer and unsigned $pBOT deploy planner."""
from __future__ import annotations

import base64
import pytest

from encreaze_app import evm_executor as EVM
from encreaze_app import mainnet_executors as MEX
from encreaze_app import solana_executor as SOL


def test_solana_supported_assets_token2022_and_ecosystem():
    for sym in ("ALLHAIL", "PE", "TEEF", "mg", "GBZS"):
        r = SOL.resolve_solana_asset(sym)
        assert r["program"] == "token2022"
        assert r["decimals"] == 6

    for sym in ("JUP", "MSOL", "JITOSOL", "BONK", "WIF", "USDY"):
        r = SOL.resolve_solana_asset(sym)
        assert r["program"] == "spl"
        assert len(r["mint"]) >= 32

    for sym in ("GUAPI", "byWHO"):
        with pytest.raises(SOL.SolanaExecutorError) as exc:
            SOL.resolve_solana_asset(sym)
        assert exc.value.code == "UNVERIFIED_ONCHAIN_MINT"

    with pytest.raises(SOL.SolanaExecutorError) as exc_p:
        SOL.resolve_solana_asset("pBOT")
    assert exc_p.value.code == "PBOT_NOT_DEPLOYED_YET"


def test_ethereum_supported_assets_verified():
    expected = {
        "LINK": 18, "ONDO": 18, "UNI": 18, "PEPE": 18, "AAVE": 18,
        "EURC": 6, "PYUSD": 6, "XAUt": 6, "PAXG": 18, "TUSD": 18,
        "SHIB": 18, "USDY": 18, "USYC": 6,
    }
    for sym, dec in expected.items():
        r = EVM.resolve_eth_asset(sym)
        assert r["decimals"] == dec
        assert r["address"].startswith("0x") and len(r["address"]) == 42


def test_pbot_unsigned_deploy_plan_u64_guard_and_structure(monkeypatch):
    monkeypatch.setattr(
        SOL,
        "solana_rpc",
        lambda m, p=None, rpc_url=None, timeout=20: (
            ({"result": 540750 if p == [82] else 754475}, 1.0)
            if m == "getMinimumBalanceForRentExemption"
            else ({"result": {"value": {"blockhash": "11111111111111111111111111111111", "lastValidBlockHeight": 100}}}, 1.0)
        ),
    )
    monkeypatch.setattr(SOL, "get_sol_balance_lamports", lambda pk, rpc_url=None: 0)

    plan = MEX.plan_mainnet_mint(
        {"chain": "solana", "symbol": "pBOT", "max_supply": 100_000_000, "decimals": 18, "starting_price_usd": 5.0},
        account_addresses={"chains": {"solana": "AvUq8NEZxjcALJcXre5faQTyukDNA9CReN7noZEqsqgR"}},
    )
    assert plan["signed"] is False
    assert plan["broadcast"] is False
    assert plan["dry_run"] is True
    assert plan["non_pumpfun_custom_mint"] is True
    assert plan["token"]["u64_overflow_at_requested_decimals"] is True
    assert plan["token"]["max_decimals_for_supply_u64"] == 11
    assert plan["token"]["effective_decimals_in_tx"] == 9
    assert plan["fees_and_rent_live"]["total_min_lamports"] == 540750 + 754475 + 10000
    assert plan["fees_and_rent_live"]["payer_funded_enough"] is False
    raw = base64.b64decode(plan["unsigned_tx_b64"])
    assert len(raw) == plan["unsigned_tx_bytes"] and len(raw) > 200

    # Explicit 18-decimal override must be rejected due to u64 overflow
    with pytest.raises(MEX.MainnetExecutorError) as exc:
        MEX.plan_mainnet_mint(
            {"chain": "solana", "symbol": "pBOT", "max_supply": 100_000_000, "decimals": 18, "decimals_override": 18},
            account_addresses={"chains": {"solana": "AvUq8NEZxjcALJcXre5faQTyukDNA9CReN7noZEqsqgR"}},
        )
    assert exc.value.code == "U64_SUPPLY_OVERFLOW"
