"""t265u: private encrypted env bundle (AES-256-GCM) + Visa sandbox adapter status."""
from __future__ import annotations

import base64
import json
import os

import pytest

from encreaze_app import config as C
from encreaze_app import private_env as PE
from encreaze_app import visa_adapter as VISA

KEY = base64.urlsafe_b64encode(bytes(range(32))).decode()
KEY_HEX = bytes(range(32)).hex()
VISA_VARS = ("ENCREAZE_VISA_API_USER_ID", "ENCREAZE_VISA_API_PASSWORD", "ENCREAZE_VISA_CERT_PEM", "ENCREAZE_VISA_KEY_PEM",
             "ENCREAZE_VISA_API_BASE_URL", "ENCREAZE_VISA_ARMED", "ENCREAZE_PRIVATE_ENV_ENC", "ENCREAZE_ENV_MASTER_KEY")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in VISA_VARS:
        monkeypatch.delenv(k, raising=False)


def test_private_env_roundtrip_base64_and_hex_keys():
    payload = {"ENCREAZE_OWNER_EMAIL": "bundle-owner@encreaze.example", "ENCREAZE_TREASURY_BTC_ADDRESS": "bc1qxfhtswpwmg45cs0e03dc8frvwepnjfm5nh8de4"}
    tok = PE.encrypt_private_env(payload, KEY)
    assert PE.decrypt_private_env(tok, KEY) == payload
    assert PE.decrypt_private_env(tok, KEY_HEX) == payload
    env = json.loads(base64.urlsafe_b64decode(tok + "=" * (-len(tok) % 4)))
    assert env["v"] == 1 and env["alg"] == "AES-256-GCM" and env["nonce"] and env["ct"]
    assert "bundle-owner" not in tok


def test_private_env_fresh_nonce_each_encryption():
    p = {"ENCREAZE_OWNER_EMAIL": "a@encreaze.example"}
    assert PE.encrypt_private_env(p, KEY) != PE.encrypt_private_env(p, KEY)


def test_private_env_tamper_and_wrong_key_rejected():
    tok = PE.encrypt_private_env({"ENCREAZE_OWNER_EMAIL": "a@encreaze.example"}, KEY)
    env = json.loads(base64.urlsafe_b64decode(tok + "=" * (-len(tok) % 4)))
    ct = bytearray(base64.urlsafe_b64decode(env["ct"] + "=" * (-len(env["ct"]) % 4)))
    ct[0] ^= 0x01
    env["ct"] = base64.urlsafe_b64encode(bytes(ct)).decode().rstrip("=")
    bad = base64.urlsafe_b64encode(json.dumps(env).encode()).decode().rstrip("=")
    with pytest.raises(PE.PrivateEnvError):
        PE.decrypt_private_env(bad, KEY)
    with pytest.raises(PE.PrivateEnvError):
        PE.decrypt_private_env(tok, base64.urlsafe_b64encode(bytes(range(1, 33))).decode())
    with pytest.raises(PE.PrivateEnvError):
        PE.decrypt_private_env("not-a-bundle", KEY)


def test_private_env_rejects_non_whitelisted_names():
    with pytest.raises(PE.PrivateEnvError):
        PE.encrypt_private_env({"STELLAR_MAINNET_ARMED": "1"}, KEY)


def test_config_resolves_from_bundle_and_individual_env_overrides(monkeypatch):
    tok = PE.encrypt_private_env({"ENCREAZE_OWNER_EMAIL": "Bundle-Owner@encreaze.example",
                                  "ENCREAZE_TREASURY_SOL_ADDRESS": "AyeRctPU7GBSgLbVtpUormHBoUGvSbpMtNMR6h8V8Cs1"}, KEY)
    for k in ("ENCREAZE_OWNER_EMAIL", "ENCREAZE_TREASURY_SOL_ADDRESS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ENCREAZE_PRIVATE_ENV_ENC", tok)
    monkeypatch.setenv("ENCREAZE_ENV_MASTER_KEY", KEY)
    assert C.owner_email() == "bundle-owner@encreaze.example"
    assert C.RECEIVE_ADDRESS == "AyeRctPU7GBSgLbVtpUormHBoUGvSbpMtNMR6h8V8Cs1"
    monkeypatch.setenv("ENCREAZE_OWNER_EMAIL", "direct@encreaze.example")
    assert C.OWNER_EMAIL == "direct@encreaze.example"


def test_config_defaults_when_unset_and_bundle_fails_closed(monkeypatch):
    for k in ("ENCREAZE_OWNER_EMAIL", "ENCREAZE_TREASURY_SOL_ADDRESS", "ENCREAZE_TREASURY_USDC_ADDRESS", "ENCREAZE_TREASURY_BTC_ADDRESS"):
        monkeypatch.delenv(k, raising=False)
    assert C.owner_email() == "owner@encreaze.example"
    assert C.treasury_sol_address() == "" and C.treasury_usdc_address() == "" and C.treasury_btc_address() == ""
    tok = PE.encrypt_private_env({"ENCREAZE_OWNER_EMAIL": "x@encreaze.example"}, KEY)
    monkeypatch.setenv("ENCREAZE_PRIVATE_ENV_ENC", tok)
    monkeypatch.setenv("ENCREAZE_ENV_MASTER_KEY", base64.urlsafe_b64encode(b"\xff" * 32).decode())
    assert C.owner_email() == "owner@encreaze.example"
    st = PE.private_env_status()
    assert st["configured"] is True and st["status"] == "decrypt_failed" and st["names_loaded"] == 0
    assert tok not in json.dumps(st)


def test_visa_not_connected_by_default():
    st = VISA.status()
    assert st["status"] == "NOT_CONNECTED" and st["connected"] is False
    assert st["credentials_configured"] is False and st["sandbox"] is True and st["guard"] == "SANDBOX_ONLY"
    assert st["base_url_host"] == "sandbox.api.visa.com" and st["calls_made"] == 0
    with pytest.raises(VISA.VisaAdapterError) as e:
        VISA.request("GET", "/anything")
    assert e.value.code == "VISA_NOT_CONNECTED"


def test_visa_sandbox_only_guard(monkeypatch):
    monkeypatch.delenv("ENCREAZE_VISA_LIVE_ARMED", raising=False)
    monkeypatch.delenv("ENCREAZE_MAINNET_ARMED", raising=False)
    monkeypatch.setenv("ENCREAZE_VISA_API_BASE_URL", "https://api.visa.com")
    st = VISA.status()
    assert st["sandbox"] is False and st["guard"] == "BLOCKED_LIVE_UNARMED" and st["status"] == "NOT_CONNECTED"
    with pytest.raises(VISA.VisaAdapterError) as e:
        VISA.request()
    assert e.value.code == "VISA_LIVE_BLOCKED" and e.value.status == 403
    monkeypatch.setenv("ENCREAZE_VISA_LIVE_ARMED", "1")
    monkeypatch.setenv("ENCREAZE_MAINNET_ARMED", "1")
    assert VISA.status()["guard"] == "LIVE_ARMED" and VISA.status()["connected"] is False


def test_visa_status_never_leaks_secret_values(monkeypatch):
    secrets_ = {"ENCREAZE_VISA_API_USER_ID": "visa-user-SECRETID-123", "ENCREAZE_VISA_API_PASSWORD": "visa-pw-SECRETPW-456",
                "ENCREAZE_VISA_CERT_PEM": "-----BEGIN CERTIFICATE-----SECRETCERT", "ENCREAZE_VISA_KEY_PEM": "-----BEGIN KEY-----SECRETKEY"}
    for k, v in secrets_.items():
        monkeypatch.setenv(k, v)
    st = VISA.status()
    blob = json.dumps(st)
    assert st["credentials_configured"] is True and st["status"] == "NOT_CONNECTED"
    for v in secrets_.values():
        assert v not in blob


def test_visa_refuses_raw_banking_secrets():
    for bad in ({"pin": "1234"}, {"card_number": "x"}, {"note": "4111 1111 1111 1111"}, {"nested": [{"bank_password": "x"}]}):
        with pytest.raises(VISA.VisaAdapterError) as e:
            VISA.reject_sensitive_input(bad)
        assert e.value.code == "SENSITIVE_INPUT_REFUSED"
    VISA.reject_sensitive_input({"amount": "10.00", "reference": "paper"})


def test_visa_credentials_from_private_bundle(monkeypatch):
    tok = PE.encrypt_private_env({k: "bundled-" + k for k in VISA.CREDENTIAL_NAMES}, KEY)
    monkeypatch.setenv("ENCREAZE_PRIVATE_ENV_ENC", tok)
    monkeypatch.setenv("ENCREAZE_ENV_MASTER_KEY", KEY)
    st = VISA.status()
    assert st["credentials_configured"] is True and "bundled-" not in json.dumps(st)
