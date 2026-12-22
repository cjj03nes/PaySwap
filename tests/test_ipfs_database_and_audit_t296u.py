"""t296u tests: IPFS database URL backend (ENCREAZE_DATABASE_URL=ipfs://...) and security audit fixes."""
from __future__ import annotations

from decimal import Decimal

import math
import urllib.error
import urllib.request

import pytest

from encreaze_app import bitcoin_executor as BTC
from encreaze_app import db as DB
from encreaze_app import db_ipfs as DB_IPFS
from encreaze_app import evm_executor as EVM
from encreaze_app import ipfs_store as IPFS
from encreaze_app import mainnet as MN
from encreaze_app import mainnet_executors as MEX
from encreaze_app import stellar_executor as XLM


# ---- 1. IPFS database URL parsing & SSRF protection ---------------------------------------
def test_ipfs_url_parsing_valid():
    assert DB_IPFS.is_ipfs_url("ipfs://")
    assert DB_IPFS.is_ipfs_url("ipfs://local")
    assert DB_IPFS.is_ipfs_url("ipfs://127.0.0.1:5001/encreaze")
    assert DB_IPFS.is_ipfs_url("ipfs://pinata/prod")
    assert DB_IPFS.is_ipfs_url("ipfs+http://127.0.0.1:5001/ns1")
    assert DB_IPFS.is_ipfs_url("ipfs+https://ipfs.example.com:5001/ns2")

    p1 = DB_IPFS.parse_ipfs_database_url("ipfs://127.0.0.1:5001/encreaze")
    assert p1["rpc_urls"] == ["http://127.0.0.1:5001"]
    assert p1["namespace"] == "encreaze"
    assert p1["mode"] == "kubo"

    p2 = DB_IPFS.parse_ipfs_database_url("ipfs://pinata/staging")
    assert p2["mode"] == "pinata"
    assert p2["rpc_urls"] == []
    assert p2["namespace"] == "staging"


@pytest.mark.parametrize(
    "bad_url",
    [
        "ipfs://169.254.169.254/latest",
        "ipfs://10.0.0.1:5001/db",
        "ipfs://user:pass@127.0.0.1:5001/db",
        "ipfs+http://example.com:5001/db",
        "ipfs+https://169.254.169.254/db",
        "ipfs+https://10.0.0.5/db",
        "ipfs+https://localhost/db",
        "ipfs+https://metadata.internal/db",
        "ipfs://127.0.0.1:5001/bad..ns?head=not-a-cid!",
    ],
)
def test_ipfs_url_ssrf_and_validation_rejected(bad_url):
    with pytest.raises(ValueError):
        DB_IPFS.parse_ipfs_database_url(bad_url)


# ---- 2. IpfsDatabase write + encrypted IPFS round-trip + fresh mirror hydration -----------
def test_open_db_ipfs_round_trip(tmp_path, monkeypatch):
    monkeypatch.delenv("ENCREAZE_PINATA_JWT", raising=False)
    monkeypatch.delenv("ENCREAZE_IPFS_REMOTE_PIN_URL", raising=False)
    monkeypatch.delenv("ENCREAZE_IPFS_REMOTE_GATEWAYS", raising=False)

    key_dir = tmp_path / "keys"
    key_dir.mkdir(mode=0o700)
    mirror1 = tmp_path / "m1" / "encreaze.db"

    db1 = DB.open_db(
        path=mirror1,
        database_url="ipfs://127.0.0.1:5001/t296u_test",
        key_dir=key_dir,
    )
    assert isinstance(db1, DB_IPFS.IpfsDatabase)
    s_row = db1.upsert_sender(
        address="AvUq8NEZxjcALJcXre5faQTyukDNA9CReN7noZEqsqgR",
        chain="solana",
        account_id="acct-t296u",
        verified=True,
        metadata={"source": "ipfs-db-test", "label": "owner-sol"},
    )
    n_row = db1.upsert_node(
        node_id="sol-mainnet-t296u",
        chain="solana",
        network="mainnet",
        rpc_url="https://api.mainnet-beta.solana.com",
        status="ok",
        block_height=484553189,
        latency_ms=42.5,
    )
    assert s_row["ipfs_cid"]
    assert n_row["ipfs_cid"]
    head = db1.head_cid
    assert head is not None
    st = db1.status()
    assert st["engine"] == "ipfs"
    assert st["head_cid"] == head
    assert st["ipfs_encrypted"] is True

    # Read back directly from IPFS
    loaded = db1.load_from_ipfs(head, hydrate_mirror=False)
    assert loaded["cid"] == head
    assert loaded["encrypted"] is True
    assert loaded["msg_senders_count"] >= 1
    assert loaded["nodes_count"] >= 1
    assert any(x["sender_address"] == "AvUq8NEZxjcALJcXre5faQTyukDNA9CReN7noZEqsqgR" for x in loaded["msg_senders"])
    assert any(x["node_id"] == "sol-mainnet-t296u" for x in loaded["nodes"])

    # If pinned to live Kubo (real CID, not local-sha256 fallback), verify a brand-new empty mirror hydrates from Kubo!
    if not head.startswith("local-sha256-"):
        mirror2 = tmp_path / "m2" / "encreaze.db"
        db2 = DB.open_db(
            path=mirror2,
            database_url=f"ipfs://127.0.0.1:5001/t296u_test?head={head}",
            key_dir=key_dir,
        )
        assert db2.sender("AvUq8NEZxjcALJcXre5faQTyukDNA9CReN7noZEqsqgR") is not None
        assert any(n["node_id"] == "sol-mainnet-t296u" for n in db2.nodes())


# ---- 3. Security audit regression tests ---------------------------------------------------
def test_ipfs_url_validator_blocks_private_https_ssrf():
    assert IPFS._remote_url_allowed("http://127.0.0.1:5001") is True
    assert IPFS._remote_url_allowed("https://api.pinata.cloud") is True
    assert IPFS._remote_url_allowed("https://169.254.169.254/latest") is False
    assert IPFS._remote_url_allowed("https://10.0.0.1/api") is False
    assert IPFS._remote_url_allowed("https://127.0.0.1:5001") is False
    assert IPFS._remote_url_allowed("https://service.internal/pin") is False
    assert IPFS._remote_url_allowed("https://router.local/pin") is False


def test_safe_https_opener_blocks_redirects():
    opener = MN.build_safe_https_opener()
    handlers = [type(h).__name__ for h in opener.handlers]
    assert "_NoRedirectHandler" in handlers
    nr = MN._NoRedirectHandler()
    req = urllib.request.Request("https://api.mainnet-beta.solana.com")
    with pytest.raises(MN.MainnetError) as exc:
        nr.redirect_request(req, None, 302, "Found", {}, "http://169.254.169.254/latest/meta-data/")
    assert exc.value.code == "RPC_REDIRECT_BLOCKED"


def test_resolve_live_notional_usd_prevents_capped_mode_bypass(monkeypatch):
    monkeypatch.setenv("ENCREAZE_LIVE_CAPS_MODE", "CAPPED")
    with pytest.raises(MN.MainnetError) as exc:
        MN.resolve_live_notional_usd(0)
    assert exc.value.code == "NOTIONAL_USD_REQUIRED"

    with pytest.raises(MN.MainnetError) as exc2:
        MN.resolve_live_notional_usd(float("nan"))
    assert exc2.value.code == "INVALID_NOTIONAL_USD"

    assert MN.resolve_live_notional_usd(25.5) == 25.5

    monkeypatch.setenv("ENCREAZE_LIVE_CAPS_MODE", "UNLIMITED")
    assert MN.resolve_live_notional_usd(0) == 1.0


def test_mainnet_executors_validate_slippage_and_notional():
    for bad_bps in (-1, 5001, "abc", True):
        with pytest.raises(MEX.MainnetExecutorError) as exc:
            MEX.quote_mainnet({"chain": "solana", "input_asset": "SOL", "output_asset": "USDC", "amount": "0.1", "slippage_bps": bad_bps})
        assert exc.value.code == "INVALID_SLIPPAGE_BPS"

    for bad_usd in (-5, "nan", "inf", "abc", True):
        with pytest.raises(MEX.MainnetExecutorError) as exc:
            MEX.execute_mainnet_swap(
                {"chain": "solana", "input_asset": "SOL", "output_asset": "USDC", "amount": "0.1", "notional_usd": bad_usd},
                account_addresses={"chains": {"solana": "AvUq8NEZxjcALJcXre5faQTyukDNA9CReN7noZEqsqgR"}},
            )
        assert exc.value.code == "INVALID_NOTIONAL_USD"


def test_signer_address_mismatch_blocked_evm_stellar_btc(monkeypatch):
    # EVM signer mismatch
    priv = bytes.fromhex("11" * 32)
    other_eth = "0x000000000000000000000000000000000000dEaD"
    monkeypatch.setattr(EVM, "get_mainnet_fee_params", lambda rpc_url=None: {"chain_id": 1, "rpc_url": "https://eth.example", "max_priority_fee_per_gas": 1, "max_fee_per_gas": 2})
    monkeypatch.setattr(EVM, "eth_rpc", lambda m, p=None, rpc_url=None: ("0x0", "https://eth.example", 1.0))
    with pytest.raises(EVM.EvmExecutorError) as exc_e:
        EVM.execute_transfer(asset="ETH", amount_ui="0.001", from_address=other_eth, to_address=other_eth, priv32=priv, dry_run=True, broadcast=False)
    assert exc_e.value.code == "SIGNER_ADDRESS_MISMATCH"

    # Stellar signer mismatch
    seed = bytes.fromhex("22" * 32)
    other_xlm = "GBKTVVS3VRZZMQFIB3B7MGJGEMY4J5KWFP54QOFXVSVFLRFJYEGAJBHX"
    monkeypatch.setattr(XLM, "get_account_info", lambda addr, base_url=None: {"sequence": 100, "balances_decimal": {"XLM": Decimal("100")}})
    with pytest.raises(XLM.StellarExecutorError) as exc_x:
        XLM.execute_transfer(asset="XLM", amount_ui="1", source_address=other_xlm, dest_address=other_xlm, signer_seed32=seed, dry_run=True, broadcast=False)
    assert exc_x.value.code == "SIGNER_ADDRESS_MISMATCH"

    # Bitcoin signer mismatch
    other_btc = "bc1qwhth4pqu96kwr2gzhdx4rue4ggexlnmp7usg58"
    monkeypatch.setattr(BTC, "get_recommended_fees", lambda api_url=None: {"half_hour_sat_vb": 2})
    monkeypatch.setattr(BTC, "get_address_utxos", lambda addr, api_url=None: [{"txid": "aa" * 32, "vout": 0, "value": 100000}])
    with pytest.raises(BTC.BitcoinExecutorError) as exc_b:
        BTC.execute_transfer(amount_btc="0.0001", from_address=other_btc, to_address=other_btc, priv32=priv, dry_run=True, broadcast=False)
    assert exc_b.value.code == "SIGNER_ADDRESS_MISMATCH"
