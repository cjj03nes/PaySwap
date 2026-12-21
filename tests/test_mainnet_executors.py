"""Unit tests for ENCREAZE multi-chain mainnet executors (Solana, Ethereum/EVM, Stellar, Bitcoin).

ZERO mainnet broadcasts — all RPC/API broadcast paths are mocked or tested offline.
Verifies cryptographic encoding, signing, self-verification, tamper detection, safety gates,
kill-switch / PAPER blocking, unfunded wallet errors, and ENCREAZE server wiring.
"""
from __future__ import annotations

import base64
import json
import struct
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from encreaze_app import bitcoin_executor as BTC
from encreaze_app import evm_executor as EVM
from encreaze_app import live_trading as LT
from encreaze_app import mainnet as MN
from encreaze_app import mainnet_executors as MEX
from encreaze_app import solana_executor as SOL
from encreaze_app import stellar_executor as XLM
from encreaze_app.account_addresses import (
    bech32_encode_segwit_v0,
    compress_secp_pub,
    hash160,
    stellar_strkey_public,
)
from encreaze_app.accounts import AccountApps
import socket
from encreaze_app.auth import COOKIE, Auth
from encreaze_app.noncustodial import b58encode
from encreaze_app.prices import PriceBook
from encreaze_app.server import make_server
from encreaze_app.testnet_keys import SECP_N, ed25519_generate, ed25519_public, evm_address, secp_generate
from tests.conftest import FakeFetch, FakeMarket, FakeNet


@pytest.fixture(autouse=True)
def _clean_live_env(monkeypatch):
    for k in (
        "ENCREAZE_MODE",
        "ENCREAZE_MAINNET_ARMED",
        "ENCREAZE_SOLANA_MAINNET_ARMED",
        "ENCREAZE_ETH_MAINNET_ARMED",
        "STELLAR_MAINNET_ARMED",
        "ENCREAZE_BTC_MAINNET_ARMED",
        "ENCREAZE_LIVE_CAPS_MODE",
        "ENCREAZE_LIVE_MAX_TX_USD",
        "ENCREAZE_LIVE_MAX_DAILY_USD",
        "ENCREAZE_LIVE_MAX_SLIPPAGE_BPS",
    ):
        monkeypatch.delenv(k, raising=False)


def _arm(monkeypatch, chain: str):
    monkeypatch.setenv("ENCREAZE_MODE", "LIVE")
    monkeypatch.setenv("ENCREAZE_MAINNET_ARMED", "1")
    monkeypatch.setenv(MN.CHAIN_ARM_FLAGS[chain], "1")
    monkeypatch.setenv("ENCREAZE_LIVE_MAX_TX_USD", "100")
    monkeypatch.setenv("ENCREAZE_LIVE_MAX_DAILY_USD", "500")
    monkeypatch.setenv("ENCREAZE_LIVE_MAX_SLIPPAGE_BPS", "50")


# ---------------------------------------------------------------------------
# 1. Solana Executor Tests
# ---------------------------------------------------------------------------

def test_solana_compact_u16_and_ata_derivation():
    for n in (0, 1, 127, 128, 255, 16383, 16384, 65535):
        enc = SOL.encode_compact_u16(n)
        val, off = SOL.decode_compact_u16(enc, 0)
        assert val == n and off == len(enc)

    _seed, pub = ed25519_generate()
    ata_spl = SOL.derive_ata(pub, SOL.VERIFIED_SOLANA_MINTS["USDC"]["mint"], SOL.TOKEN_PROGRAM_ID)
    ata_t22 = SOL.derive_ata(pub, SOL.VERIFIED_SOLANA_MINTS["GBZS"]["mint"], SOL.TOKEN_2022_PROGRAM_ID)
    assert len(ata_spl) == 32 and len(ata_t22) == 32
    assert ata_spl != ata_t22
    assert not SOL._is_on_ed25519_curve(ata_spl)
    assert not SOL._is_on_ed25519_curve(ata_t22)


def test_solana_sol_and_spl_transfer_sign_and_verify():
    seed, pub = ed25519_generate()
    _, dst = ed25519_generate()
    from_b58 = b58encode(pub)
    to_b58 = b58encode(dst)
    bh = b58encode(bytes(range(1, 33)))

    # Native SOL transfer
    raw_sol = SOL.build_sol_transfer_tx(from_b58, to_b58, 10_000_000, bh)
    signed_sol, sig_b58 = SOL.sign_solana_transaction(raw_sol, seed)
    ver = SOL.verify_solana_transaction_signature(signed_sol, from_b58)
    assert ver["valid"] is True and ver["version"] == "legacy"
    assert ver["signers"][0]["signature"] == sig_b58

    # Tamper detection
    tampered = bytearray(signed_sol)
    tampered[-1] ^= 0x01
    assert SOL.verify_solana_transaction_signature(bytes(tampered), from_b58)["valid"] is False

    # SPL USDC + Token-2022 GBZS transfers
    for sym in ("USDC", "GBZS"):
        meta = SOL.resolve_solana_asset(sym)
        raw_spl = SOL.build_spl_transfer_tx(from_b58, to_b58, meta["mint"], 1_000_000, meta["decimals"], bh, token_program=meta["program"])
        signed_spl, _ = SOL.sign_solana_transaction(raw_spl, seed)
        assert SOL.verify_solana_transaction_signature(signed_spl, from_b58)["valid"] is True


def test_solana_versioned_v0_tx_signing():
    seed, pub = ed25519_generate()
    bh = bytes(range(32))
    # Minimal synthetic v0 versioned message: 0x80 prefix + header(1,0,1) + 2 keys + blockhash + 0 ixs + 0 ALTs
    v0_msg = bytes([0x80, 1, 0, 1, 2]) + pub + SOL.SYSTEM_PROGRAM_ID + bh + bytes([0, 0])
    unsigned_v0 = bytes([1]) + (b"\x00" * 64) + v0_msg
    signed_v0, _ = SOL.sign_solana_transaction(unsigned_v0, seed)
    ver = SOL.verify_solana_transaction_signature(signed_v0, pub)
    assert ver["valid"] is True and ver["version"] == 0


def test_solana_safety_gates_block_paper_killswitch_and_unfunded(monkeypatch, tmp_path):
    seed, pub = ed25519_generate()
    _, dst = ed25519_generate()
    from_b58, to_b58 = b58encode(pub), b58encode(dst)
    bh = b58encode(bytes(range(1, 33)))
    sent = []

    monkeypatch.setattr(SOL, "get_latest_blockhash", lambda rpc_url=None: {"blockhash": bh, "last_valid_block_height": 1, "latency_ms": 1.0})
    monkeypatch.setattr(SOL, "simulate_transaction", lambda tx, rpc_url=None, sig_verify=False: {"ok": True, "err": None, "units_consumed": 450, "logs": [], "latency_ms": 1.0})
    monkeypatch.setattr(SOL, "solana_rpc", lambda m, p=None, rpc_url=None, timeout=20: sent.append(m) or ({"result": "fake"}, 1.0))

    # 1. Dry-run never broadcasts
    monkeypatch.setattr(SOL, "get_sol_balance_lamports", lambda a, rpc_url=None: 0)
    r = SOL.execute_transfer(asset="SOL", amount_ui="0.01", from_pubkey=from_b58, to_pubkey=to_b58, signer_seed32=seed, dry_run=True, broadcast=False, data_dir=tmp_path)
    assert r["dry_run"] is True and r["broadcast"] is False and r["signed"] is True and not sent

    # 2. Unfunded wallet on broadcast raises 422 INSUFFICIENT_ONCHAIN_BALANCE
    with pytest.raises(SOL.SolanaExecutorError) as e_bal:
        SOL.execute_transfer(asset="SOL", amount_ui="0.01", from_pubkey=from_b58, to_pubkey=to_b58, signer_seed32=seed, dry_run=False, broadcast=True, data_dir=tmp_path)
    assert e_bal.value.status == 422 and e_bal.value.code == "INSUFFICIENT_ONCHAIN_BALANCE" and not sent

    # 3. Funded wallet but PAPER mode (disarmed) blocked by 7-gate LiveTradingError
    monkeypatch.setattr(SOL, "get_sol_balance_lamports", lambda a, rpc_url=None: 5_000_000_000)
    with pytest.raises(LT.LiveTradingError) as e_dis:
        SOL.execute_transfer(asset="SOL", amount_ui="0.01", from_pubkey=from_b58, to_pubkey=to_b58, signer_seed32=seed, dry_run=False, broadcast=True, notional_usd=5.0, data_dir=tmp_path)
    assert e_dis.value.status == 403 and e_dis.value.code == "LIVE_TRADING_DISARMED" and not sent

    # 4. Armed + kill-switch engaged -> blocked by KILL_SWITCH_ACTIVE
    _arm(monkeypatch, "solana")
    LT.engage_kill_switch("test halt", "owner", data_dir=tmp_path)
    with pytest.raises(LT.LiveTradingError) as e_ks:
        SOL.execute_transfer(asset="SOL", amount_ui="0.01", from_pubkey=from_b58, to_pubkey=to_b58, signer_seed32=seed, dry_run=False, broadcast=True, notional_usd=5.0, data_dir=tmp_path)
    assert e_ks.value.status == 403 and e_ks.value.code == "KILL_SWITCH_ACTIVE" and not sent


# ---------------------------------------------------------------------------
# 2. Ethereum / EVM Executor Tests
# ---------------------------------------------------------------------------

def test_evm_rfc6979_eip1559_sign_and_recover_sender():
    priv, pub65 = secp_generate()
    expected_sender = evm_address(pub65)
    # Deterministic RFC 6979 check
    digest = bytes(range(32))
    sig1 = EVM.rfc6979_sign_secp256k1(priv, digest)
    sig2 = EVM.rfc6979_sign_secp256k1(priv, digest)
    assert sig1 == sig2
    assert 1 <= sig1[1] <= SECP_N // 2  # low-S enforced

    # EIP-1559 native ETH transfer
    signed = EVM.build_and_sign_eip1559_tx(
        priv32=priv,
        chain_id=1,
        nonce=7,
        max_priority_fee_per_gas=1_500_000_000,
        max_fee_per_gas=30_000_000_000,
        gas_limit=21_000,
        to="0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
        value_wei=100_000_000_000_000_000,
        data=b"",
    )
    assert signed["raw_tx_hex"].startswith("0x02")
    assert signed["recovered_sender"] == expected_sender
    assert EVM.recover_eip1559_sender(signed["raw_tx_hex"]) == expected_sender

    # ERC-20 transfer & Uniswap v3 calldata lengths
    cd_xfer = EVM.encode_erc20_transfer(expected_sender, 1_000_000)
    assert len(cd_xfer) == 4 + 64 and cd_xfer[:4].hex() == "a9059cbb"
    cd_quote = EVM.encode_uniswap_v3_quote_exact_input_single(
        EVM.VERIFIED_ETH_TOKENS["WETH"]["address"], EVM.VERIFIED_ETH_TOKENS["USDC"]["address"], 10**17, fee=500
    )
    assert len(cd_quote) == 4 + 160 and cd_quote[:4].hex() == "c6a5026a"


def test_evm_safety_gates_block_paper_and_unfunded(monkeypatch, tmp_path):
    priv, pub65 = secp_generate()
    sender = evm_address(pub65)
    sent = []

    monkeypatch.setattr(EVM, "get_mainnet_fee_params", lambda rpc_url=None: {
        "chain_id": 1, "rpc_url": "https://ethereum-rpc.publicnode.com",
        "gas_price_wei": 10_000_000_000, "max_priority_fee_per_gas": 1_000_000_000, "max_fee_per_gas": 20_000_000_000, "latency_ms": 1.0,
    })
    monkeypatch.setattr(EVM, "eth_rpc", lambda m, p=None, rpc_url=None, timeout=20: (
        ("0x0", "https://ethereum-rpc.publicnode.com", 1.0) if m == "eth_getTransactionCount"
        else sent.append(m) or ("0xdead", "https://ethereum-rpc.publicnode.com", 1.0)
    ))
    monkeypatch.setattr(EVM, "get_eth_balance_wei", lambda addr, rpc_url=None: 0)

    # Unfunded broadcast -> 422
    with pytest.raises(EVM.EvmExecutorError) as e_bal:
        EVM.execute_transfer(asset="ETH", amount_ui="0.01", from_address=sender, to_address=sender, priv32=priv, dry_run=False, broadcast=True, data_dir=tmp_path)
    assert e_bal.value.status == 422 and e_bal.value.code == "INSUFFICIENT_ONCHAIN_BALANCE" and not sent

    # Funded but PAPER mode -> 403 LIVE_TRADING_DISARMED
    monkeypatch.setattr(EVM, "get_eth_balance_wei", lambda addr, rpc_url=None: 10**19)
    with pytest.raises(LT.LiveTradingError) as e_dis:
        EVM.execute_transfer(asset="ETH", amount_ui="0.01", from_address=sender, to_address=sender, priv32=priv, dry_run=False, broadcast=True, notional_usd=20.0, data_dir=tmp_path)
    assert e_dis.value.status == 403 and e_dis.value.code == "LIVE_TRADING_DISARMED" and not sent


# ---------------------------------------------------------------------------
# 3. Stellar Executor Tests
# ---------------------------------------------------------------------------

def test_stellar_xdr_payment_and_path_payment_sign_and_verify():
    seed, pub = ed25519_generate()
    _, dst_pub = ed25519_generate()
    src = stellar_strkey_public(pub)
    dst = stellar_strkey_public(dst_pub)

    # Native XLM payment
    tx_xlm = XLM.build_payment_tx_xdr(source_address=src, dest_address=dst, seq=1001, asset="XLM", amount_ui="12.5", fee=200, memo="encreaze")
    signed_xlm = XLM.sign_stellar_tx(tx_xlm, seed)
    ver_xlm = XLM.verify_stellar_envelope(signed_xlm["envelope_xdr_b64"], src)
    assert ver_xlm["valid"] is True and ver_xlm["tx_hash"] == signed_xlm["tx_hash"]

    # Credit USDC PathPaymentStrictSend
    tx_swap = XLM.build_path_payment_strict_send_tx_xdr(
        source_address=src, dest_address=src, seq=1002,
        send_asset="XLM", send_amount_ui="10", dest_asset="USDC", dest_min_ui="1.0", path=[], fee=200,
    )
    signed_swap = XLM.sign_stellar_tx(tx_swap, seed)
    assert XLM.verify_stellar_envelope(signed_swap["envelope_xdr_b64"], src)["valid"] is True

    # Tamper detection
    raw_env = bytearray(base64.b64decode(signed_swap["envelope_xdr_b64"]))
    raw_env[10] ^= 0xFF
    assert XLM.verify_stellar_envelope(base64.b64encode(bytes(raw_env)).decode("ascii"), src)["valid"] is False


def test_stellar_safety_gates_block_paper_and_unfunded(monkeypatch, tmp_path):
    seed, pub = ed25519_generate()
    _, dst_pub = ed25519_generate()
    src, dst = stellar_strkey_public(pub), stellar_strkey_public(dst_pub)

    # Unfunded account on broadcast -> 422 STELLAR_ACCOUNT_UNFUNDED
    monkeypatch.setattr(XLM, "_horizon_request", lambda path, method="GET", form_data=None, base_url=None, timeout=20: (404, {"status": 404}, 1.0))
    with pytest.raises(XLM.StellarExecutorError) as e_unf:
        XLM.execute_transfer(asset="XLM", amount_ui="1", source_address=src, dest_address=dst, signer_seed32=seed, dry_run=False, broadcast=True, data_dir=tmp_path)
    assert e_unf.value.status == 422 and e_unf.value.code == "STELLAR_ACCOUNT_UNFUNDED"

    # Funded account but PAPER mode -> 403 LIVE_TRADING_DISARMED
    monkeypatch.setattr(XLM, "_horizon_request", lambda path, method="GET", form_data=None, base_url=None, timeout=20: (
        200, {"sequence": "100", "balances": [{"asset_type": "native", "balance": "50.0000000"}]}, 1.0
    ))
    with pytest.raises(LT.LiveTradingError) as e_dis:
        XLM.execute_transfer(asset="XLM", amount_ui="1", source_address=src, dest_address=dst, signer_seed32=seed, dry_run=False, broadcast=True, notional_usd=1.0, data_dir=tmp_path)
    assert e_dis.value.status == 403 and e_dis.value.code == "LIVE_TRADING_DISARMED"


# ---------------------------------------------------------------------------
# 4. Bitcoin Executor Tests
# ---------------------------------------------------------------------------

def test_bitcoin_p2wpkh_build_sign_and_verify():
    priv, pub65 = secp_generate()
    from_addr, pub33, h160 = BTC.p2wpkh_address_from_priv(priv)
    assert from_addr.startswith("bc1q")
    assert hash160(compress_secp_pub(pub65)) == h160

    _, dst_pub65 = secp_generate()
    to_addr = bech32_encode_segwit_v0("bc", hash160(compress_secp_pub(dst_pub65)))

    utxos = [
        {"txid": "ab" * 32, "vout": 0, "value": 100_000},
        {"txid": "cd" * 32, "vout": 1, "value": 50_000},
    ]
    built = BTC.build_and_sign_p2wpkh_tx(
        priv32=priv,
        utxos=utxos,
        to_address=to_addr,
        amount_sats=40_000,
        fee_rate_sat_vb=10,
    )
    assert built["witness_verified"] is True
    assert len(built["txid"]) == 64 and len(built["wtxid"]) == 64
    assert built["txid"] != built["wtxid"]  # SegWit marker/witness distinguishes wtxid from txid
    assert built["change_sats"] > 0 and built["fee_sats"] > 0

    # Independent BIP-143 witness verification
    outputs = [(val, bytes.fromhex(spk_hex)) for val, spk_hex in built["outputs_spec"]]
    witnesses = [[bytes.fromhex(h) for h in stack] for stack in built["witnesses_hex"]]
    ver = BTC.verify_p2wpkh_tx_witness(
        inputs=built["selected_inputs"],
        outputs=outputs,
        witnesses=witnesses,
        expected_from_address=from_addr,
    )
    assert ver["valid"] is True

    # Tamper detection (alter output value)
    bad_outputs = [(outputs[0][0] + 1, outputs[0][1])] + outputs[1:]
    ver_bad = BTC.verify_p2wpkh_tx_witness(
        inputs=built["selected_inputs"],
        outputs=bad_outputs,
        witnesses=witnesses,
        expected_from_address=from_addr,
    )
    assert ver_bad["valid"] is False


def test_bitcoin_safety_gates_block_paper_and_unfunded(monkeypatch, tmp_path):
    priv, _ = secp_generate()
    from_addr, _, _ = BTC.p2wpkh_address_from_priv(priv)
    _, dst_pub = secp_generate()
    to_addr = bech32_encode_segwit_v0("bc", hash160(compress_secp_pub(dst_pub)))

    monkeypatch.setattr(BTC, "get_recommended_fees", lambda api_url=None: {
        "fastest_sat_vb": 10, "half_hour_sat_vb": 8, "hour_sat_vb": 5, "economy_sat_vb": 2, "minimum_sat_vb": 1, "endpoint": "https://mempool.space/api", "latency_ms": 1.0,
    })
    monkeypatch.setattr(BTC, "get_address_utxos", lambda addr, api_url=None: [])

    # Unfunded broadcast -> 422
    with pytest.raises(BTC.BitcoinExecutorError) as e_bal:
        BTC.execute_transfer(amount_btc="0.001", from_address=from_addr, to_address=to_addr, priv32=priv, dry_run=False, broadcast=True, data_dir=tmp_path)
    assert e_bal.value.status == 422 and e_bal.value.code == "INSUFFICIENT_ONCHAIN_BALANCE"

    # Funded but PAPER mode -> 403 LIVE_TRADING_DISARMED
    monkeypatch.setattr(BTC, "get_address_utxos", lambda addr, api_url=None: [{"txid": "11" * 32, "vout": 0, "value": 500_000}])
    with pytest.raises(LT.LiveTradingError) as e_dis:
        BTC.execute_transfer(amount_btc="0.001", from_address=from_addr, to_address=to_addr, priv32=priv, dry_run=False, broadcast=True, notional_usd=90.0, data_dir=tmp_path)
    assert e_dis.value.status == 403 and e_dis.value.code == "LIVE_TRADING_DISARMED"


# ---------------------------------------------------------------------------
# 5. ENCREAZE Account Key Unsealing & Server Wiring Tests
# ---------------------------------------------------------------------------

def test_auth_unseal_keys_matches_all_4_public_addresses(monkeypatch, tmp_path):
    monkeypatch.setenv("ENCREAZE_OWNER_EMAIL", "owner@example.com")
    auth = Auth(tmp_path / "accounts" / "users.json", iterations=1000)
    auth.signup("owner@example.com", "StrongPass123!")
    pub = auth.account_addresses("owner@example.com")
    keys = auth.unseal_account_keys("owner@example.com")
    assert pub is not None and keys is not None

    # Verify each unsealed private key derives the exact public address stored on the account
    assert b58encode(ed25519_public(bytes.fromhex(keys["solana_seed_hex"]))) == pub["chains"]["solana"]
    assert evm_address(EVM.secp_pub_from_priv(bytes.fromhex(keys["ethereum_priv_hex"]))) == pub["chains"]["ethereum"]
    assert stellar_strkey_public(ed25519_public(bytes.fromhex(keys["stellar_seed_hex"]))) == pub["chains"]["stellar"]
    btc_addr, _, _ = BTC.p2wpkh_address_from_priv(bytes.fromhex(keys["bitcoin_priv_hex"]))
    assert btc_addr == pub["chains"]["bitcoin"]


def test_server_mainnet_routes_wired_and_owner_gated(monkeypatch, tmp_path):
    monkeypatch.setenv("ENCREAZE_OWNER_EMAIL", "owner@example.com")
    auth = Auth(tmp_path / "accounts" / "users.json", iterations=1000)
    auth.signup("owner@example.com", "StrongPass123!")
    tok, _ = auth.login("owner@example.com", "StrongPass123!")

    mk = FakeMarket()
    book = PriceBook(mk, fetch=FakeFetch(), ttl=0, hist_ttl=0, fail_ttl=0)
    pool = AccountApps(tmp_path / "ledgers", market=mk, prices=book, net=FakeNet())
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    srv = make_server(pool, host="127.0.0.1", port=port, auth=auth, require_login=True)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{port}"
        # Logged-out POST to /api/mainnet/quote -> 401
        req_anon = urllib.request.Request(
            f"{base}/api/mainnet/quote",
            data=json.dumps({"chain": "solana"}).encode(),
            headers={"Content-Type": "application/json", "X-Encreaze": "paper"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as e_anon:
            urllib.request.urlopen(req_anon, timeout=5)
        assert e_anon.value.code == 401

        # Owner GET /api/mainnet/readiness includes executors for all 4 chains + bitcoin arm state
        req_rd = urllib.request.Request(
            f"{base}/api/mainnet/readiness",
            headers={"Cookie": f"{COOKIE}={tok}"},
        )
        with urllib.request.urlopen(req_rd, timeout=5) as r:
            body = json.loads(r.read().decode())
        assert set(body["executors"].keys()) == {"solana", "ethereum", "stellar", "bitcoin"}
        assert all(body["executors"][c]["ready"] is True for c in ("solana", "ethereum", "stellar", "bitcoin"))
        assert "bitcoin" in body["mainnet"]["chains"]
        assert body["mainnet"]["mainnet_writes_blocked"] is True
    finally:
        srv.shutdown()
        srv.server_close()
