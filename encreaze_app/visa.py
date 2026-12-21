"""t274u: Public Visa Developer mTLS bridge wired with the ZeroPoint suite.

Supports:
    from encreaze_app import (
        visa,
        zeropointShield,
        zeropointLuck,
        zeropointAbilities,
        zeropointIntelligence,
    )

Real-data-only & fail-closed:
  * Reports honest NOT_CONNECTED when Visa Developer mTLS credentials are unset.
  * Never fabricates a Visa connection, token, balance, or payment response.
  * Production https://api.visa.com stays blocked (403 VISA_LIVE_BLOCKED) unless
    ENCREAZE_VISA_LIVE_ARMED=1 + ENCREAZE_MAINNET_ARMED=1 + kill-switch disengaged.
"""
from __future__ import annotations

from .visa_adapter import (
    ALLOWED_HOSTS,
    CREDENTIAL_LABELS,
    CREDENTIAL_NAMES,
    LIVE_HOST,
    SANDBOX_BASE_URL,
    SANDBOX_HOST,
    VisaAdapterError,
    build_zeropoint_stack,
    connect_visa,
    credentials_present,
    evaluate_visa_transfer,
    missing_env_vars,
    probe_helloworld,
    reject_sensitive_input,
    request,
    status,
    validate_base_url,
)
from .zeropoint import (
    zeropointAbilities,
    zeropointIntelligence,
    zeropointLuck,
    zeropointShield,
)

__all__ = [
    "ALLOWED_HOSTS",
    "CREDENTIAL_LABELS",
    "CREDENTIAL_NAMES",
    "LIVE_HOST",
    "SANDBOX_BASE_URL",
    "SANDBOX_HOST",
    "VisaAdapterError",
    "build_zeropoint_stack",
    "connect_visa",
    "credentials_present",
    "evaluate_visa_transfer",
    "missing_env_vars",
    "probe_helloworld",
    "reject_sensitive_input",
    "request",
    "status",
    "validate_base_url",
    "zeropointAbilities",
    "zeropointIntelligence",
    "zeropointLuck",
    "zeropointShield",
]
