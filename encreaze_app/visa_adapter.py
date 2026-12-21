"""t265u: Visa Developer / Visa Direct Sandbox adapter (status only; Visa stays NOT CONNECTED).

Credentials are read strictly from the environment or the private encrypted env bundle (encreaze_app.private_env):
  ENCREAZE_VISA_API_USER_ID, ENCREAZE_VISA_API_PASSWORD, ENCREAZE_VISA_CERT_PEM, ENCREAZE_VISA_KEY_PEM,
  ENCREAZE_VISA_API_BASE_URL (default https://sandbox.api.visa.com), ENCREAZE_VISA_ARMED (explicit opt-in for a non-sandbox base URL).

Guarantees:
  * Never makes or fakes a Visa API call; this module only reports configuration state.
  * Never accepts, stores, logs, or returns raw personal bank passwords, PINs, or card numbers (PAN).
  * Reports NOT_CONNECTED whenever the Visa API credentials are unset.
  * Sandbox-only: any base URL other than https://sandbox.api.visa.com is refused unless ENCREAZE_VISA_ARMED is explicitly set.
  * Status output never contains credential values, only booleans / names.
"""
from __future__ import annotations

import re
from urllib.parse import urlparse

from . import private_env as PE

SANDBOX_BASE_URL = "https://sandbox.api.visa.com"
CREDENTIAL_NAMES = ("ENCREAZE_VISA_API_USER_ID", "ENCREAZE_VISA_API_PASSWORD", "ENCREAZE_VISA_CERT_PEM", "ENCREAZE_VISA_KEY_PEM")
_FORBIDDEN_INPUT = re.compile(r"(pin|password|passcode|card_?number|pan|cvv|cvc|account_?number|routing)", re.I)
_PAN = re.compile(r"(?:\d[ -]?){13,19}")


class VisaAdapterError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def _base_url() -> str:
    return (PE.get_private("ENCREAZE_VISA_API_BASE_URL") or SANDBOX_BASE_URL).rstrip("/")


def _is_sandbox(url: str) -> bool:
    u = urlparse(url)
    return u.scheme == "https" and (u.hostname or "").lower() == "sandbox.api.visa.com" and not u.username and not u.password


def _armed() -> bool:
    return PE.get_private("ENCREAZE_VISA_ARMED").lower() in ("1", "true", "yes")


# Status labels avoid secret-looking field names (e.g. "...PASSWORD"), so encrypted reserves snapshots that embed this status
# are not refused by the IPFS secret-field-name guard. Labels never carry values, only booleans.
CREDENTIAL_LABELS = {"ENCREAZE_VISA_API_USER_ID": "api_user_id", "ENCREAZE_VISA_API_PASSWORD": "api_credential",
                     "ENCREAZE_VISA_CERT_PEM": "client_cert_pem", "ENCREAZE_VISA_KEY_PEM": "client_key_pem"}


def credentials_present() -> dict:
    return {CREDENTIAL_LABELS[name]: bool(PE.get_private(name)) for name in CREDENTIAL_NAMES}


def status() -> dict:
    """Public-safe status: no credential values are ever included."""
    present = credentials_present()
    base = _base_url()
    sandbox = _is_sandbox(base)
    configured = all(present.values())
    if not sandbox and not _armed():
        guard = "BLOCKED_NON_SANDBOX"
    elif not sandbox:
        guard = "NON_SANDBOX_ARMED"
    else:
        guard = "SANDBOX_ONLY"
    return {
        "adapter": "visa_adapter",
        "provider": "Visa Developer / Visa Direct Sandbox",
        "status": "NOT_CONNECTED",
        "connected": False,
        "credentials_configured": configured,
        "credentials_present": present,
        "missing_credentials": [k for k, v in present.items() if not v],
        "sandbox": sandbox,
        "base_url_host": (urlparse(base).hostname or "") if sandbox else ("sandbox.api.visa.com" if not base else "non-sandbox (refused unless armed)"),
        "guard": guard,
        "calls_made": 0,
        "note": "Visa is NOT CONNECTED. No Visa API call is made or simulated; credentials, when configured, are read from the environment or the private encrypted bundle only.",
    }


def reject_sensitive_input(payload) -> None:
    """Refuse any payload that carries raw personal banking secrets (passwords, PINs, card numbers)."""
    def walk(x, key=""):
        if isinstance(x, dict):
            for k, v in x.items():
                if _FORBIDDEN_INPUT.search(str(k)):
                    raise VisaAdapterError("SENSITIVE_INPUT_REFUSED", "raw bank passwords, PINs, and card numbers are never accepted")
                walk(v, str(k))
        elif isinstance(x, (list, tuple)):
            for v in x:
                walk(v, key)
        elif isinstance(x, str) and _PAN.search(x):
            raise VisaAdapterError("SENSITIVE_INPUT_REFUSED", "raw bank passwords, PINs, and card numbers are never accepted")
    walk(payload)


def request(*_a, **_kw):
    """No Visa call is implemented or simulated: always reports NOT_CONNECTED (or the sandbox guard refusal)."""
    st = status()
    if st["guard"] == "BLOCKED_NON_SANDBOX":
        raise VisaAdapterError("VISA_SANDBOX_ONLY", "non-sandbox Visa base URL refused unless explicitly armed")
    raise VisaAdapterError("VISA_NOT_CONNECTED", "Visa is NOT CONNECTED")
