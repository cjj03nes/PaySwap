"""t240u: Owner-only Manage Company paper accounting for the owner & founder account.

Strictly PAPER-ONLY and local:
  * All paper balances start at $0.00 until explicit paper actions are recorded.
  * Never credits fabricated/invented balances.
  * No Visa ledger, no Visa payment processor, no bank/ACH/wire transfers, no debit card rails.
  * Every paper deposit, withdraw, transfer, and interest/dividend distribution writes to an
    append-only SHA-256 hash-chained ledger (<ledger_dir>/company/company-paper.jsonl).
  * Access is strictly gated to the authenticated owner & founder email (ENCREAZE_OWNER_EMAIL)."""
from __future__ import annotations

import hashlib
import json
import os
import threading
from datetime import datetime, timezone
from decimal import Decimal, localcontext
from pathlib import Path

from . import config as C
from .math_util import fmt_wide, parse_wide, wide_context
from . import paper_contracts as PC
from . import visa_adapter as VISA  # t265u: Visa adapter status (NOT_CONNECTED; no secret values)

# t265u: owner email + treasury addresses come from the environment (see config.owner_email / treasury_*_address).
# Module attributes OWNER_EMAIL / OWNER_USDC_ADDRESS / OWNER_BTC_ADDRESS are resolved dynamically (PEP 562).
def __getattr__(name: str):
    if name == "OWNER_EMAIL":
        return C.owner_email()
    if name == "OWNER_USDC_ADDRESS":
        return C.treasury_usdc_address()
    if name == "OWNER_BTC_ADDRESS":
        return C.treasury_btc_address()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

BUCKETS = (
    "encreaze_reserves",
    "principal_protection_reserves",
    "pbot_marketcap",
    "contract_allocations",
)

BUCKET_LABELS = {
    "encreaze_reserves": "encreazeReserves (Paper Portfolio & Reserves)",
    "principal_protection_reserves": "Principal Protection Reserves (Paper)",
    "pbot_marketcap": "$pBOT Paper Marketcap",
    "contract_allocations": "Contract Allocations (Paper)",
}


def is_owner_email(email: str | None) -> bool:
    return isinstance(email, str) and email.strip().lower() == C.owner_email()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class CompanyError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class CompanyLedger:
    """Append-only SHA-256 hash-chained paper company ledger for the owner & founder account."""

    def __init__(self, ledger_root: Path | str | None = None):
        self.dir = Path(ledger_root or C.DEFAULT_LEDGER_DIR) / "company"
        self.dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.dir, 0o700)
        except OSError:
            pass
        self.path = self.dir / "company-paper.jsonl"
        self._lock = threading.Lock()

    def _read_rows(self) -> list[dict]:
        if not self.path.exists():
            return []
        rows = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
        return rows

    def verify_chain(self) -> dict:
        rows = self._read_rows()
        prev = "0" * 64
        for idx, r in enumerate(rows):
            if r.get("prev_hash") != prev:
                return {"ok": False, "count": len(rows), "broken_at": idx}
            body = {k: v for k, v in r.items() if k != "hash"}
            h = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
            if h != r.get("hash"):
                return {"ok": False, "count": len(rows), "broken_at": idx}
            prev = h
        return {"ok": True, "count": len(rows), "tip": prev}

    def _append(self, entry: dict) -> dict:
        rows = self._read_rows()
        prev = rows[-1]["hash"] if rows else ("0" * 64)
        rec = {"seq": len(rows) + 1, "at": _now(), "mode": C.MODE, "owner": C.owner_email(), "prev_hash": prev, **entry}
        rec["hash"] = hashlib.sha256(json.dumps(rec, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, sort_keys=True) + "\n")
        return rec

    def _state(self) -> dict:
        rows = self._read_rows()
        balances = {b: Decimal(0) for b in BUCKETS}
        portfolio = {slot["slot"]: Decimal(0) for slot in PC.ENCREAZE_RESERVES_PORTFOLIO}
        allocations = {
            "principal_protection_reserves_usd": Decimal(0),
            "owner_usdc_allocation_usd": Decimal(0),
            "owner_btc_allocation_usd": Decimal(0),
            "owner_revenue_attributed_usd": Decimal(0),
        }
        with localcontext(wide_context()):
            for r in rows:
                kind = r.get("kind")
                amt = Decimal(str(r.get("amount_usd", "0")))
                if kind == "deposit":
                    b = r["bucket"]
                    balances[b] += amt
                    if b == "encreaze_reserves" and r.get("slot") in portfolio:
                        portfolio[r["slot"]] += amt
                    allocations["owner_revenue_attributed_usd"] += amt
                elif kind == "withdraw":
                    b = r["bucket"]
                    balances[b] -= amt
                    if b == "encreaze_reserves" and r.get("slot") in portfolio:
                        portfolio[r["slot"]] = max(Decimal(0), portfolio[r["slot"]] - amt)
                elif kind == "transfer":
                    balances[r["from_bucket"]] -= amt
                    balances[r["to_bucket"]] += amt
                elif kind == "distribute_yield":
                    s_res = Decimal(str(r["to_reserves_usd"]))
                    s_usdc = Decimal(str(r["to_owner_usdc_usd"]))
                    s_btc = Decimal(str(r["to_owner_btc_usd"]))
                    balances["principal_protection_reserves"] += s_res
                    allocations["principal_protection_reserves_usd"] += s_res
                    allocations["owner_usdc_allocation_usd"] += s_usdc
                    allocations["owner_btc_allocation_usd"] += s_btc
                    allocations["owner_revenue_attributed_usd"] += (s_res + s_usdc + s_btc)
        return {"balances": balances, "portfolio": portfolio, "allocations": allocations, "rows": rows}

    def overview(self) -> dict:
        with self._lock:
            st = self._state()
            chain = self.verify_chain()
        b = st["balances"]
        total = sum(b.values(), Decimal(0))
        return {
            "mode": C.MODE,
            "owner_and_founder": C.owner_email(),
            "revenue_attribution_email": C.owner_email(),
            "live_trading": False,
            "visa_and_banking_status": "NOT CONNECTED — Visa ledger, bank/ACH/wire transfers, and debit card rails are not connected and not simulated.",
            "visa_adapter": VISA.status(),
            "buckets": {
                k: {"id": k, "label": BUCKET_LABELS[k], "balance_usd": fmt_wide(b[k], 6)}
                for k in BUCKETS
            },
            "total_company_paper_usd": fmt_wide(total, 6),
            "encreaze_reserves_portfolio": [
                {**slot, "paper_balance_usd": fmt_wide(st["portfolio"][slot["slot"]], 6)}
                for slot in PC.ENCREAZE_RESERVES_PORTFOLIO
            ],
            "yield_distribution_rule": {
                "principal_protection_reserves_pct": "50",
                "owner_usdc_pct": "25",
                "owner_usdc_address": C.treasury_usdc_address(),
                "owner_btc_pct": "25",
                "owner_btc_address": C.treasury_btc_address(),
            },
            "cumulative_allocations": {k: fmt_wide(v, 6) for k, v in st["allocations"].items()},
            "ledger": chain,
            "recent_entries": st["rows"][-20:],
        }

    def action(self, body: dict) -> dict:
        kind = str(body.get("action") or "").strip().lower()
        if kind not in ("deposit", "withdraw", "transfer"):
            raise CompanyError(400, "BAD_ACTION", "action must be deposit, withdraw, or transfer")
        try:
            amt = parse_wide(body.get("amount_usd"), "amount_usd", allow_zero=False, allow_negative=False)
        except ValueError as e:
            raise CompanyError(400, "BAD_AMOUNT", str(e)) from None
        note = str(body.get("note") or "")[:160]
        slot = body.get("slot")
        valid_slots = {s["slot"] for s in PC.ENCREAZE_RESERVES_PORTFOLIO}
        if slot is not None and slot != "" and slot not in valid_slots:
            raise CompanyError(400, "BAD_SLOT", f"slot must be one of {sorted(valid_slots)}")

        with self._lock:
            st = self._state()
            b = st["balances"]
            if kind in ("deposit", "withdraw"):
                bucket = str(body.get("bucket") or "").strip()
                if bucket not in BUCKETS:
                    raise CompanyError(400, "BAD_BUCKET", f"bucket must be one of {list(BUCKETS)}")
                if kind == "withdraw" and b[bucket] < amt:
                    raise CompanyError(422, "INSUFFICIENT_PAPER_BALANCE", f"insufficient paper balance in {bucket} (have {fmt_wide(b[bucket], 6)} USD)")
                rec = self._append({"kind": kind, "bucket": bucket, "slot": slot or None, "amount_usd": fmt_wide(amt, 8), "note": note})
            else:
                src = str(body.get("from_bucket") or "").strip()
                dst = str(body.get("to_bucket") or "").strip()
                if src not in BUCKETS or dst not in BUCKETS or src == dst:
                    raise CompanyError(400, "BAD_BUCKET", f"from_bucket and to_bucket must be distinct values in {list(BUCKETS)}")
                if b[src] < amt:
                    raise CompanyError(422, "INSUFFICIENT_PAPER_BALANCE", f"insufficient paper balance in {src} (have {fmt_wide(b[src], 6)} USD)")
                rec = self._append({"kind": "transfer", "from_bucket": src, "to_bucket": dst, "amount_usd": fmt_wide(amt, 8), "note": note})
        return {"recorded": True, "entry": rec, "overview": self.overview()}

    def distribute_yield(self, body: dict) -> dict:
        """Record paper interest/dividend distribution: 50% principal protection reserves, 25% USDC address, 25% BTC address."""
        try:
            amt = parse_wide(body.get("amount_usd"), "amount_usd", allow_zero=False, allow_negative=False)
        except ValueError as e:
            raise CompanyError(400, "BAD_AMOUNT", str(e)) from None
        note = str(body.get("note") or "encreazeReserves paper yield distribution")[:160]
        with localcontext(wide_context()):
            to_res = amt * Decimal("0.50")
            to_usdc = amt * Decimal("0.25")
            to_btc = amt - to_res - to_usdc
        with self._lock:
            rec = self._append({
                "kind": "distribute_yield",
                "amount_usd": fmt_wide(amt, 8),
                "to_reserves_usd": fmt_wide(to_res, 8),
                "to_owner_usdc_usd": fmt_wide(to_usdc, 8),
                "to_owner_usdc_address": C.treasury_usdc_address(),
                "to_owner_btc_usd": fmt_wide(to_btc, 8),
                "to_owner_btc_address": C.treasury_btc_address(),
                "note": note,
            })
        return {"recorded": True, "entry": rec, "overview": self.overview()}

    def ledger(self, limit: int = 100) -> dict:
        with self._lock:
            rows = self._read_rows()
            chain = self.verify_chain()
        return {"mode": C.MODE, "owner": C.owner_email(), "chain": chain, "entries": rows[-max(1, min(limit, 500)):]}
