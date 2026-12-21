"""DeFi PAPER ledger: an append-only, hash-chained JSONL (reuses pbot.ledger.Ledger). Positions are derived by replaying events.

Nothing recorded here moves funds. Every event stores the simulation evidence that justified it.
"""
from __future__ import annotations

import itertools
from datetime import datetime, timezone

from ..ledger import Ledger
from . import config as C
from .guardrails import Action, Decision, Policy, check, utc_day


class Book:
    def __init__(self, path=None, policy: Policy | None = None):
        self.ledger = Ledger(path or C.LEDGER_PATH)
        self.policy = policy or Policy.load()

    # ---- derived state ---------------------------------------------------------------------------------------------------
    def events(self) -> list[dict]:
        return self.ledger.records()

    def next_id(self, prefix: str) -> str:
        n = sum(1 for e in self.events() if e.get("id", "").startswith(prefix)) + 1
        return f"{prefix}{n:04d}"

    def spent_today_usd(self, day: str | None = None) -> float:
        day = day or utc_day()
        tot = 0.0
        for e in self.events():
            if e["event"] in ("defi_swap", "defi_supply", "defi_borrow", "defi_stake", "defi_rebalance_move", "defi_pr_deposit") and e["ts"][:10] == day \
                    and e.get("status") in ("recorded", "pending_approval", "approved"):
                tot += float(e.get("usd", 0))
        return tot

    def approvals(self) -> set[str]:
        return {e["target"] for e in self.events() if e["event"] == "defi_approval"}

    def positions(self) -> list[dict]:
        """Open positions after replaying open/close/move events. Pending-approval opens are shown but flagged."""
        open_: dict[str, dict] = {}
        approved = self.approvals()
        for e in self.events():
            ev = e["event"]
            if ev in ("defi_supply", "defi_borrow", "defi_stake") and e.get("status") in ("recorded", "pending_approval", "approved"):
                p = dict(e)
                p["approved"] = e.get("status") == "recorded" or e["id"] in approved
                open_[e["id"]] = p
            elif ev == "defi_close":
                open_.pop(e["target"], None)
            elif ev == "defi_rebalance_move":
                open_.pop(e["from_position"], None)
                n = dict(e["new_position"])
                n["id"] = e["id"]
                n["ts"] = e["ts"]
                n["approved"] = e.get("status") == "recorded" or e["id"] in approved
                n["event"] = "defi_stake"
                n["moved_from"] = e["from_position"]
                open_[e["id"]] = n
        return list(open_.values())

    def get_position(self, pid: str) -> dict | None:
        return next((p for p in self.positions() if p["id"] == pid), None)

    # ---- guarded recording -------------------------------------------------------------------------------------------------
    def decide(self, action: Action) -> Decision:
        return check(self.policy, action, self.spent_today_usd())

    def record(self, event: str, id_prefix: str, action: Action, **fields) -> dict:
        """Run the guardrails and append. Raises ValueError (nothing written) when the policy refuses."""
        d = self.decide(action)
        if not d.ok:
            raise ValueError("guardrails refused: " + "; ".join(d.reasons))
        status = "pending_approval" if d.needs_approval else "recorded"
        return self.ledger.append(event, id=self.next_id(id_prefix), status=status, usd=round(action.usd, 2), chain=action.chain,
                                  protocol=action.protocol, tokens=action.tokens, sim_kind=action.sim_kind, **fields)

    def approve(self, target: str) -> dict:
        ev = next((e for e in self.events() if e.get("id") == target), None)
        if not ev:
            raise ValueError(f"no such paper action {target}")
        if ev.get("status") != "pending_approval":
            raise ValueError(f"{target} is not pending approval (status={ev.get('status')})")
        if target in self.approvals():
            raise ValueError(f"{target} is already approved")
        return self.ledger.append("defi_approval", target=target, note="paper approval only: nothing was executed")

    def close(self, pid: str, mark: dict | None = None) -> dict:
        if not self.get_position(pid):
            raise ValueError(f"no open paper position {pid}")
        return self.ledger.append("defi_close", target=pid, mark=mark or {})

    def log_proposal(self, **fields) -> dict:
        return self.ledger.append("defi_rebalance_proposal", id=self.next_id("RP"), **fields)

    def proposals(self) -> list[dict]:
        return [e for e in self.events() if e["event"] == "defi_rebalance_proposal"]


def accrued_usd(pos: dict, now: datetime | None = None) -> float:
    """Interest accrued since the position opened at the APY it was opened at (continuous compounding)."""
    import math
    now = now or datetime.now(timezone.utc)
    t0 = datetime.fromisoformat(pos["ts"])
    yrs = max(0.0, (now - t0).total_seconds()) / C.SECONDS_PER_YEAR
    apy = float(pos.get("apy_pct", 0)) / 100
    base = float(pos.get("usd", 0))
    return base * (math.exp(math.log1p(apy) * yrs) - 1) if apy > -1 else 0.0
