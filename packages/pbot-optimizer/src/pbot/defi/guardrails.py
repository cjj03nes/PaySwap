"""Wallet & policy guardrails for the PAPER DeFi venue.

Enforced for EVERY action before it can be recorded:
  * per-trade max (USD) and daily max (USD, UTC day, counted from the ledger)
  * allow-lists of chains, tokens and protocols
  * the action must have been simulated successfully first (tx simulation, or a live state re-check when no tx can be simulated)
  * price-impact ceiling and (for borrows) a minimum simulated health factor
  * above `approval_over_usd` the action is recorded as 'pending_approval' and only counts after an explicit `approve`
There is NO private key, signer, wallet connection or broadcast path anywhere in this package: real execution is impossible by construction
(a test scans the source for signing / sending primitives).
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import LIVE, MODE
from . import config as C


class GuardrailViolation(RuntimeError):
    pass


@dataclass
class Policy:
    per_trade_max_usd: float
    daily_max_usd: float
    approval_over_usd: float
    max_price_impact_pct: float
    min_health_factor: float
    require_simulation: bool
    allowed_chains: frozenset
    allowed_tokens: frozenset
    allowed_protocols: frozenset

    @classmethod
    def load(cls, path: Path | None = None) -> "Policy":
        d = dict(C.DEFAULT_POLICY)
        p = Path(path) if path else C.POLICY_PATH
        if p.exists():
            d.update(json.loads(p.read_text()))
        if not d.get("require_simulation", True):
            raise GuardrailViolation("require_simulation cannot be turned off")
        return cls(float(d["per_trade_max_usd"]), float(d["daily_max_usd"]), float(d["approval_over_usd"]), float(d["max_price_impact_pct"]),
                   float(d["min_health_factor"]), True, frozenset(x.lower() for x in d["allowed_chains"]),
                   frozenset(x.upper() for x in d["allowed_tokens"]), frozenset(x.lower() for x in d["allowed_protocols"]))

    def describe(self) -> dict:
        return {"mode": MODE, "live": LIVE, "per_trade_max_usd": self.per_trade_max_usd, "daily_max_usd": self.daily_max_usd,
                "approval_over_usd": self.approval_over_usd, "max_price_impact_pct": self.max_price_impact_pct,
                "min_health_factor": self.min_health_factor, "require_simulation": True, "allowed_chains": sorted(self.allowed_chains),
                "allowed_tokens": sorted(self.allowed_tokens), "allowed_protocols": sorted(self.allowed_protocols),
                "signing": "none: the package has no key, signer or broadcast code", "key_material": "never loaded"}


@dataclass
class Action:
    """What a paper action looks like to the guardrails. usd = notional of the action."""
    kind: str                       # swap | supply | borrow | stake | rebalance | close
    usd: float
    chain: str
    protocol: str
    tokens: list[str]
    simulated: bool = False
    sim_ok: bool = False
    sim_kind: str = ""              # tx_simulation | state_recheck
    price_impact_pct: float | None = None
    health_factor: float | None = None


@dataclass
class Decision:
    ok: bool
    needs_approval: bool = False
    reasons: list[str] = field(default_factory=list)
    spent_today_usd: float = 0.0


def utc_day(ts: str | None = None) -> str:
    return (ts or datetime.now(timezone.utc).isoformat())[:10]


def check(policy: Policy, a: Action, spent_today_usd: float = 0.0) -> Decision:
    if LIVE or MODE != "PAPER":
        raise GuardrailViolation("package is PAPER-only")
    r: list[str] = []
    if a.chain.lower() not in policy.allowed_chains:
        r.append(f"chain {a.chain} is not allow-listed")
    for t in a.tokens:
        if t.upper() not in policy.allowed_tokens:
            r.append(f"token {t} is not allow-listed")
    if a.protocol.lower() not in policy.allowed_protocols:
        r.append(f"protocol {a.protocol} is not allow-listed")
    if a.usd > policy.per_trade_max_usd:
        r.append(f"${a.usd:,.2f} exceeds the per-trade max ${policy.per_trade_max_usd:,.2f}")
    if spent_today_usd + a.usd > policy.daily_max_usd:
        r.append(f"${spent_today_usd:,.2f} already used today + ${a.usd:,.2f} exceeds the daily max ${policy.daily_max_usd:,.2f}")
    if not (a.simulated and a.sim_ok):
        r.append("action was not (successfully) simulated first: refusing to record")
    if a.kind in ("swap", "stake") and a.price_impact_pct is None:
        r.append("price impact is unknown: refusing (fail closed)")
    if a.price_impact_pct is not None and a.price_impact_pct > policy.max_price_impact_pct:
        r.append(f"price impact {a.price_impact_pct:.3f}% exceeds the {policy.max_price_impact_pct}% ceiling")
    if a.health_factor is not None and a.health_factor < policy.min_health_factor:
        r.append(f"simulated health factor {a.health_factor:.2f} is below the minimum {policy.min_health_factor}")
    return Decision(not r, needs_approval=(not r and a.usd > policy.approval_over_usd), reasons=r, spent_today_usd=spent_today_usd)
