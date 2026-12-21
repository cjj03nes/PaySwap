"""t273u: Live trading execution controller, persistent emergency kill-switch, and pre-trade gate.

CRITICAL SAFETY INVARIANT:
  * LIVE trading is strictly OFF / DISARMED by default.
  * Emergency kill-switch is persisted atomically under data/live_kill_switch.json (mode 0600) and immediately
    blocks all live trading and mainnet write checks even if all environment variables are armed.
  * Every pre-trade evaluation and kill-switch transition is appended to an immutable hash-chained audit log
    (data/live_trading_audit.jsonl, mode 0600) with zero secret values.
  * This module NEVER signs, broadcasts, or moves funds.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

from . import config as C
from . import mainnet as MN

DEFAULT_DATA_DIR = C.ROOT / "data"
KILL_SWITCH_FILE = "live_kill_switch.json"
DAILY_NOTIONAL_FILE = "live_daily_notional.json"
AUDIT_LOG_FILE = "live_trading_audit.jsonl"
DEFAULT_MAX_SLIPPAGE_BPS = 50
MIN_SLIPPAGE_BPS = 1
MAX_SLIPPAGE_BPS = 500

_lock = threading.Lock()


class LiveTradingError(Exception):
    def __init__(self, status: int, code: str, message: str, extra: dict | None = None):
        super().__init__(message)
        self.status = int(status)
        self.code = str(code)
        self.message = str(message)
        self.extra = extra or {}


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _today_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _resolve_dir(data_dir: Path | None = None) -> Path:
    d = Path(data_dir) if data_dir is not None else DEFAULT_DATA_DIR
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def _atomic_write_json(path: Path, payload: dict) -> None:
    d = path.parent
    d.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(d))
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, raw)
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp_name, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _append_audit(event: dict, data_dir: Path | None = None) -> dict:
    d = _resolve_dir(data_dir)
    path = d / AUDIT_LOG_FILE
    with _lock:
        prev_hash = "0" * 64
        if path.is_file():
            try:
                lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
                if lines:
                    last = json.loads(lines[-1])
                    prev_hash = str(last.get("entry_hash", prev_hash))
            except (OSError, ValueError):
                prev_hash = "0" * 64
        rec = {
            "ts": _now_iso(),
            "prev_hash": prev_hash,
            **event,
        }
        canonical = json.dumps(rec, sort_keys=True, separators=(",", ":")).encode("utf-8")
        rec["entry_hash"] = hashlib.sha256(canonical).hexdigest()
        line = (json.dumps(rec, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)
        return rec


def audit_entries(limit: int = 50, data_dir: Path | None = None) -> list[dict]:
    d = _resolve_dir(data_dir)
    path = d / AUDIT_LOG_FILE
    if not path.is_file():
        return []
    out: list[dict] = []
    try:
        for ln in path.read_text(encoding="utf-8").splitlines()[-max(1, int(limit)):]:
            if ln.strip():
                out.append(json.loads(ln))
    except (OSError, ValueError):
        return []
    return out


def _read_kill_switch_file(data_dir: Path | None = None) -> dict:
    d = _resolve_dir(data_dir)
    path = d / KILL_SWITCH_FILE
    if not path.is_file():
        return {"active": False, "reason": "", "actor": "", "updated_at": None, "history_count": 0}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"active": True, "reason": "corrupted kill-switch file (fail-closed)", "actor": "system", "updated_at": None, "history_count": 0}
        return {
            "active": bool(data.get("active", False)),
            "reason": str(data.get("reason", ""))[:240],
            "actor": str(data.get("actor", ""))[:120],
            "updated_at": data.get("updated_at"),
            "history_count": int(data.get("history_count", 0)),
        }
    except (OSError, ValueError, TypeError):
        # Fail closed if the kill-switch file exists but cannot be parsed
        return {"active": True, "reason": "unreadable kill-switch file (fail-closed)", "actor": "system", "updated_at": None, "history_count": 0}


def kill_switch_status(data_dir: Path | None = None) -> dict:
    return _read_kill_switch_file(data_dir=data_dir)


def is_kill_switch_active(data_dir: Path | None = None) -> bool:
    return bool(_read_kill_switch_file(data_dir=data_dir)["active"])


def engage_kill_switch(reason: str, actor: str, data_dir: Path | None = None) -> dict:
    clean_reason = str(reason or "manual owner emergency halt").strip()[:240]
    clean_actor = str(actor or "owner").strip()[:120]
    d = _resolve_dir(data_dir)
    cur = _read_kill_switch_file(data_dir=d)
    state = {
        "active": True,
        "reason": clean_reason,
        "actor": clean_actor,
        "updated_at": _now_iso(),
        "history_count": int(cur.get("history_count", 0)) + 1,
    }
    _atomic_write_json(d / KILL_SWITCH_FILE, state)
    _append_audit({"event": "kill_switch_engaged", "actor": clean_actor, "reason": clean_reason}, data_dir=d)
    return state


def disengage_kill_switch(actor: str, data_dir: Path | None = None) -> dict:
    clean_actor = str(actor or "owner").strip()[:120]
    if not clean_actor:
        raise LiveTradingError(400, "INVALID_ACTOR", "actor is required to disengage kill-switch")
    d = _resolve_dir(data_dir)
    cur = _read_kill_switch_file(data_dir=d)
    state = {
        "active": False,
        "reason": "",
        "actor": clean_actor,
        "updated_at": _now_iso(),
        "history_count": int(cur.get("history_count", 0)) + 1,
    }
    _atomic_write_json(d / KILL_SWITCH_FILE, state)
    _append_audit({"event": "kill_switch_disengaged", "actor": clean_actor}, data_dir=d)
    return state


def max_slippage_bps() -> int | None:
    raw = os.environ.get("ENCREAZE_LIVE_MAX_SLIPPAGE_BPS", "").strip()
    if not raw:
        return DEFAULT_MAX_SLIPPAGE_BPS
    if raw.upper() == "UNLIMITED":
        return None
    try:
        v = int(raw)
    except ValueError:
        return DEFAULT_MAX_SLIPPAGE_BPS
    return max(MIN_SLIPPAGE_BPS, min(MAX_SLIPPAGE_BPS, v))


def _daily_used_usd(data_dir: Path | None = None) -> float:
    d = _resolve_dir(data_dir)
    path = d / DAILY_NOTIONAL_FILE
    if not path.is_file():
        return 0.0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("date") == _today_utc():
            val = float(data.get("used_usd", 0.0))
            return round(val, 2) if math.isfinite(val) and val >= 0 else 0.0
    except (OSError, ValueError, TypeError):
        return 0.0
    return 0.0


def live_trading_status(data_dir: Path | None = None) -> dict:
    ks = kill_switch_status(data_dir=data_dir)
    mn = MN.mainnet_arm_status(kill_switch_active=ks["active"], data_dir=data_dir)
    armed = bool(mn["armed"] and not ks["active"])
    return {
        "armed": armed,
        "mode": mn["mode"],
        "kill_switch_active": ks["active"],
        "kill_switch": ks,
        "caps_mode": mn["caps_mode"],
        "no_maximums": mn["no_maximums"],
        "no_minimums": mn["no_minimums"],
        "min_tx_usd": mn["min_tx_usd"],
        "max_tx_usd": mn["max_tx_usd"],
        "max_daily_usd": mn["max_daily_usd"],
        "daily_used_usd": _daily_used_usd(data_dir=data_dir),
        "max_slippage_bps": max_slippage_bps(),
        "simulation_required": True,
        "zeropoint_shield_required": True,
        "missing_prerequisites": mn["missing_prerequisites"],
        "note": "LIVE trading is strictly OFF / DISARMED by default. All 5 mainnet factors, zeropointShield, caps, slippage, and simulation are enforced before any live order.",
    }


def evaluate_live_order(order: dict, actor: str = "owner", data_dir: Path | None = None) -> dict:
    """7-gate pre-trade execution check. Always logs an immutable audit entry; never signs or moves funds."""
    if not isinstance(order, dict):
        raise LiveTradingError(400, "INVALID_ORDER", "order payload must be a JSON object")
    d = _resolve_dir(data_dir)
    chain_raw = str(order.get("chain") or "solana").strip()
    asset = str(order.get("asset") or "").strip().upper()
    backing = str(order.get("backing_asset") or "").strip().upper()
    raw_notional = order.get("notional_usd")
    raw_slippage = order.get("slippage_bps", 0)
    simulated = order.get("simulated")
    principal_protected = order.get("principal_protected", True)

    def _deny(status: int, code: str, message: str, extra: dict | None = None):
        _append_audit(
            {
                "event": "live_order_preflight",
                "decision": "DENIED",
                "code": code,
                "actor": str(actor or "owner")[:120],
                "chain": chain_raw[:32],
                "asset": asset[:32],
                "backing_asset": backing[:32],
                "notional_usd": raw_notional if isinstance(raw_notional, (int, float)) else None,
            },
            data_dir=d,
        )
        raise LiveTradingError(status, code, message, extra=extra)

    # Gate 1: Emergency kill-switch
    ks = kill_switch_status(data_dir=d)
    if ks["active"]:
        _deny(
            403,
            "KILL_SWITCH_ACTIVE",
            f"Emergency kill-switch is engaged ({ks['reason'] or 'no reason'}); live trading is halted.",
            extra={"kill_switch": ks},
        )

    # Gate 2: Multi-factor mainnet + live trading arming
    try:
        norm_chain = MN.normalize_chain(chain_raw)
    except MN.MainnetError as e:
        _deny(e.status, e.code, e.message)
    try:
        arm_info = MN.require_mainnet_armed(norm_chain, kill_switch_active=False, data_dir=d)
    except MN.MainnetError as e:
        _deny(
            403,
            "LIVE_TRADING_DISARMED",
            f"Live trading is DISARMED for {norm_chain} ({e.message})",
            extra={"chain": norm_chain, "missing_prerequisites": e.extra.get("missing_prerequisites", [])},
        )

    # Gate 3: zeropointShield principal-protection & self-backing invariant
    if principal_protected is False:
        _deny(422, "PRINCIPAL_PROTECTION_REQUIRED", "zeropointShield principal protection cannot be disabled for live orders")
    if not asset:
        _deny(400, "ASSET_REQUIRED", "asset symbol is required")
    if backing and backing == asset:
        _deny(422, "SELF_BACKING_FORBIDDEN", f"zeropointShield forbids self-backing: {asset} cannot be backed by {backing}")

    # Gate 4: Per-tx & daily USD notional caps (or explicit UNLIMITED mode: no maximums, no minimums)
    if not isinstance(raw_notional, (int, float)) or isinstance(raw_notional, bool) or not math.isfinite(float(raw_notional)) or float(raw_notional) <= 0:
        _deny(400, "INVALID_NOTIONAL_USD", "notional_usd must be a positive finite number")
    raw_notional_f = float(raw_notional)
    notional_usd = round(raw_notional_f, 8) if raw_notional_f < 0.01 else round(raw_notional_f, 2)
    caps_mode = str(arm_info.get("caps_mode") or "CAPPED")
    used_today = _daily_used_usd(data_dir=d)
    if caps_mode == "UNLIMITED":
        max_tx = None
        max_daily = None
    else:
        max_tx = float(arm_info["max_tx_usd"])
        max_daily = float(arm_info["max_daily_usd"])
        if notional_usd > max_tx:
            _deny(422, "MAX_TX_CAP_EXCEEDED", f"notional_usd {notional_usd} exceeds ENCREAZE_LIVE_MAX_TX_USD {max_tx}", extra={"max_tx_usd": max_tx})
        if round(used_today + notional_usd, 2) > max_daily:
            _deny(
                422,
                "MAX_DAILY_CAP_EXCEEDED",
                f"daily notional {round(used_today + notional_usd, 2)} exceeds ENCREAZE_LIVE_MAX_DAILY_USD {max_daily}",
                extra={"daily_used_usd": used_today, "max_daily_usd": max_daily},
            )

    # Gate 5: Slippage cap (unless explicitly set to UNLIMITED)
    if not isinstance(raw_slippage, (int, float)) or isinstance(raw_slippage, bool) or not math.isfinite(float(raw_slippage)) or float(raw_slippage) < 0:
        _deny(400, "INVALID_SLIPPAGE_BPS", "slippage_bps must be a non-negative number")
    cap_bps = max_slippage_bps()
    if cap_bps is not None and float(raw_slippage) > cap_bps:
        _deny(422, "MAX_SLIPPAGE_EXCEEDED", f"slippage_bps {raw_slippage} exceeds ENCREAZE_LIVE_MAX_SLIPPAGE_BPS {cap_bps}", extra={"max_slippage_bps": cap_bps})

    # Gate 6: Mandatory pre-trade simulation flag
    if simulated is not True:
        _deny(422, "SIMULATION_REQUIRED", "Pre-trade simulation must pass (simulated=true) before live order approval")

    # Gate 7: Immutable audit log entry
    entry = _append_audit(
        {
            "event": "live_order_preflight",
            "decision": "ALLOWED_PREFLIGHT",
            "code": "PREFLIGHT_OK",
            "actor": str(actor or "owner")[:120],
            "chain": norm_chain,
            "asset": asset[:32],
            "backing_asset": backing[:32],
            "notional_usd": notional_usd,
            "caps_mode": caps_mode,
            "slippage_bps": float(raw_slippage),
            "simulated": True,
        },
        data_dir=d,
    )
    return {
        "allowed": True,
        "broadcast": False,
        "chain": norm_chain,
        "asset": asset,
        "backing_asset": backing or None,
        "notional_usd": notional_usd,
        "caps_mode": caps_mode,
        "no_maximums": caps_mode == "UNLIMITED",
        "no_minimums": caps_mode == "UNLIMITED",
        "min_tx_usd": None,
        "max_tx_usd": max_tx,
        "max_daily_usd": max_daily,
        "daily_used_usd": used_today,
        "slippage_bps": float(raw_slippage),
        "max_slippage_bps": cap_bps,
        "zeropoint_shield": "VERIFIED",
        "audit_entry_hash": entry["entry_hash"],
        "note": "Preflight gate passed; no transaction was signed or broadcast by this gate.",
    }
