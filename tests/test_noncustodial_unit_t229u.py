"""t229u: direct unit checks of the noncustodial helpers (t228u) and the reserved-address module. Public test vectors only; no real key."""
import pytest

from encreaze_app import noncustodial as NC
from encreaze_app import reserved

SOL = "HAgk14JpMQLgt6rVgv7cBQFJWFto5Dqxi472uT3DKpqk"           # public address of the published "abandon ... about" test vector (holds no funds)
ETH = "0x9858EfFD232B4033E47d90003D41EC34EcaEda94"


def test_base58_and_crc_and_formats():
    assert NC.b58encode(NC.b58decode(SOL)) == SOL and len(NC.solana_pub(SOL)) == 32 and NC.solana_pub("not-an-address") is None
    assert NC.b58decode("0OIl") is None and NC.b58decode("") is None
    assert NC.crc16xmodem(b"123456789") == 0x31C3                                   # standard CRC16-XModem check value
    assert NC.valid_address("solana", SOL) and NC.valid_address("evm", ETH) and not NC.valid_address("evm", "0x" + "1" * 64)
    assert NC.norm(ETH) == NC.norm(ETH.lower())


def test_ed25519_verify_rfc8032_vector_1():
    pub = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
    sig = bytes.fromhex("e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b")
    assert NC.ed25519_verify(pub, b"", sig) and not NC.ed25519_verify(pub, b"x", sig)


def test_find_and_refuse_secrets_never_echo_the_value():
    assert NC.find_secret({"private_key": "anything"}) and NC.find_secret({"k": "ab" * 32})
    assert not NC.find_secret({"addresses": {"chain:solana": SOL}})
    with pytest.raises(NC.NCError) as e:
        NC.refuse_secrets({"seed": "ab" * 32})
    assert e.value.code == "SECRET_REFUSED" and "ab" * 32 not in str(e.value.message)


def test_registry_helpers_on_a_temp_dir(tmp_path):
    reg = NC.PublicWalletRegistry(tmp_path, chain_check=lambda a: None)
    assert reg.public("nobody") is None and not reg.issued()
    assert not reg.issued_contains(SOL) and not reg.all_addresses()
    c = reg.challenge("acct-1")
    assert "acct-1" in NC.challenge_message("acct-1", c["nonce"]) and len(NC.PublicWalletRegistry.specs()) == 98
    with pytest.raises(NC.NCError):
        reg.register("acct-1", {"addresses": {}, "private_key": "x"})


def test_reserved_addresses_cover_owner_and_desk():
    r = reserved.reserved_addresses()
    assert reserved.norm(reserved.OWNER_ADDRESS) in r and reserved.norm(reserved.DESK_ADDRESS) in r and len(r) >= 2
    assert isinstance(reserved.project_addresses(), (set, dict, list, tuple))
