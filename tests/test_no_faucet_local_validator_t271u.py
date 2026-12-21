"""t271u: external faucet removed; loopback local-validator RPC overrides only; mainnet refused."""
import pathlib

import pytest

from encreaze_app import config as C
from encreaze_app import testnet as TN

ROOT = pathlib.Path(C.ROOT)


def test_no_external_faucet_code_remains():
    hits = []
    for d in ("encreaze_app", "web", "deploy"):
        base = ROOT / d
        if not base.exists():
            continue
        for p in base.rglob("*"):
            if not p.is_file() or "__pycache__" in p.parts or p.suffix not in (".py", ".js", ".html", ".css", ".yaml", ".yml", ".json", ".toml", ""):
                continue
            low = p.read_text(errors="ignore").lower()
            for bad in ("faucet", "requestairdrop", "friendbot"):
                if bad in low:
                    hits.append((str(p.relative_to(ROOT)), bad))
    assert hits == [], hits
    assert not hasattr(TN.TestnetEngine, "faucet")


def test_default_rpc_endpoints_are_public_testnets(monkeypatch):
    monkeypatch.delenv("ENCREAZE_SOLANA_RPC_URL", raising=False)
    monkeypatch.delenv("ENCREAZE_ETH_RPC_URL", raising=False)
    e = TN.rpc_endpoints()
    assert e["solana"] == "https://api.devnet.solana.com" and e["solana_local"] is False
    assert all(u.startswith("https://") for u in e["ethereum"]) and e["ethereum_local"] is False


def test_loopback_overrides_accepted(monkeypatch):
    monkeypatch.setenv("ENCREAZE_SOLANA_RPC_URL", "http://127.0.0.1:8899")
    monkeypatch.setenv("ENCREAZE_ETH_RPC_URL", "http://127.0.0.1:8545")
    e = TN.rpc_endpoints()
    assert e["solana"] == "http://127.0.0.1:8899" and e["solana_local"] is True
    assert e["ethereum"] == ["http://127.0.0.1:8545"] and e["ethereum_local"] is True
    monkeypatch.setenv("ENCREAZE_SOLANA_RPC_URL", "http://localhost:8899")
    assert TN.solana_rpc_url() == "http://localhost:8899"


MAINNET_SOL = "5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d"


@pytest.mark.parametrize("env,url", [
    ("ENCREAZE_SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com"),
    ("ENCREAZE_SOLANA_RPC_URL", "https://api.devnet.solana.com"),
    ("ENCREAZE_SOLANA_RPC_URL", "http://10.0.0.5:8899"),
    ("ENCREAZE_SOLANA_RPC_URL", "https://127.0.0.1:8899"),
    ("ENCREAZE_ETH_RPC_URL", "https://mainnet.infura.io/v3/x"),
    ("ENCREAZE_ETH_RPC_URL", "https://ethereum-rpc.publicnode.com"),
    ("ENCREAZE_ETH_RPC_URL", "http://192.168.1.2:8545"),
])
def test_non_loopback_or_mainnet_overrides_refused(monkeypatch, env, url):
    monkeypatch.delenv("ENCREAZE_SOLANA_RPC_URL", raising=False)
    monkeypatch.delenv("ENCREAZE_ETH_RPC_URL", raising=False)
    monkeypatch.setenv(env, url)
    with pytest.raises(TN.TestnetError) as e:
        TN.rpc_endpoints()
    assert e.value.status == 403 and e.value.code == "MAINNET_BLOCKED"


def test_mainnet_genesis_hash_refused(monkeypatch):
    monkeypatch.setattr(TN, "rpc", lambda url, method, params=None, timeout=0: ({"result": MAINNET_SOL}, 1.0))
    with pytest.raises(TN.TestnetError) as e:
        TN.check_solana_cluster("http://127.0.0.1:8899")
    assert e.value.code == "MAINNET_BLOCKED"
    monkeypatch.setattr(TN, "rpc", lambda url, method, params=None, timeout=0: ({"result": "LocalValidatorGenesis111"}, 1.0))
    assert TN.check_solana_cluster("http://127.0.0.1:8899") == "LocalValidatorGenesis111"


def test_evm_mainnet_chain_id_still_refused(tmp_path):
    from encreaze_app import db as DB, testnet_keys as TK
    eng = TN.TestnetEngine(DB.open_db(tmp_path / "d.db"), keys_path=tmp_path / "k.json")
    priv, pub = TK.secp_generate()
    for cid in (1, 31337, 10, 137):
        with pytest.raises(TN.TestnetError) as e:
            eng.build_eip1559(priv, cid, 0, 10**9, 2 * 10**9, 21000, TK.evm_address(pub), 1)
        assert e.value.code == "MAINNET_BLOCKED"

