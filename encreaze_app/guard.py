"""t231u: request guards for ENCREAZE paper actions (paper only; nothing here moves money, signs or broadcasts).

  * Scenario error handling: every error a user can see is tagged with its scenario (principal protection, receive, send, swap, farm, stake, ENCREAZE API),
    a plain status ("not recorded", "unavailable", "waiting") and a fallback (what the user can do next). No balance or price is ever filled in on an error.
  * Double-spend guard (idempotency): a paper action sent with an Idempotency-Key header is applied at most once per account. The same key and the same body
    replay the first answer (marked replayed); the same key with a different body, or a second copy while the first is still running, is refused.
    Completed keys are kept in the account's own ledger directory (idempotency.jsonl), so a restart does not reopen them.
  * Data guards: price readings are accepted only when they are finite, positive, within sane bounds, fresh, and not an outlier against the other sources.
zeropointLuck reads this module as a score only (it never blocks, never changes a balance, and is never key material)."""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path

ZEROPOINT_LUCK_MODE = "score"
KEY_RE = re.compile(r"^[A-Za-z0-9_-]{8,80}$")
KEEP_PER_ACCOUNT = 5000                      # completed keys remembered per account (oldest dropped first)
PRICE_MIN = Decimal("1e-12")                 # a USD price below this is not a real quote for any listed asset
PRICE_MAX = Decimal("1e8")                   # nor above this (BTC is ~1e5)
MAX_PRICE_AGE_S = 1800                       # a reading older than 30 minutes is stale and left out
OUTLIER_PCT = Decimal(20)                    # with 3+ sources, a reading more than 20% from the median is left out
DISPUTE_PCT = Decimal(20)                    # with exactly 2 sources more than 20% apart, neither is trusted (price unavailable)

# ---- scenario error handling ---------------------------------------------------------------------------------------------------------
SCENARIO_ROUTES = (   # first match wins (t233u: the cross-chain routes come first)
    ("/api/xchain/deposit", "cross_chain_deposit"), ("/api/contracts/deposit", "contract_deposit"), ("/api/xchain", "cross_chain"),
    ("/api/protection", "principal_protection"), ("/api/optimizer", "principal_protection"), ("/api/contracts", "principal_protection"),
    ("/api/interop/protection-quote", "principal_protection"), ("/api/receive", "receive"), ("/api/send", "send"), ("/api/swap", "swap"),
    ("/api/stake", "stake"), ("/api/farm", "farm"),
)
SCENARIO_LABEL = {"principal_protection": "Principal protection", "receive": "Receive", "send": "Send", "swap": "Swap", "farm": "Farm", "stake": "Stake",
                  "encreaze_api": "ENCREAZE API", "cross_chain": "Cross-chain swap (via USDC)", "cross_chain_deposit": "Cross-chain deposit (sold to USDC)",
                  "contract_deposit": "Contract deposit (any asset -> USDC -> farm / stake / $pBOT)"}
SCENARIO_FALLBACK = {
    "principal_protection": "Your protected lots and reserves are unchanged. Check Principal protection under More tools, then try again.",
    "receive": "Nothing was added. Check the asset and amount, then record the deposit again.",
    "send": "Nothing was sent or recorded. Check the amount, the recipient address and the network, then try again.",
    "swap": "Nothing was swapped or recorded. Try a smaller amount, another pair, or try again in a minute.",
    "farm": "Your farm positions are unchanged. Check the Farm positions list, then try again.",
    "stake": "Your stake positions are unchanged. Check the Stake positions list, then try again.",
    "encreaze_api": "Nothing changed. Reload the page; if it keeps happening, try again in a minute.",
    "cross_chain": "Nothing was swapped or recorded. Check the asset is listed on that chain and its live price is available, then try again.",
    "cross_chain_deposit": "Nothing was recorded. Check the token is listed on that chain and its live price is available, then try again.",
    "contract_deposit": "If the deposit was refused nothing was recorded; if only the farm / stake / $pBOT step was refused, the USDC stays in your balance.",
}
CODE_FALLBACK = {
    "QUOTE_NOT_SHOWN": "Press Preview to see the live quote (route, gas, liquidity), then confirm it within 90 seconds.",
    "QUOTE_EXPIRED": "The shown quote expired. Press Preview again to see the current live quote.",
    "QUOTE_CHANGED": "The live price moved since the preview. Press Preview again and check the new quote before confirming.",
    "QUOTE_MISMATCH": "The amount, asset or chain changed after the preview. Press Preview again.",
    "NOT_ON_CHAIN": "Pick one of the chains this asset is listed on (shown in the message), or swap it to USDC first.",
    "TRADING_HALTED": "xStocks reports this stock halted. Try again after trading resumes.",
    "NOT_ISSUABLE": "This xStock can only be sold now (no new issuance). Choose another asset to buy.",
    "UNSUPPORTED_ASSET": "Search the Cross-chain list for the exact symbol.",
    "UNSUPPORTED_CHAIN": "Choose one of the listed chains.",
    "INSUFFICIENT_PAPER_BALANCE": "Record a deposit under Receive first, or use a smaller amount.",
    "BAD_ADDRESS": "Paste the recipient address again and check it is for this asset's network.",
    "WRAPPED_ON_SOLANA_ONLY": "Use a Solana address for the Solana-wrapped token.",
    "SOURCE_FAILURE": "Live sources sometimes pause. Wait a minute and try again; nothing was estimated.",
    "REFUSED_OR_SOURCE_FAILURE": "Wait a minute and try again; if it is refused again, check the amount and asset.",
    "NOT_QUOTED": "No live quote exists for this pair right now. Try another pair or try again later; no price was estimated.",
    "PRICE_UNAVAILABLE": "The live price is unavailable right now, so no amount is shown. Try again in a minute.",
    "GUARDRAILS_REFUSED": "Use a smaller amount or another backing asset.",
    "RATE_LIMITED": "Wait about 30 seconds, then try again.",
    "PAUSED": "You can still view prices and balances. Try the action again after the operator resumes paper actions.",
    "BUSY": "Wait a few seconds, then try again.",
    "LOGIN_REQUIRED": "Log in again at /login.",
    "IDEMPOTENCY_KEY_REUSED": "Start the action again from the form; each new action gets its own request id.",
    "DUPLICATE_IN_PROGRESS": "The first copy of this request is still running. Wait for its result instead of sending it again.",
    "BAD_IDEMPOTENCY_KEY": "Reload the page and try again.",
    "SECRET_REFUSED": "Never enter a seed phrase or private key. Remove it and try again.",
    "INTERNAL": "Check Activity before trying again, so the action is not repeated.",
    "OPERATOR_APPROVAL_REQUIRED": "Wait for the site operator to approve the position.",
}
WAITING = {"OPERATOR_APPROVAL_REQUIRED"}
UNAVAILABLE = {"SOURCE_FAILURE", "REFUSED_OR_SOURCE_FAILURE", "NOT_QUOTED", "PRICE_UNAVAILABLE", "RATE_LIMITED", "PAUSED", "BUSY", "SIGNUP_PAUSED"}


def scenario_of(path: str) -> str:
    """The user-facing scenario a route belongs to (prefix match); everything else is the ENCREAZE API scenario."""
    for pre, sc in SCENARIO_ROUTES:
        if path == pre or path.startswith(pre + "/") or path.startswith(pre):
            return sc
    return "encreaze_api"


def describe_error(method: str, path: str, code: str) -> dict:
    """Plain status + fallback for an error answer. 'recorded' is False only where ENCREAZE knows nothing was written; for an unexpected internal
    error it says 'unknown' (never claims nothing happened when that is not known)."""
    sc = scenario_of(path)
    status = "waiting" if code in WAITING else ("unavailable" if code in UNAVAILABLE else "refused")
    if code == "INTERNAL":
        recorded = "unknown"
    elif method == "POST":
        recorded = False
    else:
        recorded = None
    return {"scenario": sc, "scenario_label": SCENARIO_LABEL[sc], "status": status, "recorded": recorded,
            "fallback": CODE_FALLBACK.get(code) or SCENARIO_FALLBACK[sc]}


# ---- double-spend guard (idempotency) ------------------------------------------------------------------------------------------------
IDEMPOTENT_ROUTES = ("/api/xchain/swap", "/api/xchain/deposit", "/api/contracts/deposit", "/api/receive", "/api/send", "/api/swap", "/api/farm/deposit", "/api/stake/deposit", "/api/farm/withdraw", "/api/farm/accrue",
                     "/api/protection/enable", "/api/protection/interest", "/api/optimizer/deposit", "/api/optimizer/use", "/api/interop/route", "/api/ghostsign")


class GuardError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def body_digest(body: dict) -> str:
    """SHA-256 of the canonical JSON body (sorted keys). Used only to tell 'same request' from 'different request'."""
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


class Idempotency:
    """Per account: Idempotency-Key -> (route, body digest, first answer). At most one request per key runs at a time."""

    def __init__(self, keep: int = KEEP_PER_ACCOUNT):
        self.keep = keep
        self._lock = threading.Lock()
        self._done: dict = {}          # account dir -> {key: record}
        self._running: set = set()      # (account dir, key)

    def _load(self, d: Path) -> dict:
        k = str(d)
        if k not in self._done:
            recs = {}
            p = Path(d) / "idempotency.jsonl"
            if p.exists():
                for line in p.read_text().splitlines():
                    try:
                        r = json.loads(line)
                        recs[r["key"]] = r
                    except (ValueError, KeyError):
                        continue
            self._done[k] = recs
        return self._done[k]

    @staticmethod
    def applies(path: str, body: dict) -> bool:
        """Only recording paper actions (not previews) are guarded."""
        return path in IDEMPOTENT_ROUTES and not body.get("dry_run")

    def begin(self, account_dir, key: str | None, path: str, body: dict):
        """Returns None (no key: run normally), ('replay', answer) or ('run', token). Raises GuardError for a reused or in-flight key."""
        if key is None:
            return None
        if not KEY_RE.match(key):
            raise GuardError(400, "BAD_IDEMPOTENCY_KEY", "Idempotency-Key must be 8-80 letters, digits, '-' or '_'.")
        dg = body_digest({"path": path, "body": body})
        with self._lock:
            recs = self._load(Path(account_dir))
            r = recs.get(key)
            if r is not None:
                if r["digest"] != dg:
                    raise GuardError(409, "IDEMPOTENCY_KEY_REUSED", "This request id was already used for a different request. Nothing was recorded.")
                return ("replay", r["answer"])
            tok = (str(account_dir), key)
            if tok in self._running:
                raise GuardError(409, "DUPLICATE_IN_PROGRESS", "An identical request is still being processed. It will be applied once. Nothing extra was recorded.")
            self._running.add(tok)
            return ("run", (tok, dg, path))

    def finish(self, token, answer: dict | None) -> None:
        """answer = the 200 response to remember; None = the action failed (the key is released so a corrected retry can run)."""
        (acct, key), dg, path = token
        with self._lock:
            self._running.discard((acct, key))
            if answer is None:
                return
            rec = {"key": key, "digest": dg, "route": path, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "answer": answer}
            recs = self._load(Path(acct))
            recs[key] = rec
            p = Path(acct) / "idempotency.jsonl"
            with p.open("a") as f:
                f.write(json.dumps(rec, default=str, separators=(",", ":")) + "\n")
            if len(recs) > self.keep:                       # drop the oldest and rewrite the file
                for old in list(recs)[: len(recs) - self.keep]:
                    recs.pop(old, None)
                p.write_text("".join(json.dumps(r, default=str, separators=(",", ":")) + "\n" for r in recs.values()))


IDEM = Idempotency()


# ---- data guards ---------------------------------------------------------------------------------------------------------------------
def _age_s(as_of, now: float) -> float | None:
    if not as_of:
        return None
    try:
        from datetime import datetime
        return now - datetime.fromisoformat(str(as_of).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def check_reading(r: dict, now: float | None = None, max_age_s: float | None = MAX_PRICE_AGE_S) -> dict:
    """One source's price reading -> the same reading, or marked 'rejected' with the reason (bad number, out of bounds, stale)."""
    if r.get("status") != "ok":
        return r
    try:
        v = Decimal(str(r.get("usd")))
    except (InvalidOperation, ValueError, TypeError):
        return {**r, "status": "rejected", "reason": "not a number", "usd": None}
    if not v.is_finite() or v <= 0:
        return {**r, "status": "rejected", "reason": "not a positive number", "usd": None}
    if v < PRICE_MIN or v > PRICE_MAX:
        return {**r, "status": "rejected", "reason": "outside sane price bounds", "usd": None}
    if max_age_s is not None:
        age = _age_s(r.get("as_of"), now if now is not None else time.time())
        if age is not None and age > max_age_s:
            return {**r, "status": "rejected", "reason": f"stale: {int(age)} s old (limit {int(max_age_s)} s)"}
    return r


def consensus(readings: list) -> tuple:
    """Readings that passed check_reading -> (kept, rejected, disputed reason or None). 3+ sources: outliers vs the median are left out.
    Exactly 2 sources more than DISPUTE_PCT apart: both are kept out (the caller reports unavailable). Nothing is averaged here."""
    ok = [r for r in readings if r.get("status") == "ok"]
    if len(ok) >= 3:
        vals = sorted(Decimal(str(r["usd"])) for r in ok)
        n = len(vals)
        med = vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2
        kept, rej = [], []
        for r in ok:
            dev = abs(Decimal(str(r["usd"])) - med) * 100 / med
            (kept if dev <= OUTLIER_PCT else rej).append(r if dev <= OUTLIER_PCT else {**r, "status": "rejected", "reason": f"outlier: {dev:.1f}% from the median of {n} sources"})
        return kept, rej, None
    if len(ok) == 2:
        a, b = (Decimal(str(r["usd"])) for r in ok)
        spread = abs(a - b) * 100 / min(a, b)
        if spread > DISPUTE_PCT:
            return [], [{**r, "status": "rejected", "reason": f"disputed: the two sources are {spread:.1f}% apart"} for r in ok], f"the two live sources disagree by {spread:.1f}%"
    return ok, [], None
