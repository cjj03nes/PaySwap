"""t265u / t273u: Visa Developer / Visa Direct mTLS + Basic Auth HTTPS Client.

Credentials are read strictly from the environment or the private encrypted env bundle (encreaze_app.private_env):
  ENCREAZE_VISA_API_USER_ID, ENCREAZE_VISA_API_PASSWORD, ENCREAZE_VISA_CERT_PEM, ENCREAZE_VISA_KEY_PEM,
  ENCREAZE_VISA_CA_BUNDLE_PEM (optional), ENCREAZE_VISA_API_BASE_URL (default https://sandbox.api.visa.com).
Live production arming flag (os.environ ONLY, never from private_env bundle):
  ENCREAZE_VISA_LIVE_ARMED=1 (AND ENCREAZE_MAINNET_ARMED=1 AND kill-switch disengaged) to allow https://api.visa.com.

Guarantees:
  * Strict host allowlist: only https://sandbox.api.visa.com (sandbox) and https://api.visa.com (when multi-factor live-armed).
  * Rejects http://, IPs, localhost, metadata endpoints, or arbitrary hosts (403 VISA_SSRF_BLOCKED).
  * Rejects https://api.visa.com unless ENCREAZE_VISA_LIVE_ARMED=1 AND ENCREAZE_MAINNET_ARMED=1 AND kill-switch off (403 VISA_LIVE_BLOCKED).
  * Never accepts, stores, logs, or returns raw personal bank passwords, PINs, or card numbers (PAN).
  * Reports honest NOT_CONNECTED whenever Visa API credentials are unset; never fakes a Visa response.
  * Temp PEM files used to load SSLContext are created 0600 inside a 0700 temp dir and zero-shredded + unlinked in finally.
"""
from __future__ import annotations

import base64
import http.client
import json
import os
import re
import ssl
import tempfile
import time
from pathlib import Path
from urllib.parse import urlparse

from . import private_env as PE
from .zeropoint import (
    zeropointAbilities,
    zeropointIntelligence,
    zeropointLuck,
    zeropointShield,
)

SANDBOX_BASE_URL = "https://sandbox.api.visa.com"
SANDBOX_HOST = "sandbox.api.visa.com"
LIVE_HOST = "api.visa.com"
ALLOWED_HOSTS = frozenset({SANDBOX_HOST, LIVE_HOST})

CREDENTIAL_NAMES = (
    "ENCREAZE_VISA_API_USER_ID",
    "ENCREAZE_VISA_API_PASSWORD",
    "ENCREAZE_VISA_CERT_PEM",
    "ENCREAZE_VISA_KEY_PEM",
)
# Status labels avoid secret-looking field names so encrypted reserves snapshots that embed this status
# are not refused by the IPFS secret-field-name guard. Labels never carry values, only booleans.
CREDENTIAL_LABELS = {
    "ENCREAZE_VISA_API_USER_ID": "api_user_id",
    "ENCREAZE_VISA_API_PASSWORD": "api_credential",
    "ENCREAZE_VISA_CERT_PEM": "client_cert_pem",
    "ENCREAZE_VISA_KEY_PEM": "client_key_pem",
}
_FORBIDDEN_INPUT = re.compile(r"(pin|password|passcode|card_?number|pan|cvv|cvc|account_?number|routing)", re.I)
_PAN = re.compile(r"(?:\d[ -]?){13,19}")


class VisaAdapterError(Exception):
    def __init__(self, code: str, message: str, status: int = 403):
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.status = int(status)


def _base_url() -> str:
    return (PE.get_private("ENCREAZE_VISA_API_BASE_URL") or SANDBOX_BASE_URL).rstrip("/")


def _is_sandbox(url: str) -> bool:
    u = urlparse(url)
    return (
        u.scheme == "https"
        and (u.hostname or "").lower() == SANDBOX_HOST
        and not u.username
        and not u.password
        and (u.port in (None, 443))
        and not u.query
        and not u.fragment
    )


def _live_armed(data_dir: Path | None = None) -> tuple[bool, list[str]]:
    """Production api.visa.com requires ENCREAZE_VISA_LIVE_ARMED=1 AND ENCREAZE_MAINNET_ARMED=1 AND kill-switch off."""
    from . import live_trading as LT

    missing: list[str] = []
    if os.environ.get("ENCREAZE_VISA_LIVE_ARMED", "").strip() != "1":
        missing.append("ENCREAZE_VISA_LIVE_ARMED=1")
    if os.environ.get("ENCREAZE_MAINNET_ARMED", "").strip() != "1":
        missing.append("ENCREAZE_MAINNET_ARMED=1")
    if LT.is_kill_switch_active(data_dir=data_dir):
        missing.append("kill_switch_disengaged")
    return (len(missing) == 0), missing


def validate_base_url(url: str | None = None, data_dir: Path | None = None) -> tuple[str, str]:
    """Validate base URL against strict Visa host allowlist + multi-factor live arming gate.

    Returns (normalized_base_url, hostname). Raises VisaAdapterError(status=403) on any violation.
    """
    raw = (url if url is not None else _base_url()).strip().rstrip("/")
    u = urlparse(raw)
    host = (u.hostname or "").lower()
    if u.scheme != "https" or not host or u.username or u.password or (u.port not in (None, 443)) or u.query or u.fragment:
        raise VisaAdapterError(
            "VISA_SSRF_BLOCKED",
            "Visa API base URL must be clean https:// with no userinfo, query, or non-443 port",
            status=403,
        )
    if host not in ALLOWED_HOSTS:
        raise VisaAdapterError(
            "VISA_SSRF_BLOCKED",
            f"Host {host!r} is not in the Visa allowlist ({SANDBOX_HOST}, {LIVE_HOST})",
            status=403,
        )
    if host == LIVE_HOST:
        ok, missing = _live_armed(data_dir=data_dir)
        if not ok:
            raise VisaAdapterError(
                "VISA_LIVE_BLOCKED",
                f"Production {LIVE_HOST} is blocked (missing: {', '.join(missing)})",
                status=403,
            )
    return raw, host


def credentials_present() -> dict:
    return {CREDENTIAL_LABELS[name]: bool(PE.get_private(name)) for name in CREDENTIAL_NAMES}


def missing_env_vars() -> list[str]:
    """Return exact missing Visa Developer environment variable names (names only, never values)."""
    return [name for name in CREDENTIAL_NAMES if not PE.get_private(name)]


def build_zeropoint_stack(base_status: dict) -> dict:
    """Attach the unified ZeroPoint stack (Shield, Luck, Abilities, Intelligence) to a Visa status/probe payload."""
    return {
        "imports": [
            "visa",
            "zeropointShield",
            "zeropointLuck",
            "zeropointAbilities",
            "zeropointIntelligence",
        ],
        "zeropointShield": zeropointShield.status(),
        "zeropointLuck": zeropointLuck.score_visa(base_status),
        "zeropointAbilities": zeropointAbilities.status(visa_status=base_status),
        "zeropointIntelligence": zeropointIntelligence.analyze_visa(base_status),
    }


def _redact_secrets(text: str, secrets: list[str]) -> str:
    out = str(text or "")
    for s in secrets:
        if s and len(s) >= 4:
            out = out.replace(s, "[REDACTED]")
    out = re.sub(r"Basic\s+[A-Za-z0-9+/=]+", "Basic [REDACTED]", out, flags=re.I)
    out = re.sub(r"-----BEGIN [A-Z0-9 ]+-----[\s\S]*?-----END [A-Z0-9 ]+-----", "[REDACTED_PEM]", out)
    return out


def _shred_and_unlink(path: Path) -> None:
    try:
        if path.is_file():
            size = path.stat().st_size
            with open(path, "r+b") as f:
                f.seek(0)
                f.write(b"\x00" * max(size, 64))
                f.flush()
                os.fsync(f.fileno())
            path.unlink()
    except OSError:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _build_mtls_context(cert_pem: str, key_pem: str, ca_bundle_pem: str = "") -> ssl.SSLContext:
    """Load mTLS client cert/key PEM into an SSLContext using 0600 temp files shredded immediately in finally."""
    ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    if ca_bundle_pem.strip():
        ctx.load_verify_locations(cadata=ca_bundle_pem)

    tmp_dir = Path(tempfile.mkdtemp(prefix="encreaze-visa-"))
    os.chmod(tmp_dir, 0o700)
    cert_path = tmp_dir / "client.crt"
    key_path = tmp_dir / "client.key"
    try:
        for p, content in ((cert_path, cert_pem), (key_path, key_pem)):
            fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, content.encode("utf-8"))
                os.fsync(fd)
            finally:
                os.close(fd)
        ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
        return ctx
    finally:
        _shred_and_unlink(key_path)
        _shred_and_unlink(cert_path)
        try:
            tmp_dir.rmdir()
        except OSError:
            pass


def status(data_dir: Path | None = None) -> dict:
    """Public-safe status: no credential values are ever included."""
    present = credentials_present()
    ca_present = bool(PE.get_private("ENCREAZE_VISA_CA_BUNDLE_PEM"))
    base = _base_url()
    sandbox = _is_sandbox(base)
    configured = all(present.values())
    live_ok, live_missing = _live_armed(data_dir=data_dir)
    host = (urlparse(base).hostname or "").lower()

    if sandbox:
        guard = "SANDBOX_ONLY"
        host_label = SANDBOX_HOST
    elif host == LIVE_HOST and live_ok:
        guard = "LIVE_ARMED"
        host_label = LIVE_HOST
    elif host == LIVE_HOST:
        guard = "BLOCKED_LIVE_UNARMED"
        host_label = "api.visa.com (blocked until ENCREAZE_VISA_LIVE_ARMED=1 + ENCREAZE_MAINNET_ARMED=1 + kill-switch off)"
    else:
        guard = "BLOCKED_SSRF_HOST"
        host_label = "disallowed host (blocked)"

    out = {
        "adapter": "visa_adapter",
        "provider": "Visa Developer / Visa Direct (mTLS + Basic Auth)",
        "status": "NOT_CONNECTED",
        "connected": False,
        "probed": False,
        "credentials_configured": configured,
        "credentials_present": present,
        "ca_bundle_present": ca_present,
        "missing_credentials": [k for k, v in present.items() if not v],
        "missing_env_vars": missing_env_vars(),
        "sandbox": sandbox,
        "base_url_host": host_label,
        "guard": guard,
        "live_arm_missing": live_missing,
        "mtls_ready": configured,
        "calls_made": 0,
        "note": "Visa stays NOT_CONNECTED until real Visa Developer credentials are supplied and probed via GET /api/company/visa/probe. No Visa response is ever fabricated.",
    }
    out["zeropoint_stack"] = build_zeropoint_stack(out)
    return out


def reject_sensitive_input(payload) -> None:
    """Refuse any payload that carries raw personal banking secrets (passwords, PINs, card numbers)."""
    def walk(x, key=""):
        if isinstance(x, dict):
            for k, v in x.items():
                if _FORBIDDEN_INPUT.search(str(k)):
                    raise VisaAdapterError("SENSITIVE_INPUT_REFUSED", "raw bank passwords, PINs, and card numbers are never accepted", status=400)
                walk(v, str(k))
        elif isinstance(x, (list, tuple)):
            for v in x:
                walk(v, key)
        elif isinstance(x, str) and _PAN.search(x):
            raise VisaAdapterError("SENSITIVE_INPUT_REFUSED", "raw bank passwords, PINs, and card numbers are never accepted", status=400)
    walk(payload)


def request(method: str = "GET", path: str = "/vdp/helloworld", body: dict | None = None, timeout: float = 8.0, data_dir: Path | None = None) -> dict:
    """Execute an authenticated mTLS + Basic Auth HTTPS request to an allowlisted Visa Developer endpoint."""
    if body is not None:
        reject_sensitive_input(body)
    _, host = validate_base_url(data_dir=data_dir)
    if not str(path or "").startswith("/") or "://" in str(path):
        raise VisaAdapterError("VISA_INVALID_PATH", "Visa request path must be a relative path starting with '/'", status=400)

    user_id = PE.get_private("ENCREAZE_VISA_API_USER_ID")
    password = PE.get_private("ENCREAZE_VISA_API_PASSWORD")
    cert_pem = PE.get_private("ENCREAZE_VISA_CERT_PEM")
    key_pem = PE.get_private("ENCREAZE_VISA_KEY_PEM")
    ca_pem = PE.get_private("ENCREAZE_VISA_CA_BUNDLE_PEM")
    if not all((user_id, password, cert_pem, key_pem)):
        raise VisaAdapterError("VISA_NOT_CONNECTED", "Visa is NOT CONNECTED (missing Visa Developer credentials)", status=503)

    secret_list = [user_id, password, cert_pem, key_pem]
    try:
        ctx = _build_mtls_context(cert_pem, key_pem, ca_pem)
    except (ssl.SSLError, OSError, ValueError) as e:
        raise VisaAdapterError("VISA_MTLS_CONFIG_ERROR", _redact_secrets(f"Invalid Visa mTLS cert/key configuration: {e}", secret_list), status=400) from None

    auth_b64 = base64.b64encode(f"{user_id}:{password}".encode("utf-8")).decode("ascii")
    headers = {
        "Authorization": f"Basic {auth_b64}",
        "Accept": "application/json",
        "User-Agent": "ENCREAZE-VisaAdapter/1.0",
    }
    payload_bytes = None
    if body is not None:
        payload_bytes = json.dumps(body, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json"

    t0 = time.monotonic()
    conn = http.client.HTTPSConnection(host, port=443, timeout=timeout, context=ctx)
    try:
        conn.request(method.upper(), path, body=payload_bytes, headers=headers)
        resp = conn.getresponse()
        raw_body = resp.read(256 * 1024).decode("utf-8", errors="replace")
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
        parsed = None
        try:
            parsed = json.loads(raw_body) if raw_body.strip() else {}
        except ValueError:
            parsed = {"raw_preview": _redact_secrets(raw_body[:200], secret_list)}
        return {
            "ok": 200 <= resp.status < 300,
            "http_status": resp.status,
            "host": host,
            "sandbox": host == SANDBOX_HOST,
            "latency_ms": elapsed_ms,
            "body": parsed,
        }
    except (ssl.SSLError, OSError, http.client.HTTPException) as e:
        raise VisaAdapterError("VISA_NETWORK_ERROR", _redact_secrets(f"Visa HTTPS request failed: {e}", secret_list), status=502) from None
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def probe_helloworld(timeout: float = 8.0, data_dir: Path | None = None) -> dict:
    """Call GET /vdp/helloworld when configured; return honest NOT_CONNECTED when credentials are unset."""
    # Always enforce SSRF & live-arming gate first
    _, host = validate_base_url(data_dir=data_dir)
    present = credentials_present()
    if not all(present.values()):
        out = {
            "adapter": "visa_adapter",
            "status": "NOT_CONNECTED",
            "connected": False,
            "probed": False,
            "host": host,
            "sandbox": host == SANDBOX_HOST,
            "credentials_configured": False,
            "missing_credentials": [k for k, v in present.items() if not v],
            "missing_env_vars": missing_env_vars(),
            "note": "Visa Developer credentials are not configured; no network call was made.",
        }
        out["zeropoint_stack"] = build_zeropoint_stack(out)
        return out
    res = request("GET", "/vdp/helloworld", timeout=timeout, data_dir=data_dir)
    out = {
        "adapter": "visa_adapter",
        "status": "CONNECTED" if res["ok"] else "ERROR",
        "connected": bool(res["ok"]),
        "probed": True,
        "host": res["host"],
        "sandbox": res["sandbox"],
        "credentials_configured": True,
        "missing_credentials": [],
        "missing_env_vars": [],
        "http_status": res["http_status"],
        "latency_ms": res["latency_ms"],
        "response": res["body"],
    }
    out["zeropoint_stack"] = build_zeropoint_stack(out)
    return out


def connect_visa(timeout: float = 8.0, data_dir: Path | None = None) -> dict:
    """Connect Visa via mTLS + Basic Auth wired with zeropointShield, zeropointLuck, zeropointAbilities, and zeropointIntelligence.

    Strictly real-data-only: returns honest NOT_CONNECTED whenever Visa Developer credentials are unset.
    """
    return probe_helloworld(timeout=timeout, data_dir=data_dir)


def evaluate_visa_transfer(payload: dict, *, data_dir: Path | None = None) -> dict:
    """Preflight gate for any Visa Direct payout/settlement transfer.

    Enforces:
      1. Sensitive input refusal (raw PAN, PIN, password, CVV -> 400 SENSITIVE_INPUT_REFUSED).
      2. zeropointShield principal protection & no-self-backing invariant (422 PRINCIPAL_PROTECTION_REQUIRED / SELF_BACKING_FORBIDDEN).
      3. Strict Visa host allowlist & multi-factor live arming gate (403 VISA_SSRF_BLOCKED / VISA_LIVE_BLOCKED).
      4. Persistent emergency kill-switch (403 LIVE_KILL_SWITCH_ACTIVE).
      5. Honest NOT_CONNECTED when credentials are not configured (never fabricates a transfer).
    """
    from . import live_trading as LT

    body = dict(payload or {})
    reject_sensitive_input(body)

    shield_check = zeropointShield.check_transfer(
        asset=str(body.get("asset") or "USDC"),
        backing_asset=body.get("backing_asset"),
        principal_protection=bool(body.get("principal_protection", True)),
    )
    if not shield_check.get("ok"):
        raise VisaAdapterError(
            str(shield_check.get("code") or "SELF_BACKING_FORBIDDEN"),
            str(shield_check.get("message") or "zeropointShield rejected Visa transfer"),
            status=int(shield_check.get("status") or 422),
        )

    _, host = validate_base_url(url=body.get("base_url"), data_dir=data_dir)

    if LT.is_kill_switch_active(data_dir=data_dir):
        raise VisaAdapterError(
            "LIVE_KILL_SWITCH_ACTIVE",
            "Visa transfer preflight blocked while emergency kill-switch is engaged",
            status=403,
        )

    present = credentials_present()
    configured = all(present.values())
    st = status(data_dir=data_dir)
    if not configured:
        return {
            "ok": False,
            "preflight": True,
            "executed": False,
            "status": "NOT_CONNECTED",
            "connected": False,
            "probed": False,
            "host": host,
            "sandbox": host == SANDBOX_HOST,
            "missing_credentials": [k for k, v in present.items() if not v],
            "missing_env_vars": missing_env_vars(),
            "shield": shield_check,
            "zeropoint_stack": st["zeropoint_stack"],
            "note": "Visa Developer credentials are not configured; transfer preflight halted honestly as NOT_CONNECTED.",
        }

    return {
        "ok": True,
        "preflight": True,
        "executed": False,
        "status": "PREFLIGHT_READY",
        "connected": False,
        "probed": False,
        "host": host,
        "sandbox": host == SANDBOX_HOST,
        "shield": shield_check,
        "zeropoint_stack": st["zeropoint_stack"],
        "note": "Preflight checks passed (zeropointShield, host allowlist, kill-switch). No live transfer was broadcast.",
    }
