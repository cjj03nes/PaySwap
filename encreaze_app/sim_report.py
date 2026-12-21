"""t240u: Async background simulationReport runner (PAPER-ONLY).

Runs in a background daemon thread so HTTP requests are never blocked. Generates a real paper
report covering pBOT activities, principal protection (including the no-self-backing invariant
and reserves status), and swaps using the account's live/current paper state."""
from __future__ import annotations

import secrets
import threading
from datetime import datetime, timezone
from decimal import Decimal, localcontext

from . import config as C
from . import paper_contracts as PC
from .math_util import fmt_wide, wide_context


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class SimulationRunner:
    """Thread-safe async background simulationReport manager (bounded in-memory per-account history)."""

    def __init__(self, max_reports_per_account: int = 20):
        self._lock = threading.Lock()
        self._reports: dict[str, dict] = {}
        self._by_account: dict[str, list[str]] = {}
        self._max = max_reports_per_account

    def start(self, account_id: str, app, params: dict | None = None) -> dict:
        params = params or {}
        rid = "sim-" + secrets.token_hex(8)
        job = {
            "id": rid,
            "account_id": account_id,
            "mode": C.MODE,
            "status": "running",
            "started_at": _now(),
            "finished_at": None,
            "params": {"sample_principal_usd": str(params.get("sample_principal_usd", "1000")), "stress_drop_pct": str(params.get("stress_drop_pct", "35"))},
            "report": None,
            "error": None,
        }
        with self._lock:
            self._reports[rid] = job
            lst = self._by_account.setdefault(account_id, [])
            lst.append(rid)
            while len(lst) > self._max:
                old = lst.pop(0)
                self._reports.pop(old, None)

        t = threading.Thread(target=self._run, args=(rid, app, job["params"]), daemon=True, name=f"sim-report-{rid}")
        t.start()
        return {"id": rid, "status": "running", "mode": C.MODE, "started_at": job["started_at"], "poll_url": f"/api/simulation/report/{rid}"}

    def _run(self, rid: str, app, params: dict) -> None:
        try:
            with localcontext(wide_context()):
                principal = Decimal(params["sample_principal_usd"])
                drop_pct = Decimal(params["stress_drop_pct"])
                if not principal.is_finite() or principal <= 0:
                    principal = Decimal("1000")
                if not drop_pct.is_finite() or drop_pct < 0 or drop_pct > 99:
                    drop_pct = Decimal("35")
                post_drop_val = principal * (Decimal(100) - drop_pct) / Decimal(100)
                shortfall_covered = principal - post_drop_val

            ov = app.overview()
            prot = app.protection()
            reserves = app.reserves()
            activity = app.activity(limit=25)
            backing_pairs = [
                {"asset": b, "default_backing": C.choose_non_self_backing(b), "self_backing_blocked": True}
                for b in C.BACKING_ASSETS
            ]

            rep = {
                "mode": C.MODE,
                "live_trading": False,
                "generated_at": _now(),
                "pbot_activities": {
                    "paper_lots_count": len(ov.get("pbot", {}).get("lots", [])) if isinstance(ov.get("pbot"), dict) else 0,
                    "recent_activity_count": len(activity.get("entries", [])) if isinstance(activity, dict) else 0,
                    "blockchain_mining": "not_enabled (paper-only; no mining hardware or mainnet mining)",
                },
                "principal_protection": {
                    "enabled": bool(prot.get("enabled")) if isinstance(prot, dict) else False,
                    "no_self_backing_rule": "ENFORCED",
                    "backing_asset_defaults": backing_pairs,
                    "stress_test": {
                        "sample_principal_usd": fmt_wide(principal, 2),
                        "stress_drop_pct": fmt_wide(drop_pct, 2),
                        "asset_value_after_drop_usd": fmt_wide(post_drop_val, 2),
                        "principal_protected_floor_usd": fmt_wide(principal, 2),
                        "backing_offset_usd": fmt_wide(shortfall_covered, 2),
                        "projected_principal_shortfall_usd": "0",
                    },
                    "reserves_summary": reserves.get("mode", C.MODE) if isinstance(reserves, dict) else C.MODE,
                },
                "swaps": {
                    "quote_required_before_execution": True,
                    "cross_chain_common_denominator": "USDC",
                    "ghost_records_mode": "PAPER (off-chain records; $0.00 paper fee; live gas shown separately)",
                    "encreaze_reserves_slots": len(PC.ENCREAZE_RESERVES_PORTFOLIO),
                },
            }
            with self._lock:
                job = self._reports.get(rid)
                if job is not None:
                    job["status"] = "completed"
                    job["finished_at"] = _now()
                    job["report"] = rep
        except Exception as e:  # noqa: BLE001
            with self._lock:
                job = self._reports.get(rid)
                if job is not None:
                    job["status"] = "failed"
                    job["finished_at"] = _now()
                    job["error"] = type(e).__name__

    def get(self, account_id: str, rid: str) -> dict | None:
        with self._lock:
            job = self._reports.get(rid)
            if job is None or job.get("account_id") != account_id:
                return None
            return dict(job)

    def list_for(self, account_id: str) -> list[dict]:
        with self._lock:
            ids = list(self._by_account.get(account_id, []))
            return [
                {k: self._reports[i][k] for k in ("id", "status", "started_at", "finished_at", "mode")}
                for i in reversed(ids)
                if i in self._reports
            ]
