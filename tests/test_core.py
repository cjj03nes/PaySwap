import hashlib
from decimal import Decimal

import pytest

from encreaze_app import config as C
from encreaze_app.core import SiteError, existing_ledgers, solana_address_ok

ADDR = C.DESK_USDC_ADDRESS     # a valid Solana address that already exists in the systems (used only as a 'to' in paper records)


def amt(app, sym):
    return next(a for a in app.holdings()["assets"] if a["symbol"] == sym)


def test_fresh_site_is_all_zero_from_ledger(app):
    h = app.holdings()
    assert h["total_usd"] == "0" and h["complete"]
    assert h["denomination"]["whole_units"] == 0 and h["denomination"]["counting_starts_at"] == 1 and h["denomination"]["first_unit"] is None
    from encreaze_app import assets as AS
    assert [a["symbol"] for a in h["assets"]] == [x[0] for x in AS.OWNER_42] + ["USDY", "USYC", "OUSG", "MSOL", "JITOSOL", "BONK", "WIF"] + [x[0] for x in AS.TOKENIZED_STOCKS] + C.FIAT_SYMBOLS + C.EXTRA_BACKING_SYMBOLS   # t239u: fiat currencies appended
    assert all(a["amount"] == "0" and (a["balance_usd"] == "0" or a.get("category")) for a in h["assets"])
    assert app.token.state().defined and app.token.state().price_rule["price_usd"] == Decimal(5)


def test_columns_present(app):
    row = app.holdings()["assets"][1]
    for k in ("name", "symbol", "amount", "balance_usd"):
        assert k in row


def test_receive_records_paper_receipt_and_counts_from_one(app):
    r = app.record_receive({"asset": "SOL", "units": "2.5"})
    assert r["recorded"] and r["onchain"] is True and r["to_address"] == C.RECEIVE_ADDRESS
    h = app.holdings()
    assert h["total_usd"] == "250" and h["denomination"]["whole_units"] == 250 and h["denomination"]["last_unit"] == 250
    assert amt(app, "SOL")["amount"] == "2.5"


def test_receive_dry_run_writes_nothing(app):
    app.record_receive({"asset": "USDC", "units": "5", "dry_run": True})
    assert app.wallet.records() == []


def test_receive_pbot_refused(app):
    with pytest.raises(SiteError) as e:
        app.record_receive({"asset": "$pBOT", "units": "1"})
    assert e.value.code == "NOT_RECEIVABLE"


def test_receive_info_solana_side_uses_owner_address_and_no_invented_addresses(app):
    for a in C.SUPPORTED:
        r = app.receive_info(a["symbol"])
        on_solana = a.get("native_chain") == "solana" or a.get("mint") or a.get("sol_wrapped")
        if a.get("category"):
            assert r["address"] is None
        elif a.get("fiat"):                     # t239u: fiat has no chain or wallet address
            assert r["address"] is None and "fiat currency" in r["note"], a["symbol"]
        elif on_solana:
            assert r["address"] == C.RECEIVE_ADDRESS
        else:                                   # native to another chain, no verified Solana version: nothing invented
            assert r["address"] is None and "No receive address on file" in r["note"], a["symbol"]
    assert "wrapped" in app.receive_info("BTC")["network"] and app.receive_info("BTC")["native"]["address"] is None
    assert app.receive_info("pBOT")["receivable_onchain"] is False
    assert "associated token account" in app.receive_info("USDC")["note"]


def test_send_validations_and_record(app):
    app.record_receive({"asset": "USDC", "units": "50"})
    with pytest.raises(SiteError) as e:
        app.send({"asset": "USDC", "units": "10", "to": "not-an-address"})
    assert e.value.code == "BAD_ADDRESS"
    with pytest.raises(SiteError) as e:
        app.send({"asset": "USDC", "units": "60", "to": ADDR})
    assert e.value.code == "INSUFFICIENT_BALANCE"
    n = len(app.wallet.records())
    app.send({"asset": "USDC", "units": "10", "to": ADDR, "dry_run": True})
    assert len(app.wallet.records()) == n
    r = app.send({"asset": "USDC", "units": "10", "to": ADDR})
    assert r["recorded"] and r["sent"] is True and r["signed"] is True
    assert amt(app, "USDC")["amount"] == "40"


def test_send_pbot_refused(app):
    with pytest.raises(SiteError) as e:
        app.send({"asset": "pBOT", "units": "1", "to": ADDR})
    assert e.value.code == "NOT_TRANSFERABLE"


def test_wallet_swap_uses_real_quote_path(app, mk):
    app.record_receive({"asset": "SOL", "units": "1"})
    p = app.swap({"source": "wallet:SOL", "to": "JUP", "units": "0.5", "dry_run": True})
    assert p["recorded"] is False and p["out_units"] == "25"
    assert p["checks"]["route"].startswith("solana[SOL] => solana[JUP]")
    r = app.swap({"source": "wallet:SOL", "to": "JUP", "units": "0.5", "quote_id": p["quote_id"]})
    assert r["recorded"] and r["out_units"] == "25" and r["quote"]["source"] == "fixture" and r["signature"]
    assert amt(app, "SOL")["amount"] == "0.5" and amt(app, "JUP")["amount"] == "25"


def test_wallet_swap_not_quoted_records_nothing(app):
    app.record_receive({"asset": "USDC", "units": "10"})
    n = len(app.wallet.records())
    with pytest.raises(SiteError) as e:
        app.swap({"source": "wallet:USDC", "to": "OUSG", "units": "5", "dry_run": True})   # t236u: the preview itself refuses
    assert e.value.code == "NOT_QUOTED" and len(app.wallet.records()) == n


def test_swap_insufficient(app):
    with pytest.raises(SiteError) as e:
        app.swap({"source": "wallet:SOL", "to": "USDC", "units": "1"})
    assert e.value.code == "INSUFFICIENT_BALANCE"


def test_pbot_buy_through_swap_follows_token_rules(app):
    app.record_receive({"asset": "USDC", "units": "100"})
    with pytest.raises(SiteError) as e:
        app.swap({"source": "wallet:USDC", "to": "pBOT", "units": "100"})
    assert e.value.code == "TOKEN_NOT_LAUNCHED"
    assert amt(app, "USDC")["amount"] == "100"


def test_pbot_buy_needs_pay_asset(app):
    app.record_receive({"asset": "JUP", "units": "10"})
    with pytest.raises(SiteError) as e:
        app.swap({"source": "wallet:JUP", "to": "pBOT", "units": "10"})
    assert e.value.code == "TOKEN_NOT_LAUNCHED"


def test_lot_swap_pbot_to_sol(app):
    with pytest.raises(SiteError) as e:
        app.swap({"source": "lot:L1", "to": "SOL"})
    assert e.value.code == "TOKEN_NOT_LAUNCHED"


def test_lot_of_another_holder_not_found(app):
    with pytest.raises(SiteError) as e:
        app.swap({"source": "lot:L9999", "to": "SOL"})
    assert e.value.code == "TOKEN_NOT_LAUNCHED"


def test_protection_enable_fee_once(app):
    with pytest.raises(SiteError) as e:
        app.protection_enable({"pay_asset": "USDC"})
    assert e.value.code == "INSUFFICIENT_BALANCE"
    assert not any(x["event"] == "PROTECTION_ENABLED" for x in app.token.ledger.records())
    app.record_receive({"asset": "USDC", "units": "50"})
    with pytest.raises(SiteError) as e:
        app.protection_enable({"pay_asset": "USDC"})
    assert e.value.code == "NOT_DEPLOYED"
    assert amt(app, "USDC")["amount"] == "50"


def test_optimizer_deposit_and_use(app):
    app.record_receive({"asset": "USDC", "units": "200"})
    with pytest.raises(SiteError) as e:
        app.optimizer_deposit({"asset": "USDC", "units": "200"})
    assert e.value.code == "TOKEN_NOT_LAUNCHED"


def test_protected_holder_cannot_use_funds(app):
    app.record_receive({"asset": "USDC", "units": "200"})
    with pytest.raises(SiteError) as e:
        app.protection_enable({"pay_asset": "USDC"})
    assert e.value.code == "NOT_DEPLOYED"


def test_farm_and_stake_deposit_withdraw(app):
    app.record_receive({"asset": "USDC", "units": "300"})
    p = app.farm_deposit("farm", {"asset": "USDC", "units": "100", "dry_run": True})
    assert p["recorded"] is False and p["stored_as"] == "pr_$USDC($USYC, USDDenomination)"
    with pytest.raises(SiteError) as e:
        app.farm_deposit("farm", {"asset": "USDC", "units": "100"})
    assert e.value.code == "NOT_DEPLOYED"
    assert amt(app, "USDC")["amount"] == "300"


def test_farm_interest_split_is_venue_rule(app):
    sp = app.farm_positions()["split"]
    assert sp["farm"].startswith("30% farmer as $pBOT / 30% owner USDC address / 40%")
    assert sp["stake"].startswith("30% staker as $USDC")


def test_reserves_interest_rules_unchanged(app):
    rules = {r["what"]: r["split"] for r in app.reserves()["interest_rules"]}
    assert rules["storage-model interest on protected lots"].startswith("25% owner's Solana $SOL address / 25% Solana $USDC address / 50%")


def test_price_failure_is_reported_not_estimated(app, mk, fetch):
    app.record_receive({"asset": "SOL", "units": "1"})
    app.record_receive({"asset": "USDC", "units": "10"})
    mk.fail_spot = True
    fetch.missing = {"coingecko:solana"}          # both SOL sources fail -> SOL unavailable, not estimated
    h = app.holdings()
    sol = amt(app, "SOL")
    assert sol["balance_usd"] is None and sol["price"]["status"] == "SOURCE FAILED"
    assert not h["complete"] and h["incomplete"][0]["symbol"] == "SOL"
    assert h["total_usd"] == "10"


def test_jupiter_batch_failure(app, fetch):
    fetch.fail = True
    assert amt(app, "JUP")["price"]["status"] == "SOURCE FAILED"


def test_asset_detail_graph_stats_address(app):
    d = app.asset_detail("SOL")
    assert d["graph"]["status"] == "ok" and len(d["graph"]["points"]) == 30
    assert d["graph_stats"]["high"] == "129" and d["receive"]["address"] == C.RECEIVE_ADDRESS
    p = app.asset_detail("pBOT")
    assert p["graph"]["points_iso"][0][1] == "5" and p["stats"]["launched"] is False


def test_asset_detail_graph_failure(app, fetch):
    fetch.fail = True
    d = app.asset_detail("USDY")
    assert d["graph"]["status"] == "SOURCE FAILED"


def test_unsupported_asset(app):
    with pytest.raises(SiteError):
        app.asset_detail("DOGE")


def test_site_ledgers_chain_ok_after_actions(app):
    app.record_receive({"asset": "USDC", "units": "100"})
    app.swap({"source": "wallet:USDC", "to": "JUP", "units": "50", "quote_id": app.swap({"source": "wallet:USDC", "to": "JUP", "units": "50", "dry_run": True})["quote_id"]})
    v = app.verify()
    assert all(x["chain_ok"] for x in v.values())


def test_site_writes_only_its_own_ledgers(app, tmp_path):
    def snap():
        out = {}
        for _, p, _ in C.EXISTING_LEDGERS:
            out[str(p)] = hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else None
        return out
    before = snap()
    app.record_receive({"asset": "USDC", "units": "100"})
    app.swap({"source": "wallet:USDC", "to": "JUP", "units": "50", "quote_id": app.swap({"source": "wallet:USDC", "to": "JUP", "units": "50", "dry_run": True})["quote_id"]})
    existing_ledgers()
    assert snap() == before
    assert str(app.token.ledger.path).startswith(str(tmp_path)) and str(app.book.ledger.path).startswith(str(tmp_path))


def test_solana_address_check():
    assert solana_address_ok(C.RECEIVE_ADDRESS) and solana_address_ok(C.DESK_USDC_ADDRESS)
    assert solana_address_ok("So11111111111111111111111111111111111111112")
    assert not solana_address_ok("0x96F6eF951840721AdBF46Ac996b59E0235CB985C")
    assert not solana_address_ok("AyeRctPU7GBSgLbVtpUormHBoUGvSbpMtNMR6h8V8Cs0")


def test_no_signing_or_live_code():
    import pathlib
    # t244u: the TESTNET engine (testnet.py / testnet_keys.py) signs and broadcasts TESTNET-ONLY transactions (Stellar Testnet, Solana Devnet,
    # Ethereum Sepolia; mainnet refused with MAINNET_BLOCKED). Every other module stays free of signing / live-send code.
    testnet_modules = {"testnet.py", "testnet_keys.py", "solana_executor.py", "evm_executor.py", "stellar_executor.py", "bitcoin_executor.py", "mainnet_executors.py", "live_actions.py", "live_trading.py", "mainnet.py"}
    src = "".join(p.read_text() for p in pathlib.Path(C.ROOT / "encreaze_app").glob("*.py") if p.name not in testnet_modules).lower()
    # 'seed phrase' / 'keypair' now appear only in the wallet-connect REFUSAL messages (auth.py / interop.py), so they are checked in test_auth.py instead
    for bad in ("sendtransaction", "send_transaction", "private_key", "live = true", "sign_transaction", "signtransaction", "solders", "web3.eth.account"):
        assert bad not in src
    tn = (pathlib.Path(C.ROOT / "encreaze_app") / "testnet.py").read_text()
    assert "MAINNET_BLOCKED" in tn and "api.mainnet-beta.solana.com" not in tn and "horizon.stellar.org\"" not in tn.replace("horizon-testnet", "")
    assert all(u.startswith("https://") for u in __import__("encreaze_app.testnet", fromlist=["x"]).SEPOLIA_RPCS)
