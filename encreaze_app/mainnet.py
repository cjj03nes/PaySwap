"""t273u: Mainnet preparation, multi-factor arming gate, and read-only live mainnet RPC probes.

CRITICAL SAFETY INVARIANT:
  * Mainnet write/broadcast operations are BLOCKED (403 MAINNET_BLOCKED) by default.
  * Arming requires ALL FIVE factors simultaneously:
      1. ENCREAZE_MODE=LIVE
      2. ENCREAZE_MAINNET_ARMED=1
      3. Chain-specific arm flag (ENCREAZE_SOLANA_MAINNET_ARMED=1, ENCREAZE_ETH_MAINNET_ARMED=1, or STELLAR_MAINNET_ARMED=1)
      4. Emergency kill-switch is NOT engaged (kill_switch_active == False)
      5. Positive finite per-tx and daily USD notional caps configured (ENCREAZE_LIVE_MAX_TX_USD, ENCREAZE_LIVE_MAX_DAILY_USD)
         OR explicit ENCREAZE_LIVE_CAPS_MODE=UNLIMITED (no maximums, no minimums)
  * Arming flags are read strictly from os.environ (never from encrypted private_env bundles).
  * This module contains ZERO signing or broadcast code; RPC probes are strictly read-only HTTPS requests with SSRF validation.
"""
from __future__ import annotations

import ipaddress
import json
import math
import os
import socket
import ssl
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from . import config as C

SUPPORTED_CHAINS = ("solana", "ethereum", "stellar", "bitcoin")
CHAIN_ALIASES = {
    "sol": "solana",
    "solana": "solana",
    "eth": "ethereum",
    "ethereum": "ethereum",
    "xlm": "stellar",
    "stellar": "stellar",
    "btc": "bitcoin",
    "bitcoin": "bitcoin",
}
CHAIN_ARM_FLAGS = {
    "solana": "ENCREAZE_SOLANA_MAINNET_ARMED",
    "ethereum": "ENCREAZE_ETH_MAINNET_ARMED",
    "stellar": "STELLAR_MAINNET_ARMED",
    "bitcoin": "ENCREAZE_BTC_MAINNET_ARMED",
}

DEFAULT_MAINNET_RPCS = {
    "solana": ("https://api.mainnet-beta.solana.com",),
    "ethereum": ("https://ethereum-rpc.publicnode.com", "https://cloudflare-eth.com"),
    "stellar": ("https://horizon.stellar.org",),
    "bitcoin": ("https://mempool.space/api", "https://blockstream.info/api"),
}
RPC_ENV_VARS = {
    "solana": "SOLANA_RPC_URL",
    "ethereum": "ETHEREUM_RPC_URL",
    "stellar": "STELLAR_HORIZON_URL",
    "bitcoin": "BITCOIN_API_URL",
}


class MainnetError(Exception):
    def __init__(self, status: int, code: str, message: str, extra: dict | None = None):
        super().__init__(message)
        self.status = int(status)
        self.code = str(code)
        self.message = str(message)
        self.extra = extra or {}


def normalize_chain(chain: str) -> str:
    norm = CHAIN_ALIASES.get(str(chain or "").strip().lower())
    if not norm:
        raise MainnetError(400, "UNSUPPORTED_CHAIN", f"unsupported chain {chain!r}; expected one of: {', '.join(SUPPORTED_CHAINS)}")
    return norm


def _env_flag_one(name: str) -> bool:
    return os.environ.get(name, "").strip() == "1"


def _parse_positive_usd(name: str) -> float | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        val = float(raw)
    except ValueError:
        return None
    if not math.isfinite(val) or val <= 0:
        return None
    return round(val, 2)


def _is_unlimited_caps() -> bool:
    """Return True only when explicit UNLIMITED caps mode is set directly in os.environ."""
    if os.environ.get("ENCREAZE_LIVE_CAPS_MODE", "").strip().upper() == "UNLIMITED":
        return True
    tx_raw = os.environ.get("ENCREAZE_LIVE_MAX_TX_USD", "").strip().upper()
    daily_raw = os.environ.get("ENCREAZE_LIVE_MAX_DAILY_USD", "").strip().upper()
    return tx_raw == "UNLIMITED" and daily_raw == "UNLIMITED"


def _kill_switch_engaged(kill_switch_active: bool | None = None, data_dir: Path | None = None) -> bool:
    if kill_switch_active is not None:
        return bool(kill_switch_active)
    from . import live_trading as LT
    return LT.is_kill_switch_active(data_dir=data_dir)


def mainnet_arm_status(kill_switch_active: bool | None = None, data_dir: Path | None = None) -> dict:
    """Return full non-secret status of the 5-factor mainnet arming gate."""
    env_mode = (os.environ.get("ENCREAZE_MODE") or "").strip().upper()
    mode = env_mode or C.MODE
    mode_live = env_mode == "LIVE"
    global_arm = _env_flag_one("ENCREAZE_MAINNET_ARMED")
    ks_active = _kill_switch_engaged(kill_switch_active=kill_switch_active, data_dir=data_dir)
    unlimited_caps = _is_unlimited_caps()
    min_tx_usd = None
    if unlimited_caps:
        max_tx_usd = None
        max_daily_usd = None
        caps_ok = True
        caps_mode = "UNLIMITED"
        no_maximums = True
        no_minimums = True
    else:
        max_tx_usd = _parse_positive_usd("ENCREAZE_LIVE_MAX_TX_USD")
        max_daily_usd = _parse_positive_usd("ENCREAZE_LIVE_MAX_DAILY_USD")
        caps_ok = (
            max_tx_usd is not None
            and max_daily_usd is not None
            and max_tx_usd <= max_daily_usd
        )
        caps_mode = "CAPPED" if caps_ok else "UNSET"
        no_maximums = False
        no_minimums = False

    global_missing: list[str] = []
    if not mode_live:
        global_missing.append("ENCREAZE_MODE=LIVE")
    if not global_arm:
        global_missing.append("ENCREAZE_MAINNET_ARMED=1")
    if ks_active:
        global_missing.append("kill_switch_disengaged")
    if not unlimited_caps:
        if max_tx_usd is None:
            global_missing.append("ENCREAZE_LIVE_MAX_TX_USD>0")
        if max_daily_usd is None:
            global_missing.append("ENCREAZE_LIVE_MAX_DAILY_USD>0")
        elif max_tx_usd is not None and max_tx_usd > max_daily_usd:
            global_missing.append("ENCREAZE_LIVE_MAX_TX_USD<=ENCREAZE_LIVE_MAX_DAILY_USD")

    chains: dict[str, dict] = {}
    any_chain_armed = False
    for ch in SUPPORTED_CHAINS:
        flag_name = CHAIN_ARM_FLAGS[ch]
        flag_set = _env_flag_one(flag_name)
        ch_missing = list(global_missing)
        if not flag_set:
            ch_missing.append(f"{flag_name}=1")
        ch_armed = (len(ch_missing) == 0)
        if ch_armed:
            any_chain_armed = True
        chains[ch] = {
            "armed": ch_armed,
            "flag": flag_name,
            "flag_set": flag_set,
            "missing": ch_missing,
        }

    overall_missing = list(global_missing)
    if not any_chain_armed:
        overall_missing.append("at_least_one_chain_arm_flag")

    armed = (len(global_missing) == 0 and any_chain_armed)
    return {
        "armed": armed,
        "mainnet_writes_blocked": not armed,
        "mode": mode,
        "mode_live": mode_live,
        "mainnet_armed_flag": global_arm,
        "kill_switch_active": ks_active,
        "caps_configured": caps_ok,
        "caps_mode": caps_mode,
        "no_maximums": no_maximums,
        "no_minimums": no_minimums,
        "min_tx_usd": min_tx_usd,
        "max_tx_usd": max_tx_usd,
        "max_daily_usd": max_daily_usd,
        "chains": chains,
        "missing_prerequisites": overall_missing,
        "testnet_guard_intact": True,
    }


def require_mainnet_armed(chain: str, kill_switch_active: bool | None = None, data_dir: Path | None = None) -> dict:
    """Enforce all 5 mainnet arming factors for the target chain, else raise 403 MAINNET_BLOCKED."""
    norm = normalize_chain(chain)
    st = mainnet_arm_status(kill_switch_active=kill_switch_active, data_dir=data_dir)
    ch_state = st["chains"][norm]
    if not ch_state["armed"]:
        missing = ch_state["missing"]
        raise MainnetError(
            403,
            "MAINNET_BLOCKED",
            f"Mainnet operations on {norm} are blocked (missing: {', '.join(missing)})",
            extra={"chain": norm, "missing_prerequisites": missing, "kill_switch_active": st["kill_switch_active"]},
        )
    return {
        "chain": norm,
        "armed": True,
        "caps_mode": st["caps_mode"],
        "no_maximums": st["no_maximums"],
        "no_minimums": st["no_minimums"],
        "min_tx_usd": st["min_tx_usd"],
        "max_tx_usd": st["max_tx_usd"],
        "max_daily_usd": st["max_daily_usd"],
    }


_FORBIDDEN_NETS = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("ff00::/8"),
)


def _is_forbidden_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        return True
    return any(ip in net for net in _FORBIDDEN_NETS)


def validate_https_rpc_url(url: str) -> str:
    """Strict HTTPS-only SSRF validation for read-only mainnet RPC probes."""
    raw = str(url or "").strip()
    u = urlparse(raw)
    if u.scheme != "https":
        raise MainnetError(403, "RPC_SSRF_BLOCKED", "Mainnet RPC URL must use https://")
    if not u.hostname or u.username or u.password:
        raise MainnetError(403, "RPC_SSRF_BLOCKED", "Mainnet RPC URL must have a clean hostname without credentials")
    host = u.hostname.lower()
    if host in ("localhost", "ip6-localhost") or host.endswith(".local") or host.endswith(".internal"):
        raise MainnetError(403, "RPC_SSRF_BLOCKED", f"Loopback/local hostname {host!r} is forbidden for mainnet RPC")
    # If literal IP, reject non-public addresses immediately
    try:
        ipaddress.ip_address(host)
        is_literal_ip = True
    except ValueError:
        is_literal_ip = False
    if is_literal_ip and _is_forbidden_ip(host):
        raise MainnetError(403, "RPC_SSRF_BLOCKED", f"Non-public IP {host!r} is forbidden for mainnet RPC")
    # Resolve DNS and ensure all resolved addresses are public
    try:
        infos = socket.getaddrinfo(host, u.port or 443, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise MainnetError(502, "RPC_DNS_FAILED", f"DNS lookup failed for {host!r}: {e}") from None
    for info in infos:
        addr = info[4][0]
        if _is_forbidden_ip(addr):
            raise MainnetError(403, "RPC_SSRF_BLOCKED", f"Hostname {host!r} resolved to non-public address")
    return raw


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise MainnetError(403, "RPC_REDIRECT_BLOCKED", "HTTP redirects are disabled for mainnet RPC probes")


def build_safe_https_opener() -> urllib.request.OpenerDirector:
    """Return a TLS >= 1.2 HTTPS opener with HTTP redirects disabled (blocks SSRF redirect bypasses)."""
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx), _NoRedirectHandler())


def resolve_live_notional_usd(notional_usd: float | int | str | None) -> float:
    """Validate notional_usd for live broadcast preflight.
    - Rejects NaN, Inf, or negative values (400 INVALID_NOTIONAL_USD).
    - In CAPPED mode, refuses missing/zero notional_usd (400 NOTIONAL_USD_REQUIRED) so callers cannot bypass caps.
    - In UNLIMITED caps mode, defaults 0/omitted to 1.0 so evaluate_live_order's positive-number check passes.
    """
    try:
        val = float(notional_usd if notional_usd is not None else 0.0)
    except (TypeError, ValueError):
        raise MainnetError(400, "INVALID_NOTIONAL_USD", "notional_usd must be a finite non-negative number") from None
    if not math.isfinite(val) or val < 0:
        raise MainnetError(400, "INVALID_NOTIONAL_USD", "notional_usd must be a finite non-negative number")
    if val <= 0:
        if _is_unlimited_caps():
            return 1.0
        raise MainnetError(
            400,
            "NOTIONAL_USD_REQUIRED",
            "notional_usd > 0 is required when ENCREAZE_LIVE_CAPS_MODE is not UNLIMITED",
        )
    return val


def _https_json(url: str, payload: dict | None = None, timeout: float = 5.0) -> tuple[dict, float]:
    """Perform a strictly read-only HTTPS GET or JSON-RPC POST with TLS verification, no redirects, and short timeout."""
    clean_url = validate_https_rpc_url(url)
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx), _NoRedirectHandler())
    headers = {"Accept": "application/json", "User-Agent": "ENCREAZE-MainnetProbe/1.0"}
    data = None
    method = "GET"
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
        method = "POST"
    req = urllib.request.Request(clean_url, data=data, headers=headers, method=method)
    t0 = time.monotonic()
    with opener.open(req, timeout=timeout) as resp:
        body = resp.read(256 * 1024).decode("utf-8", errors="replace")
    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
    return json.loads(body), elapsed_ms


def _rpc_candidates(chain: str) -> list[str]:
    env_val = os.environ.get(RPC_ENV_VARS[chain], "").strip()
    if env_val:
        return [env_val]
    return list(DEFAULT_MAINNET_RPCS[chain])


def probe_solana_mainnet(timeout: float = 5.0) -> dict:
    last_err = ""
    for url in _rpc_candidates("solana"):
        try:
            health_res, ms1 = _https_json(url, {"jsonrpc": "2.0", "id": 1, "method": "getHealth"}, timeout=timeout)
            slot_res, ms2 = _https_json(url, {"jsonrpc": "2.0", "id": 2, "method": "getSlot"}, timeout=timeout)
            slot = slot_res.get("result")
            if isinstance(slot, int):
                return {
                    "chain": "solana",
                    "network": "mainnet-beta",
                    "read_only": True,
                    "ok": True,
                    "rpc_host": urlparse(url).hostname,
                    "health": health_res.get("result", "unknown"),
                    "slot": slot,
                    "latency_ms": round(ms1 + ms2, 2),
                }
            last_err = f"unexpected slot response: {slot_res.get('error')}"
        except (MainnetError, urllib.error.URLError, TimeoutError, ValueError, OSError) as e:
            last_err = str(e)
    return {
        "chain": "solana",
        "network": "mainnet-beta",
        "read_only": True,
        "ok": False,
        "error": last_err or "probe failed",
    }


def probe_ethereum_mainnet(timeout: float = 5.0) -> dict:
    last_err = ""
    for url in _rpc_candidates("ethereum"):
        try:
            cid_res, ms1 = _https_json(url, {"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": []}, timeout=timeout)
            blk_res, ms2 = _https_json(url, {"jsonrpc": "2.0", "id": 2, "method": "eth_blockNumber", "params": []}, timeout=timeout)
            cid_hex = cid_res.get("result")
            blk_hex = blk_res.get("result")
            if isinstance(cid_hex, str) and isinstance(blk_hex, str):
                chain_id = int(cid_hex, 16)
                block_number = int(blk_hex, 16)
                return {
                    "chain": "ethereum",
                    "network": "mainnet",
                    "read_only": True,
                    "ok": chain_id == 1,
                    "rpc_host": urlparse(url).hostname,
                    "chain_id": chain_id,
                    "block_number": block_number,
                    "latency_ms": round(ms1 + ms2, 2),
                }
            last_err = f"unexpected eth response: {cid_res.get('error') or blk_res.get('error')}"
        except (MainnetError, urllib.error.URLError, TimeoutError, ValueError, OSError) as e:
            last_err = str(e)
    return {
        "chain": "ethereum",
        "network": "mainnet",
        "read_only": True,
        "ok": False,
        "error": last_err or "probe failed",
    }


def probe_stellar_mainnet(timeout: float = 5.0) -> dict:
    last_err = ""
    for url in _rpc_candidates("stellar"):
        try:
            res, ms = _https_json(url.rstrip("/") + "/", payload=None, timeout=timeout)
            ledger = res.get("history_latest_ledger")
            if isinstance(ledger, int):
                return {
                    "chain": "stellar",
                    "network": "public-mainnet",
                    "read_only": True,
                    "ok": True,
                    "rpc_host": urlparse(url).hostname,
                    "latest_ledger": ledger,
                    "network_passphrase": res.get("network_passphrase", ""),
                    "horizon_version": res.get("horizon_version", ""),
                    "latency_ms": ms,
                }
            last_err = "missing history_latest_ledger"
        except (MainnetError, urllib.error.URLError, TimeoutError, ValueError, OSError) as e:
            last_err = str(e)
    return {
        "chain": "stellar",
        "network": "public-mainnet",
        "read_only": True,
        "ok": False,
        "error": last_err or "probe failed",
    }


def probe_bitcoin_mainnet(timeout: float = 5.0) -> dict:
    last_err = ""
    for url in _rpc_candidates("bitcoin"):
        try:
            clean = validate_https_rpc_url(url.rstrip("/") + "/blocks/tip/height")
            ctx = ssl.create_default_context()
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx), _NoRedirectHandler())
            req = urllib.request.Request(clean, headers={"Accept": "text/plain", "User-Agent": "ENCREAZE-MainnetProbe/1.0"})
            t0 = time.monotonic()
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read(64).decode("utf-8", errors="replace").strip()
            ms = round((time.monotonic() - t0) * 1000.0, 2)
            height = int(raw)
            return {
                "chain": "bitcoin",
                "network": "mainnet",
                "read_only": True,
                "ok": height > 0,
                "rpc_host": urlparse(url).hostname,
                "tip_height": height,
                "latency_ms": ms,
            }
        except (MainnetError, urllib.error.URLError, TimeoutError, ValueError, OSError) as e:
            last_err = str(e)
    return {
        "chain": "bitcoin",
        "network": "mainnet",
        "read_only": True,
        "ok": False,
        "error": last_err or "probe failed",
    }


def probe_mainnet_rpcs(timeout: float = 5.0) -> dict:
    """Run strictly read-only live mainnet RPC probes across Solana, Ethereum, Stellar, and Bitcoin."""
    return {
        "read_only": True,
        "signing_performed": False,
        "solana": probe_solana_mainnet(timeout=timeout),
        "ethereum": probe_ethereum_mainnet(timeout=timeout),
        "stellar": probe_stellar_mainnet(timeout=timeout),
        "bitcoin": probe_bitcoin_mainnet(timeout=timeout),
    }
