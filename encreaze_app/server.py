"""ENCREAZE local HTTP server. Binds 127.0.0.1 only (anything else is refused). Serves the public landing page, the API docs page, signup/login,
the login-gated dashboard, and a small JSON API over encreaze_app.core.Encreaze. POSTs need JSON + the X-Encreaze header (blocks cross-site form posts);
the Host header must be a loopback name (blocks DNS rebinding). Sessions: HttpOnly SameSite=Strict cookie. No access log (nothing sensitive is logged)."""
from __future__ import annotations

import json
import mimetypes
import os
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
from urllib.parse import parse_qs, unquote, urlparse

from . import config as C
from . import interop as I
from .auth import COOKIE, SESSION_TTL, Auth, AuthError
from .core import Encreaze, SiteError, existing_ledgers, categories_view
from .accounts import AccountApps
from .zeropoint import (ZP, instilledInteroperability, zeropointAbilities, zeropointEncryption, zeropointIntelligence, zeropointLuck, zeropointReserve, zeropointReserves, zeropointShield, zeropoint_suite_status)
from . import ipfs_store as IPFS
from . import ux as UX
from . import paper_contracts as PC
from . import launch as LG
from . import noncustodial as NC
from . import guard as G
from .company import CompanyError, CompanyLedger
from . import visa_adapter as VISA  # t265u/t273u: Visa Developer mTLS adapter (NOT_CONNECTED by default)
from . import mainnet as MN        # t273u: multi-factor mainnet arming gate + read-only RPC probes
from . import live_trading as LT   # t273u: live trading controller + persistent emergency kill-switch
from . import mainnet_executors as MEX  # t291u: real multi-chain mainnet swap & transfer executors
from . import private_env as PE
from .aggregators import ReadOnlyAggregators
from . import migrations as MIG
from .sim_report import SimulationRunner
from .math_util import wide_calc
from . import db as DB
from . import testnet as TN

PUBLIC_PAGES = {"/": "index.html", "/index.html": "index.html", "/api-docs": "api.html", "/api.html": "api.html", "/login": "login.html", "/signup": "signup.html"}   # t229u: /explore (read-only browse) removed
GATED_PAGES = {"/dashboard": "dashboard.html", "/dashboard.html": "dashboard.html", "/testnet": "testnet.html", "/testnet.html": "testnet.html"}   # t244u
OWNER_PAGES = {"/manage-company": "manage-company.html", "/manage-company.html": "manage-company.html"}
DOCS = {"integration": C.API_DIR / "docs" / "INTEGRATION.md", "spec": C.API_DIR / "docs" / "SPEC.md", "readme": C.API_DIR / "README.md"}
PUBLIC_API = {"/api/health", "/api/auth/me"}   # t229u: the read-only browse mode (/explore + /api/public/*) was removed; everything else needs a login
DEFAULT_ACCOUNTS = C.ROOT / "accounts" / "users.json"
LOGO_NAME = re.compile(r"^logos/[A-Za-z0-9_-]{1,40}\.(png|json)$")   # t202u: locally saved official logos + their source manifest
REQUEST_TIMEOUT = 30                                                # seconds; a stalled client cannot hold a worker thread forever
SECURITY_HEADERS = {   # t219u: one dict, sent on every response and read back by the zeropointLuck interface score
    "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()", "Cross-Origin-Opener-Policy": "same-origin", "Cross-Origin-Resource-Policy": "same-origin"}
DYNAMIC_GET = ("/api/asset/<symbol>", "/api/receive/<asset>", "/api/interop/aggregate/<asset>", "/api/interop/locations/<asset>", "/api/simulation/report/<id>", "/api/ipfs/cat/<cid>")   # handled by prefix in do_GET


def chains_for(app: Encreaze) -> list:
    """t211u: in a logged-in account's views, the 'receive address on file' per chain is THAT account's own personal address (or none). The owner's
    shared Solana address is never shown as a logged-in account's receive address, so two accounts can never share a deposit address."""
    if not getattr(app, "personal", None):
        return I.CHAINS
    out = []
    for c in I.CHAINS:
        c = dict(c)
        own = app.own_address(c["id"]) if c.get("family") != "layer" else None
        c["receive_on_file"] = own
        c["receive_whose"] = "this account's own personal address" if own else "none generated for this chain (none is invented)"
        out.append(c)
    return out


def interop_info(app: Encreaze) -> dict:
    return {"name": "InstilledInteroperability", "mode": C.MODE,
            "what": ["assets are deposited by chain and routed to the asset's correct token address on that chain",
                     "tokens are deposited individually to their own token address (each asset's token address per chain is listed)",
                     "a deposit with no token address on that chain bounces (returned to sender) or is swapped to USDC at the live marketPrice and routed to USDC's address",
                     "principal protection is universal: any asset with a live marketPrice can be quoted under the existing rules (t185u settlement, $20 fee, USDY/USYC/OUSG/USDC backings)",
                     "swaps decipher multi-chain assets (USDC on Ethereum, BNB Chain, Solana, Cronos, Stellar, Arbitrum)",
                     "multi-chain + cross-chain registry with the Chainlink Runtime Environment as the routing / oracle layer",
                     "price aggregation across public exchange, DEX and oracle feeds: average price = marketPrice over the sources that responded"],
            "chains": chains_for(app), "usdc_locations": I.locations("USDC"), "integrations": I.INTEGRATIONS, "not_connected": I.NOT_CONNECTED,
            "chainlink_cre": {"role": "interoperability / oracle routing layer in this model", "live_cre": False,
                              "live_data_feeds": "Chainlink BTC/USD and ETH/USD Data Feeds are read live (eth_call latestRoundData) in the price aggregation",
                              "note": "no CRE workflow is deployed or connected; nothing is deployed"},
            "design_reference": "the pasted QuantumInstilledInteroperability Solidity contract is a design reference only; its mocked prices and mocked "
                                "market cap / supply are NOT used. Not deployed.",
            "records": app.interop.records()[-20:]}


CONTAINER_BIND_HOST = "0.0.0.0"


class BindRefused(SystemExit):
    """t265u: raised (exit) when a non-loopback bind is requested without the explicit container opt-in."""


def allowed_hosts_env() -> list:
    """Host names from ENCREAZE_ALLOWED_HOSTS (comma-separated, blanks dropped)."""
    return [h.strip() for h in os.environ.get("ENCREAZE_ALLOWED_HOSTS", "").split(",") if h.strip()]


def resolve_bind_host(host: str | None = None) -> str:
    """t265u opt-in container bind guard. Default is strictly 127.0.0.1. 0.0.0.0 is allowed ONLY when
    ENCREAZE_ALLOW_CONTAINER_BIND=1 is set AND ENCREAZE_ALLOWED_HOSTS is non-empty; every other host is refused."""
    host = (host or C.BIND_HOST).strip()
    if host == C.BIND_HOST:
        return host
    if host == CONTAINER_BIND_HOST:
        if os.environ.get("ENCREAZE_ALLOW_CONTAINER_BIND", "").strip() != "1":
            raise BindRefused("refusing to bind 0.0.0.0: container bind needs ENCREAZE_ALLOW_CONTAINER_BIND=1 (default stays 127.0.0.1)")
        if not allowed_hosts_env():
            raise BindRefused("refusing to bind 0.0.0.0: container bind needs a non-empty ENCREAZE_ALLOWED_HOSTS (Host-header allow-list)")
        return host
    raise BindRefused(f"refusing to bind {host}: ENCREAZE binds {C.BIND_HOST} only (or 0.0.0.0 with the container opt-in)")


def resolve_port(port: int | None = None) -> int:
    """t265u: explicit --port wins; otherwise Render's PORT env var; otherwise 8795."""
    if port is not None:
        return int(port)
    raw = os.environ.get("PORT", "").strip()
    if raw:
        if not raw.isdigit() or not (0 <= int(raw) <= 65535):
            raise SystemExit("refusing to start: PORT must be an integer between 0 and 65535")
        return int(raw)
    return C.DEFAULT_PORT


def make_server(app, port: int = C.DEFAULT_PORT, host: str = C.BIND_HOST, auth: Auth | None = None, require_login: bool = True, secure_cookies: bool = False,
                ops_dir=None, limits: dict | None = None):
    """app: an AccountApps pool (t205u: each logged-in account gets its OWN Encreaze over its own ledger directory, so one account can never see or
    change another's balance), or a single Encreaze (legacy / unit tests, require_login=False)."""
    host = resolve_bind_host(host)     # t265u: 127.0.0.1 by default; 0.0.0.0 only with the explicit container opt-in
    auth = auth or Auth(DEFAULT_ACCOUNTS)
    pool = app if isinstance(app, AccountApps) else None
    env_sec = os.environ.get("ENCREAZE_COOKIE_SECURE", "").strip().lower() in ("1", "true", "yes")
    secure_cookies = bool(secure_cookies or env_sec)     # t254u (audit L-5): --secure-cookies or ENCREAZE_COOKIE_SECURE=1
    sec = "; Secure" if secure_cookies else ""
    # t227u launch candidate: per-visitor rate limits, pause switch (circuit breaker), local monitor, HSTS only over HTTPS
    lims = {"account_live": LG.ACCOUNT_LIVE_LIMIT, "anon_api": LG.ANON_API_LIMIT, "auth": LG.AUTH_LIMIT, "account_write": LG.ACCOUNT_WRITE_LIMIT, **(limits or {})}
    lim_acct, lim_anon, lim_auth, lim_write = (LG.RateLimiter(*lims[k]) for k in ("account_live", "anon_api", "auth", "account_write"))
    monitor, breaker = LG.Monitor(ops_dir), LG.Breaker(ops_dir)
    extra_headers = {"Strict-Transport-Security": LG.HSTS} if secure_cookies else {}

    def A(user) -> Encreaze:
        if pool is None:
            return app
        if not user:
            raise SiteError(401, "LOGIN_REQUIRED", "log in at /login")
        a = pool.for_account(auth.account_id(user))
        a.set_personal(auth.personal_wallet(user) or {"status": "not_created"})     # t228u: the browser-created wallet (public only), or none yet
        return a

    def wl(user):
        return auth.wallets(user) if user else {}

    def acct_of(user):
        try:
            return auth.account_id(user) if (user and pool is not None) else None
        except Exception:  # noqa: BLE001
            return None

    def priv_change(user, what, result, chain=None):
        """t227u: a privilege change (wallet link added / removed) is written to the local monitor: account id + chain name only."""
        monitor.event("privilege_change", reason=what, account=acct_of(user), chain=str(chain or "")[:20] or None)
        return result

    def farm_approve(b, user):
        """t227u: positions over the approval threshold are approved by the operator at this computer (./encreaze approve-position), never by the
        account that opened them. Single-app mode (no accounts: the local operator is the only user) keeps the direct approval."""
        if pool is None:
            return A(user).farm_approve(b)
        A(user)
        monitor.event("unusual_activity", reason="self-approval attempt refused (operator approves)", account=acct_of(user), route="/api/farm/approve", status=403)
        raise SiteError(403, "OPERATOR_APPROVAL_REQUIRED", LG.PLAIN["OPERATOR_APPROVAL_REQUIRED"])

    def account_wallet(user):
        if pool is None:
            return {"personal_wallet": None, "note": "no account (single-app mode)"}
        if not user:
            raise SiteError(401, "LOGIN_REQUIRED", "log in at /login")
        w = auth.personal_wallet(user)
        from . import hdwallet as H
        return {"personal_wallet": w, "status": "registered" if w else "not_created", "custody": "noncustodial",
                "next_step": None if w else "create your wallet in this browser (Dashboard > Your wallet). Your keys are created and kept by you.",
                "chain_addresses": (w or {}).get("chain_addresses"), "asset_addresses_count": len((w or {}).get("asset_addresses") or []),
                "not_generated": H.SKIPPED_CHAINS,
                "security": {"custody": "NONCUSTODIAL: you hold the keys. The wallet is created in your browser (web/static/ncwallet.js); the server never "
                                        "creates, receives, stores, logs or returns a private key, seed or recovery phrase",
                             "generator": "your browser: crypto.getRandomValues 64-byte seed -> BIP32/BIP44 secp256k1 (EVM keccak-256, Bitcoin SHA-256 + RIPEMD160) "
                                          "and SLIP-0010 ed25519 (Solana, Stellar, Pi)",
                             "backup": "an encrypted file your browser makes (PBKDF2-SHA256 600,000 iterations -> AES-256-GCM, your passphrase) and downloads; "
                                       "it is never uploaded. ENCREAZE cannot recover a lost backup",
                             "proof": "an ed25519 signature by your Solana chain address over a one-time challenge",
                             "stored_on_server": "public addresses and public derivation paths only",
                             "unique": "checked against every address any account registered, the owner and desk addresses, project registries and connected wallets"},
                "mode": C.MODE}

    def wallet_specs(user):
        A(user)
        from . import hdwallet as H
        sp = H.specs()
        return {"specs": [{k: x[k] for k in ("id", "kind", "path", "role", "chain", "symbol") if k in x} for x in sp], "count": len(sp),
                "note": "public derivation paths. Your browser derives one public address per id from a seed it creates and keeps; send back {id, address} only."}

    def wallet_register(b, user):
        A(user)
        res = auth.register_wallet(user, b)
        monitor.event("privilege_change", reason="noncustodial wallet registered (public addresses)", account=acct_of(user))
        return {"registered": True, "stored": "public addresses only", "personal_wallet": res}

    get_routes = {
        "/api/overview": lambda q, u: A(u).overview(wl(u)),
        "/api/token": lambda q, u: A(u).token_info(),
        "/api/protection": lambda q, u: A(u).protection(),
        "/api/protection/backings": lambda q, u: A(u).backings(),
        "/api/optimizer": lambda q, u: A(u).optimizer(),
        "/api/farm": lambda q, u: A(u).farm_positions(),
        "/api/reserves": lambda q, u: A(u).reserves(),
        "/api/activity": lambda q, u: {"activity": A(u).activity()},
        "/api/ecosystem": lambda q, u: {"existing_ledgers": existing_ledgers(), "site_ledgers": A(u).verify(), "account": A(u).account},
        "/api/endpoints": lambda q, u: {"endpoints": A(u).endpoints(), "how_to_run": "./pbot-api serve --port <free port>   (from the pbot-api project folder; 127.0.0.1 only)"},
        "/api/health": lambda q, u: {
            "status": "ok", "mode": (os.environ.get("ENCREAZE_MODE", C.MODE) or C.MODE).strip().upper(), "bind": C.BIND_HOST, "site": C.SITE,
            "paper_actions_paused": bool(breaker.state().get("paused")),
            "ipfs_multi_tier": True,
            "db_backend": ("combined" if hasattr(tdb, "pg") and hasattr(tdb, "sqlite") and hasattr(tdb, "ipfs_db") else ("ipfs" if hasattr(tdb, "ipfs_store") and hasattr(tdb, "mirror") else ("postgresql" if hasattr(tdb, "dsn_redacted") else "sqlite"))),
            "storage_tiers": {
                "postgres": bool(hasattr(tdb, "pg") or hasattr(tdb, "dsn_redacted")),
                "sqlite": bool(hasattr(tdb, "sqlite") or hasattr(tdb, "mirror") or hasattr(tdb, "conn")),
                "ipfs": bool(hasattr(tdb, "ipfs_db") or hasattr(tdb, "ipfs_store") or ipfs_store is not None),
            },
            "subsystems": {
                "luck": zeropointLuck.mode,
                "encryption": zeropointEncryption.cipher,
                "shield": zeropointShield.status()["principal_protection"],
                "intelligence": "real-data",
            },
        },
        "/api/interop": lambda q, u: interop_info(A(u)),
        "/api/account-wallet": lambda q, u: account_wallet(u),
        "/api/wallet/specs": lambda q, u: wallet_specs(u),
        "/api/wallets": lambda q, u: {"wallets": wl(u), "chains": chains_for(A(u)) if (u and pool is not None) else list(I.CHAINS), "stored": "public addresses only"},
        "/api/auth/me": lambda q, u: {"logged_in": bool(u), "email": u, "is_owner": auth.is_owner(u), "account": (auth.account_id(u) if (u and pool is not None) else None), "zeropoint_encryption": auth.encryption_status()["enabled"], "account_addresses": (auth.account_addresses(u) if u else None)},
        "/api/account/addresses": lambda q, u: {"email": u, "account": (auth.account_id(u) if (u and pool is not None) else None), **(auth.account_addresses(u) or {}), "stored": "public addresses exposed; private keys encrypted at rest via zeropointEncryption AES-256-GCM"},
    }
    post_routes = {
        "/api/receive": lambda b, u: A(u).record_receive(b),
        "/api/send": lambda b, u: A(u).send(b),
        "/api/swap": lambda b, u: A(u).swap(b),
        "/api/farm/deposit": lambda b, u: A(u).farm_deposit("farm", b),
        "/api/stake/deposit": lambda b, u: A(u).farm_deposit("stake", b),
        "/api/farm/withdraw": lambda b, u: A(u).farm_withdraw(b),
        "/api/farm/accrue": lambda b, u: A(u).farm_accrue(b),
        "/api/farm/approve": lambda b, u: farm_approve(b, u),
        "/api/protection/enable": lambda b, u: A(u).protection_enable(b),
        "/api/protection/interest": lambda b, u: A(u).lot_interest(b),
        "/api/optimizer/deposit": lambda b, u: A(u).optimizer_deposit(b),
        "/api/optimizer/use": lambda b, u: A(u).optimizer_use(b),
        "/api/interop/route": lambda b, u: A(u).interop_route(b, {k: v["address"] for k, v in wl(u).items()}),
        "/api/interop/protection-quote": lambda b, u: A(u).interop_protection(b),
        "/api/wallet/challenge": lambda b, u: (A(u), auth.wallet_challenge(u))[1],
        "/api/wallet/register": lambda b, u: wallet_register(b, u),
        "/api/wallet/verify": lambda b, u: (A(u), auth.verify_wallet(u, b))[1],
        "/api/wallets/connect": lambda b, u: priv_change(u, "wallet connected", auth.connect_wallet(u, b), b.get("chain")),
        "/api/wallets/disconnect": lambda b, u: priv_change(u, "wallet disconnected", auth.disconnect_wallet(u, str(b.get("chain", ""))), b.get("chain")),
    }
    # t222u: read-only browse before login (no account data) + PAPER ghostSign approvals + paper contract previews
    public_prices = (lambda: pool.prices) if pool is not None else (lambda: app.prices)
    def defi_positions(u):
        """t232u: Zerion (read-only source) positions for THIS account's own registered public addresses: Solana (all positions) and the EVM chain
        address (Robinhood Chain DeFi positions). No wallet registered = nothing queried. Not added into the ENCREAZE balance."""
        from .zerion import Zerion
        app_ = A(u)
        addrs = [x for x in ((app_.personal or {}).get("solana"), (app_.personal or {}).get("evm")) if x]
        z = Zerion()
        return {"source": "Zerion API (read-only)", "mode": C.MODE, "counted_in_balance": False,
                "wallets": [z.positions(x) for x in addrs],
                "note": "no ENCREAZE wallet registered for this account: nothing was queried" if not addrs else "Zerion's own values; a failed call says unavailable"}
    get_routes["/api/defi-positions"] = lambda q, u: defi_positions(u)
    get_routes["/api/contracts"] = lambda q, u: (A(u), PC.describe())[1]     # t229u: the paper contracts list (login; was /api/public/contracts)
    get_routes["/api/ghostsign"] = lambda q, u: UX.GHOST.approvals(A(u))
    post_routes["/api/ghostsign"] = lambda b, u: UX.GHOST.approve(A(u), b)

    def contract_preview(b, u):
        A(u)                                                    # login required (gated route); the preview records nothing
        c = PC.CONTRACTS.get(str(b.get("contract") or ""))
        if c is None:
            raise SiteError(404, "UNKNOWN_CONTRACT", "contract must be cheesepizzacheesecake, ethereumLoss, or encreazeReserves")
        from .core import dec
        dec(b.get("units"), "units")                           # validate before any live price call
        if c["name"] == "encreazeReserves":
            return PC.preview(c["name"], b.get("units"), {"status": "ok", "usd": "1"})
        return PC.preview(c["name"], b.get("units"), public_prices().spot(c["source_asset"]))
    post_routes["/api/contracts/preview"] = contract_preview

    # t233u: xStocks on every chain + cross-chain paper swaps / deposits / contract deposits (USDC is the common denominator). Login required.
    def _q1(q, name, default=""):
        v = (q or {}).get(name)
        return str(v[0] if isinstance(v, list) and v else (v if isinstance(v, str) else default))[:60]

    def xchain_chains(u):
        A(u)
        from . import xchain as X
        return {"chains": X.chains_summary(), "common_denominator": "USDC", "catalog": X._load()["xmeta"], "existing_assets_source": X._load()["mmeta"], "mode": C.MODE}

    def xchain_assets(q, u):
        A(u)
        from . import xchain as X
        try:
            lim, off = int(_q1(q, "limit", "25") or 25), int(_q1(q, "offset", "0") or 0)
        except ValueError:
            raise SiteError(400, "BAD_REQUEST", "limit and offset must be whole numbers") from None
        kind = _q1(q, "kind")
        if kind not in ("", "xstock", "asset"):
            raise SiteError(400, "BAD_REQUEST", "kind must be xstock or asset")
        return X.search(_q1(q, "q"), _q1(q, "chain").lower(), kind, lim, off)
    get_routes["/api/xchain/chains"] = lambda q, u: xchain_chains(u)
    get_routes["/api/xchain/assets"] = xchain_assets
    get_routes["/api/xchain/asset"] = lambda q, u: A(u).xchain_asset(_q1(q, "symbol"))
    get_routes["/api/xchain/positions"] = lambda q, u: A(u).xchain_positions()
    get_routes["/api/ghosttransfer"] = lambda q, u: UX.GHOST_TRANSFER.net(A(u))      # t236u: paper ghostTransfer records + net view (nothing settled)
    from . import deploy_ghost as DG
    deploy = DG.DeployGhost(ops_dir)                 # t238u: deployment readiness + paper ghostSign / ghostTransfer (read-only here; recording is operator-only)
    def deploy_readiness(u):
        A(u)
        return {**deploy.plan(lambda sym: public_prices().spot(sym)), "recorded": deploy.summary(),
                "how_to_record": "operator terminal only: ./encreaze deploy-ghost --record (paper records; nothing is deployed)"}
    get_routes["/api/deploy/readiness"] = lambda q, u: deploy_readiness(u)
    post_routes["/api/xchain/swap"] = lambda b, u: A(u).xchain_swap(b)
    post_routes["/api/xchain/deposit"] = lambda b, u: A(u).xchain_deposit(b)
    post_routes["/api/contracts/deposit"] = lambda b, u: A(u).contract_deposit(b)

    # t240u: owner-only Manage Company (owner account from ENCREAZE_OWNER_EMAIL), read-only DEX aggregators, migrations dry-run, async simulationReport, wide-range math, encryption status
    company_root = (pool.root.parent if pool is not None else app.dir)
    company = CompanyLedger(company_root)

    def _owner_account_resolver(email):
        """t288u: look up the configured owner account (read-only apart from lazy address provisioning) for interest-allocation attribution."""
        if pool is None or not email:
            return None
        try:
            users = auth._load().get("users", {})
        except Exception:
            return None
        if email not in users:
            return {"account_id": None, "addresses": None}
        return {"account_id": auth.account_id(email), "addresses": auth.account_addresses(email)}

    company.owner_resolver = _owner_account_resolver
    aggs = ReadOnlyAggregators()
    sim_runner = SimulationRunner()

    def require_owner(u):
        if require_login and not u:
            raise SiteError(401, "LOGIN_REQUIRED", "log in at /login")
        if not auth.is_owner(u):
            monitor.event("unusual_activity", reason="non-owner attempted Manage Company access", account=acct_of(u), status=403)
            raise SiteError(403, "OWNER_ONLY", "Manage Company is restricted to the owner & founder account only")
        return u

    _live_data_dir = Path(auth.path).parent.parent / "data"

    def _ve(fn):
        try:
            return fn()
        except VISA.VisaAdapterError as e:
            raise SiteError(e.status, e.code, e.message) from None

    def _le(fn):
        try:
            return fn()
        except (LT.LiveTradingError, MN.MainnetError) as e:
            raise SiteError(e.status, e.code, e.message, e.extra) from None

    def _mainnet_readiness(q, u):
        require_owner(u)
        probe_flag = (_q1(q, "probe", "0") or "0").lower() in ("1", "true", "yes")
        out = {
            "mainnet": MN.mainnet_arm_status(data_dir=_live_data_dir),
            "live_trading": LT.live_trading_status(data_dir=_live_data_dir),
            "executors": MEX.executors_status(),
            "visa": VISA.status(data_dir=_live_data_dir),
            "private_env": PE.private_env_status(),
        }
        if probe_flag:
            out["rpc_probes"] = MN.probe_mainnet_rpcs()
        return out

    def _live_kill_switch(b, u):
        require_owner(u)
        action = str((b or {}).get("action") or "engage").strip().lower()
        actor = acct_of(u) or "owner"
        if action == "engage":
            reason = str((b or {}).get("reason") or "owner emergency halt").strip()
            ks = LT.engage_kill_switch(reason=reason, actor=actor, data_dir=_live_data_dir)
        elif action == "disengage":
            ks = _le(lambda: LT.disengage_kill_switch(actor=actor, data_dir=_live_data_dir))
        elif action == "status":
            ks = LT.kill_switch_status(data_dir=_live_data_dir)
        else:
            raise SiteError(400, "INVALID_ACTION", "action must be one of: engage, disengage, status")
        st = LT.live_trading_status(data_dir=_live_data_dir)
        return {"action": action, "kill_switch": ks, "live_trading_armed": st["armed"], "mainnet_writes_blocked": not st["armed"]}

    def _live_preflight(b, u):
        require_owner(u)
        actor = acct_of(u) or "owner"
        return _le(lambda: LT.evaluate_live_order(b or {}, actor=actor, data_dir=_live_data_dir))

    def _visa_probe(q, u):
        require_owner(u)
        return _ve(lambda: VISA.probe_helloworld(data_dir=_live_data_dir))

    get_routes["/api/company/overview"] = lambda q, u: (require_owner(u), company.overview())[1]
    get_routes["/api/company/visa"] = lambda q, u: (require_owner(u), {"visa": VISA.status(data_dir=_live_data_dir), "private_env": PE.private_env_status()})[1]
    get_routes["/api/company/visa/probe"] = _visa_probe
    get_routes["/api/mainnet/readiness"] = _mainnet_readiness
    post_routes["/api/live/kill-switch"] = _live_kill_switch
    post_routes["/api/live/preflight"] = _live_preflight

    def _me(fn):
        try:
            return fn()
        except (MEX.MainnetExecutorError, LT.LiveTradingError, MN.MainnetError) as e:
            raise SiteError(e.status, e.code, e.message, getattr(e, "extra", None)) from None

    def _mainnet_quote(b, u):
        require_owner(u)
        return _me(lambda: MEX.quote_mainnet(b or {}))

    def _mainnet_swap(b, u):
        require_owner(u)
        payload = dict(b or {})
        addrs = auth.account_addresses(u)
        want_sign = not bool(payload.get("noncustodial", False)) and (bool(payload.get("sign", False)) or (bool(payload.get("broadcast", False)) and not bool(payload.get("dry_run", True))))
        keys = auth.unseal_account_keys(u) if want_sign else None
        actor = acct_of(u) or "owner"
        return _me(lambda: MEX.execute_mainnet_swap(payload, account_addresses=addrs, unsealed_keys=keys, actor=actor, data_dir=_live_data_dir))

    def _mainnet_transfer(b, u):
        require_owner(u)
        payload = dict(b or {})
        addrs = auth.account_addresses(u)
        want_sign = not bool(payload.get("noncustodial", False)) and (bool(payload.get("sign", False)) or (bool(payload.get("broadcast", False)) and not bool(payload.get("dry_run", True))))
        keys = auth.unseal_account_keys(u) if want_sign else None
        actor = acct_of(u) or "owner"
        return _me(lambda: MEX.execute_mainnet_transfer(payload, account_addresses=addrs, unsealed_keys=keys, actor=actor, data_dir=_live_data_dir))

    def _mainnet_buy(b, u):
        require_owner(u)
        payload = dict(b or {})
        addrs = auth.account_addresses(u)
        want_sign = not bool(payload.get("noncustodial", False)) and (bool(payload.get("sign", False)) or (bool(payload.get("broadcast", False)) and not bool(payload.get("dry_run", True))))
        keys = auth.unseal_account_keys(u) if want_sign else None
        actor = acct_of(u) or "owner"
        return _me(lambda: MEX.execute_mainnet_buy(payload, account_addresses=addrs, unsealed_keys=keys, actor=actor, data_dir=_live_data_dir))

    def _mainnet_sell(b, u):
        require_owner(u)
        payload = dict(b or {})
        addrs = auth.account_addresses(u)
        want_sign = not bool(payload.get("noncustodial", False)) and (bool(payload.get("sign", False)) or (bool(payload.get("broadcast", False)) and not bool(payload.get("dry_run", True))))
        keys = auth.unseal_account_keys(u) if want_sign else None
        actor = acct_of(u) or "owner"
        return _me(lambda: MEX.execute_mainnet_sell(payload, account_addresses=addrs, unsealed_keys=keys, actor=actor, data_dir=_live_data_dir))

    def _mainnet_mint_plan(b, u):
        require_owner(u)
        addrs = auth.account_addresses(u)
        return _me(lambda: MEX.plan_mainnet_mint(b or {}, account_addresses=addrs))

    post_routes["/api/mainnet/quote"] = _mainnet_quote
    post_routes["/api/mainnet/swap"] = _mainnet_swap
    post_routes["/api/mainnet/transfer"] = _mainnet_transfer
    post_routes["/api/mainnet/buy"] = _mainnet_buy
    post_routes["/api/mainnet/sell"] = _mainnet_sell
    post_routes["/api/mainnet/mint/plan"] = _mainnet_mint_plan
    get_routes["/api/company/ledger"] = lambda q, u: (require_owner(u), company.ledger())[1]
    def _company_action(b, u):
        require_owner(u)
        body = dict(b or {})
        res = company.action(body)
        if body.get("kind") == "transfer" and body.get("address_to") and body.get("execute_onchain"):
            addrs = auth.account_addresses(u)
            dry = bool(body.get("dry_run", True))
            bcast = bool(body.get("broadcast", False)) and not dry
            keys = auth.unseal_account_keys(u) if (bcast or body.get("sign")) and not body.get("noncustodial") else None
            onchain = _me(lambda: MEX.execute_mainnet_transfer({
                "chain": body.get("address_chain") or body.get("chain") or "solana",
                "asset": body.get("asset") or body.get("address_asset") or "",
                "amount": body.get("onchain_amount") or body.get("amount"),
                "to_address": body.get("address_to"),
                "from_address": body.get("from_address"),
                "notional_usd": body.get("amount_usd") or 0,
                "dry_run": dry,
                "broadcast": bcast,
                "noncustodial": bool(body.get("noncustodial", False)),
            }, account_addresses=addrs, unsealed_keys=keys, actor=acct_of(u) or "owner", data_dir=_live_data_dir))
            res = {**res, "onchain_execution": onchain}
        return res

    post_routes["/api/company/action"] = _company_action
    post_routes["/api/company/distribute-yield"] = lambda b, u: (require_owner(u), company.distribute_yield(b))[1]

    get_routes["/api/aggregators/quotes"] = lambda q, u: (A(u), aggs.summary())[1]

    # t244u: relational msg.sender / node database (SQLite WAL) + real TESTNET engine (Stellar Testnet, Solana Devnet, Ethereum Sepolia). Mainnet BLOCKED.
    _acct_path = Path(auth.path)
    _base = _acct_path.parent.parent
    tdb = DB.open_db(_base / "data" / "encreaze.db", key_dir=_acct_path.parent)
    auth.attach_db(tdb)
    tengine = TN.TestnetEngine(tdb, keys_path=_acct_path.parent / ".testnet-keys.json",
                               ledger_root=(pool.root.parent if pool is not None else Path(getattr(app, "dir", C.DEFAULT_LEDGER_DIR))),
                               accounts_file=_acct_path)
    ipfs_store = getattr(tdb, "ipfs_store", None) or IPFS.IpfsStore(tdb, key_dir=_acct_path.parent)
    try:
        tengine.backfill_senders()
    except Exception:  # noqa: BLE001
        pass

    def _te(fn):
        try:
            return fn()
        except TN.TestnetError as e:
            raise SiteError(e.status, e.code, e.message, e.extra) from None

    def _sync_sender(u):
        if u and pool is not None:
            try:
                tengine.note_account_wallets(auth.account_id(u), auth.personal_wallet(u), auth.wallets(u))
            except Exception:  # noqa: BLE001
                pass

    def db_status(q, u):
        A(u)
        _sync_sender(u)
        st = tdb.status()
        agg = ipfs_store.aggregate_status(db_status=st, nodes=tdb.nodes(), company_overview=company.overview())
        return {**st, "mode": TN.MODE, "mainnet": "BLOCKED", "ipfs": {
            "overall_health": agg["overall_health"],
            "redundancy_count": agg["redundancy_count"],
            "spof_free": agg["spof_free"],
            "active_storage_tiers": agg["active_storage_tiers"],
            "kubo": agg["kubo"],
        }}

    def db_senders(q, u):
        A(u)
        _sync_sender(u)
        owner = bool(auth.is_owner(u)) or pool is None
        aid = acct_of(u)
        address, chain = _q1(q, "address") or None, _q1(q, "chain") or None
        rows = tdb.senders(account_id=None if owner else (aid or "-"), address=address, chain=chain, include_all=owner)
        if not owner:
            rows = rows + [r for r in tdb.senders(include_all=True, address=address, chain=chain) if r.get("account_id") == "testnet-desk"]
        return {"mode": TN.MODE, "scope": "owner: every msg.sender" if owner else "this account's msg.senders + the public testnet desk addresses",
                "count": len(rows), "senders": rows, "lookup": {"address": address, "chain": chain}}

    def db_nodes(q, u):
        A(u)
        rows = tdb.nodes()
        return {"mode": TN.MODE, "mainnet": "BLOCKED", "count": len(rows), "nodes": rows, "note": "stored telemetry from the last live probe (POST /api/db/nodes/probe)"}

    def db_nodes_probe(b, u):
        A(u)
        _te(lambda: TN.guard_network(b))
        rows = tengine.probe_nodes()
        return {"mode": TN.MODE, "mainnet": "BLOCKED", "probed": len(rows), "nodes": rows}

    def _tx_scope(u):
        """t248u (audit M-2): the owner sees every testnet transaction; any other account sees only rows recorded under its own account_id."""
        owner = bool(auth.is_owner(u)) or pool is None
        return owner, (None if owner else (acct_of(u) or "-"))

    def db_transactions(q, u):
        A(u)
        owner, aid = _tx_scope(u)
        rows = tdb.transactions(chain=_q1(q, "chain") or None, msg_sender=_q1(q, "msg_sender") or None, status=_q1(q, "status") or None,
                                limit=int(_q1(q, "limit") or 200) if str(_q1(q, "limit") or "200").isdigit() else 200, account_id=aid)
        return {"mode": TN.MODE, "scope": "owner: every testnet transaction" if owner else "this account's own testnet transactions only",
                "count": len(rows), "transactions": rows}

    def db_ledger_index(q, u):
        A(u)
        owner = bool(auth.is_owner(u)) or pool is None
        aid = None if owner else (acct_of(u) or "-")
        rows = tdb.ledger_index(account_id=aid, msg_sender=_q1(q, "msg_sender") or None)
        return {"mode": TN.MODE, "count": len(rows), "entries": rows}

    def db_ledger_index_sync(b, u):
        """t254u (audit L-2): explicit POST route to re-index ledger JSONL files into the database."""
        A(u)
        indexed = tengine.index_ledgers()
        return {"mode": TN.MODE, "indexed": indexed}

    def testnet_status(q, u):
        A(u)
        _sync_sender(u)
        return tengine.status(probe=_q1(q, "probe", "1") != "0")

    def require_desk_owner(u):
        """t248u (audit M-1): signing with the shared testnet desk keys is restricted to the owner account."""
        if require_login and not u:
            raise SiteError(401, "LOGIN_REQUIRED", "log in at /login")
        if pool is not None and not auth.is_owner(u):
            monitor.event("unusual_activity", reason="non-owner attempted shared testnet desk signing", account=acct_of(u), status=403)
            raise SiteError(403, "OWNER_ONLY", "shared testnet desk trade signing is restricted to the owner account only")
        return u

    def testnet_trade(b, u):
        A(u)
        _te(lambda: TN.guard_network(b))
        require_desk_owner(u)
        return _te(lambda: tengine.trade(b, acct_of(u) or "testnet-desk"))

    def testnet_quote(b, u):
        A(u)
        def go():
            TN.guard_network(b)
            return tengine.quote(TN.norm_chain(b.get("chain")), str(b.get("amount", "1")))
        return _te(go)

    def testnet_txs(q, u):
        A(u)
        _te(lambda: TN.guard_network(q))
        owner, aid = _tx_scope(u)
        rows = tdb.transactions(chain=(TN.CHAIN_ALIASES.get(_q1(q, "chain").lower()) if _q1(q, "chain") else None), msg_sender=_q1(q, "msg_sender") or None,
                                status=_q1(q, "status") or None, account_id=aid)
        confirmed = tdb.confirmed_counts() if owner else {}
        if not owner:
            for r in rows:
                if r.get("status") == "confirmed" and r.get("tx_hash"):
                    confirmed[r["chain"]] = confirmed.get(r["chain"], 0) + 1
        return {"mode": TN.MODE, "mainnet": "BLOCKED", "scope": "owner: every testnet transaction" if owner else "this account's own testnet transactions only",
                "count": len(rows), "confirmed": confirmed, "transactions": rows}

    def testnet_sepolia_check(q, u):
        A(u)
        return tengine.sepolia_selfcheck()

    get_routes["/api/db/status"] = db_status
    get_routes["/api/db/senders"] = db_senders
    get_routes["/api/db/nodes"] = db_nodes
    post_routes["/api/db/nodes/probe"] = db_nodes_probe
    get_routes["/api/db/transactions"] = db_transactions
    try:
        tengine.index_ledgers()
    except Exception:  # noqa: BLE001
        pass
    get_routes["/api/db/ledger-index"] = db_ledger_index
    post_routes["/api/db/ledger-index"] = db_ledger_index_sync
    get_routes["/api/testnet/status"] = testnet_status
    post_routes["/api/testnet/trade"] = testnet_trade
    post_routes["/api/testnet/quote"] = testnet_quote
    get_routes["/api/testnet/transactions"] = testnet_txs
    get_routes["/api/testnet/sepolia-check"] = testnet_sepolia_check

    # t255u / t256u: resilient multi-tier IPFS + DB aggregation endpoints (no single point of failure)
    def _ie(fn):
        try:
            return fn()
        except IPFS.IpfsError as e:
            raise SiteError(e.status, e.code, e.message, e.extra) from None

    def ipfs_status_route(q, u):
        A(u)
        return ipfs_store.aggregate_status(db_status=tdb.status(), nodes=tdb.nodes(), company_overview=company.overview())

    def ipfs_snapshots_route(q, u):
        A(u)
        owner = bool(auth.is_owner(u)) or pool is None
        aid = None if owner else (acct_of(u) or "-")
        snap_type = _q1(q, "snapshot_type") or None
        rows = tdb.list_ipfs_snapshots(account_id=aid, snapshot_type=snap_type)
        return {
            "mode": C.MODE,
            "mainnet": "BLOCKED",
            "scope": "owner: all IPFS snapshots" if owner else "this account's own IPFS snapshots only",
            "count": len(rows),
            "snapshots": rows,
        }

    def ipfs_snapshot_post(b, u):
        require_owner(u)
        snap_type = str(b.get("snapshot_type") or "nodes_senders").strip()
        # t260u (L-2): sensitive scopes default to encrypt=True; explicit encrypt: false is rejected (400 ENCRYPTION_REQUIRED)
        sensitive = IPFS.is_sensitive_scope(snap_type, b.get("payload") if isinstance(b.get("payload"), dict) else None)
        if "encrypt" in b and b.get("encrypt") is not None:
            encrypt = b.get("encrypt")
            if isinstance(encrypt, str):
                encrypt = encrypt.strip().lower() not in ("0", "false", "no", "off", "")
            else:
                encrypt = bool(encrypt)
            if sensitive and not encrypt:
                raise SiteError(400, "ENCRYPTION_REQUIRED",
                                "sensitive snapshots (reserves/company/accounts/treasury) must be AES-256-GCM encrypted; encrypt: false is refused")
        else:
            encrypt = bool(sensitive)
        aid = acct_of(u) or "owner"
        if snap_type == "nodes_senders":
            payload = {
                "snapshot_type": "nodes_senders",
                "mode": C.MODE,
                "mainnet": "BLOCKED",
                "db": tdb.status(),
                "nodes": tdb.nodes(),
                "senders": tdb.senders(include_all=True),
            }
        elif snap_type == "reserves":
            payload = {
                "snapshot_type": "reserves",
                "mode": C.MODE,
                "mainnet": "BLOCKED",
                "company_overview": company.overview(),
                "zeropointReserve": zeropointReserve.status(company_overview=company.overview()),
                "zeropointReserves": zeropointReserves.status(company_overview=company.overview()),
            }
        elif snap_type == "manifest":
            from . import release as REL
            payload = {
                "snapshot_type": "manifest",
                "mode": C.MODE,
                "manifest": REL.check(),
            }
        elif snap_type == "custom":
            custom = b.get("payload")
            if not isinstance(custom, dict):
                raise SiteError(400, "BAD_REQUEST", "custom snapshot requires a JSON object in 'payload'")
            payload = custom
        else:
            raise SiteError(400, "BAD_REQUEST", "snapshot_type must be nodes_senders, reserves, manifest, or custom")
        return _ie(lambda: ipfs_store.pin_snapshot(payload, snapshot_type=snap_type, account_id=aid, encrypt=encrypt))

    get_routes["/api/ipfs/status"] = ipfs_status_route
    get_routes["/api/ipfs/snapshots"] = ipfs_snapshots_route
    post_routes["/api/ipfs/snapshot"] = ipfs_snapshot_post

    def migrations_route(q, u):
        A(u)
        return MIG.readiness(deploy.summary(), auth.encryption_status(), testnet_evidence=testnet_evidence())

    def testnet_evidence():
        st = tdb.status()
        return {"db": st, "nodes": tdb.nodes(), "confirmed": tdb.confirmed_counts(),
                "confirmed_transactions": [{k: t.get(k) for k in ("chain", "network", "tx_hash", "explorer_url", "block_or_slot", "status", "kind")}
                                           for t in tdb.transactions(status="confirmed", limit=50)]}
    get_routes["/api/migrations/readiness"] = migrations_route

    # t244u: keep msg_senders current whenever an account registers, re-verifies, connects or disconnects a public wallet address
    for _wr in ("/api/wallet/register", "/api/wallet/verify", "/api/wallets/connect", "/api/wallets/disconnect"):
        _orig = post_routes[_wr]

        def _wrap(b, u, _orig=_orig):
            res = _orig(b, u)
            _sync_sender(u)
            return res
        post_routes[_wr] = _wrap
    get_routes["/api/encryption/status"] = lambda q, u: (A(u), auth.encryption_status())[1]
    post_routes["/api/simulation/report"] = lambda b, u: sim_runner.start(acct_of(u) or "local", A(u), b)
    get_routes["/api/simulation/reports"] = lambda q, u: (A(u), {"mode": C.MODE, "reports": sim_runner.list_for(acct_of(u) or "local")})[1]

    def math_calc_route(b, u):
        A(u)
        try:
            return wide_calc(str(b.get("op") or ""), b.get("a"), b.get("b"))
        except ValueError as e:
            raise SiteError(400, "BAD_MATH_INPUT", str(e)) from None
    post_routes["/api/math/calc"] = math_calc_route

    # t217u: zeropointLuck polish scores (score only, never blocks, never key material) for components, modules, functions, contracts and this interface
    get_routes["/api/zeropoint-luck"] = lambda q, u: ZP.report({**get_routes, **post_routes})

    def supported_assets(q, u):   # t239u: the supported assets with the [Categories] list (Cryptocurrencies, Stocks, Fiat) and live prices
        h = A(u).holdings(with_prices=True)
        cat = _q1(q, "category") if q else None
        rows = h["assets"]
        if cat:
            want = next((c for c in C.CATEGORIES if c.lower() == str(cat).strip().lower()), None)
            if not want:
                raise SiteError(400, "BAD_REQUEST", f"category must be one of {list(C.CATEGORIES)}")
            rows = [r for r in rows if r.get("asset_category") == want]
        keys = ("symbol", "name", "kind", "order", "sub_order", "group", "asset_category", "native_chain", "mint", "fiat", "currency_sign", "iso_numeric", "price")
        return {"categories": categories_view(h["assets"]), "category_filter": cat or None, "count": len(rows),
                "assets": [{k: r.get(k) for k in keys if r.get(k) is not None} for r in rows], "base_rate_rule": C.FIAT.BASE_RATE_RULE,
                "fiat_source": C.FIAT.FRANKFURTER_RATES_USD, "mode": C.MODE}
    get_routes["/api/assets"] = supported_assets
    extra_hosts = {h.strip() for h in os.environ.get("ENCREAZE_ALLOWED_HOSTS", "").split(",") if h.strip()}
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"} | extra_hosts
    # t219u: the interface the zeropointLuck score reads: (method, endpoint, public by design). Dynamic prefix routes and the inline auth routes included.
    iface_spec = ([("GET", pth, pth in PUBLIC_API) for pth in get_routes] + [("GET", pth, False) for pth in DYNAMIC_GET] + [("GET", "/api/docs/<name>", True)]
                  + [("POST", pth, False) for pth in post_routes] + [("POST", pth, True) for pth in ("/api/auth/signup", "/api/auth/login", "/api/auth/logout")]
                  + [("POST", "/api/auth/change-password", False)])
    spec_keys = {(m, e) for m, e, _ in iface_spec}
    prefix_keys = [(e.split("<")[0], e) for _, e, _ in iface_spec if "<" in e]

    def score_key(method, path):
        """The interface item (method, endpoint) a request path belongs to, or None."""
        if (method, path) in spec_keys:
            return (method, path)
        if method == "GET":
            for pre, e in prefix_keys:
                if path.startswith(pre) and len(path) > len(pre):
                    return (method, e)
        return None
    facts = {"bind": host, "require_login": require_login, "headers": SECURITY_HEADERS, "timeout": REQUEST_TIMEOUT, "auth": auth, "pool": pool,
             "rate_limits": lims, "breaker": breaker, "monitor": monitor, "max_connections": LG.MAX_CONNECTIONS,
             "score_key": lambda m, pth: score_key(m, pth)}

    class H(BaseHTTPRequestHandler):
        server_version = "ENCREAZE-paper/1"
        sys_version = ""
        timeout = REQUEST_TIMEOUT
        _zk = None

        def log_message(self, *a):
            return

        def _send(self, status: int, body: bytes, ctype: str, headers: dict | None = None):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in SECURITY_HEADERS.items():
                self.send_header(k, v)
            if self._is_https():
                self.send_header("Strict-Transport-Security", LG.HSTS)
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            sc = self._zscore()                             # t219u: this endpoint's zeropointLuck, header (score only: never changes or blocks the response)
            if sc is not None:
                self.send_header("X-Zeropoint-Luck", str(sc))
                self.send_header("X-Zeropoint-Luck-Mode", "score")
            self.end_headers()
            self.wfile.write(body)

        def _is_https(self) -> bool:
            """t254u (audit L-5): True when --secure-cookies / ENCREAZE_COOKIE_SECURE=1 or behind an HTTPS proxy."""
            if secure_cookies:
                return True
            xfp = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
            return xfp == "https"

        def _cookie_sec(self) -> str:
            return "; Secure" if self._is_https() else ""

        def _zscore(self):
            """This endpoint's zeropointLuck (score only), the one place it is read for the header and the paper-action answers."""
            zk = self._zk
            return ZP.score_for(*zk) if zk else None

        def _json(self, status: int, obj, headers: dict | None = None):
            # t231u: every error answer carries its scenario, a plain status, whether anything was recorded, and a fallback (never a balance or price)
            if status >= 400 and isinstance(obj, dict) and isinstance(obj.get("error"), dict) and "scenario" not in obj["error"]:
                try:
                    obj = {**obj, "error": {**obj["error"], **G.describe_error(self.command, urlparse(self.path).path, str(obj["error"].get("code", "")))}}
                except Exception:  # noqa: BLE001
                    pass
            self._send(status, json.dumps(obj, default=str, indent=1).encode(), "application/json; charset=utf-8", headers)

        def _host_ok(self) -> bool:
            if self.headers.get("Host") not in allowed_hosts:
                self._json(421, {"error": {"code": "BAD_HOST", "message": "loopback hosts only"}})
                return False
            return True

        def _token(self):
            c = SimpleCookie()
            try:
                c.load(self.headers.get("Cookie") or "")
            except Exception:  # noqa: BLE001
                return None
            m = c.get(COOKIE)
            return m.value if m else None

        def _user(self):
            return auth.user_for(self._token())

        def _err(self, e):
            # t227u: upstream response text, exception text and internal reasons never reach the browser: those codes get a plain-language message
            if isinstance(e, SiteError):
                msg = LG.PLAIN[e.code] if e.code in LG.LEAKY_CODES else e.message
                extra = {} if e.code in LG.LEAKY_CODES else e.extra
                self._json(e.status, {"error": {"code": e.code, "message": msg, **extra}})
                return e.status
            if isinstance(e, (AuthError, CompanyError)):
                self._json(e.status, {"error": {"code": e.code, "message": e.message}})
                return e.status
            if isinstance(e, (KeyError, ValueError)):
                self._json(400, {"error": {"code": "BAD_REQUEST", "message": LG.PLAIN["BAD_REQUEST"]}})
                return 400
            if isinstance(e, RuntimeError):
                self._json(422, {"error": {"code": "SOURCE_FAILURE", "message": LG.PLAIN["SOURCE_FAILURE"]}})
                return 422
            self._json(500, {"error": {"code": "INTERNAL", "message": "internal error (details are not returned to the browser)"}})
            return 500

        def _limited(self, method, p, user) -> bool:
            """t227u: per-visitor rate limit. True = refused (a 429 was sent)."""
            acct = acct_of(user)
            vk = LG.visitor_key(self.client_address[0], self.headers, acct)
            live = LG.is_live_route(p)
            if user:
                lim = lim_acct if live else (lim_write if method == "POST" else None)    # t230u: non-live paper POSTs are limited per account too
            else:
                lim = lim_anon            # t229u: no anonymous live-price routes remain (read-only mode removed)
            if lim is None or lim.check(vk):
                return False
            monitor.rate_limited(vk, p)
            self._json(429, {"error": {"code": "RATE_LIMITED", "message": LG.PLAIN["RATE_LIMITED"]}}, {"Retry-After": "30"})
            return True

        def do_GET(self):
            if not self._host_ok():
                return
            u = urlparse(self.path)
            p, q = u.path, parse_qs(u.query)
            self._zk = score_key("GET", p) if p.startswith("/api/") else None
            user = self._user()
            if p.startswith("/api/") and self._limited("GET", p, user):
                return
            try:
                if p in PUBLIC_PAGES:
                    return self._send(200, (C.WEB / PUBLIC_PAGES[p]).read_bytes(), "text/html; charset=utf-8")
                if p in GATED_PAGES:
                    if require_login and not user:
                        nxt = "/testnet" if p in ("/testnet", "/testnet.html") else "/dashboard"
                        return self._send(302, b"", "text/plain", {"Location": f"/login?next={nxt}"})
                    return self._send(200, (C.WEB / GATED_PAGES[p]).read_bytes(), "text/html; charset=utf-8")
                if p in OWNER_PAGES:
                    if require_login and not user:
                        return self._send(302, b"", "text/plain", {"Location": "/login?next=/manage-company"})
                    if not auth.is_owner(user):
                        monitor.event("unusual_activity", reason="non-owner attempted /manage-company page", account=acct_of(user), status=403)
                        return self._json(403, {"error": {"code": "OWNER_ONLY", "message": "Manage Company is restricted to the owner & founder account only"}})
                    return self._send(200, (C.WEB / OWNER_PAGES[p]).read_bytes(), "text/html; charset=utf-8")
                if p.startswith("/static/"):
                    name = p[len("/static/"):]
                    f = (C.WEB / "static" / name).resolve()
                    sub_ok = LOGO_NAME.match(name) and f.parent == (C.WEB / "static" / "logos").resolve()
                    if ".." in name or not f.is_file() or not (sub_ok or ("/" not in name and f.parent == (C.WEB / "static").resolve())):
                        return self._json(404, {"error": {"code": "NOT_FOUND", "message": p}})
                    return self._send(200, f.read_bytes(), (mimetypes.guess_type(f.name)[0] or "application/octet-stream") + ("; charset=utf-8" if f.suffix in (".js", ".css") else ""))
                if p.startswith("/api/docs/"):
                    key = p.rsplit("/", 1)[1]
                    if key not in DOCS:
                        return self._json(404, {"error": {"code": "NOT_FOUND", "message": "docs: integration | spec | readme"}})
                    return self._json(200, {"name": key, "file": DOCS[key].name, "markdown": DOCS[key].read_text()})   # t207u: no local path
                if p.startswith("/api/") and p not in PUBLIC_API and require_login and not user:
                    return self._json(401, {"error": {"code": "LOGIN_REQUIRED", "message": "log in at /login"}})
                tail = unquote(p.rsplit("/", 1)[1])
                if p.startswith("/api/asset/"):
                    return self._json(200, A(user).asset_detail(tail, wl(user)))
                if p.startswith("/api/receive/"):
                    return self._json(200, A(user).receive_info(tail, wl(user)))
                if p.startswith("/api/interop/aggregate/"):
                    return self._json(200, A(user).interop.aggregate(tail))
                if p.startswith("/api/interop/locations/"):
                    from .core import norm_sym
                    return self._json(200, {"asset": norm_sym(tail), "locations": I.locations(norm_sym(tail))})
                if p.startswith("/api/simulation/report/"):
                    A(user)
                    job = sim_runner.get(acct_of(user) or "local", tail)
                    if job is None:
                        return self._json(404, {"error": {"code": "NOT_FOUND", "message": "simulation report not found"}})
                    return self._json(200, job)
                if p.startswith("/api/ipfs/cat/"):
                    A(user)
                    owner = bool(auth.is_owner(user)) or pool is None
                    aid = None if owner else (acct_of(user) or "-")
                    decrypt_q = (_q1(q, "decrypt", "1") or "1").lower() not in ("0", "false", "no")
                    return self._json(200, _ie(lambda: ipfs_store.retrieve(tail, account_id=aid, decrypt=decrypt_q)))
                if p in get_routes:
                    return self._json(200, get_routes[p](q, user))
                return self._json(404, {"error": {"code": "NOT_FOUND", "message": p}})
            except Exception as e:  # noqa: BLE001
                return self._err(e)

        def do_POST(self):
            if not self._host_ok():
                return
            p = urlparse(self.path).path
            self._zk = score_key("POST", p) if p.startswith("/api/") else None
            if self.headers.get("X-Encreaze") != "paper" or not (self.headers.get("Content-Type") or "").startswith("application/json"):
                return self._json(403, {"error": {"code": "FORBIDDEN", "message": "POST needs Content-Type: application/json and X-Encreaze: paper"}})
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = -1
            if n < 0:
                return self._json(400, {"error": {"code": "BAD_LENGTH", "message": "invalid Content-Length"}})
            if n > 65536:
                return self._json(413, {"error": {"code": "TOO_LARGE", "message": "body too large"}})
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError("body must be a JSON object")
            except (ValueError, RecursionError) as e:      # t218u: deeply nested JSON raised RecursionError (no response, traceback in the log)
                return self._json(400, {"error": {"code": "BAD_JSON", "message": "body nests too deeply" if isinstance(e, RecursionError) else LG.PLAIN["BAD_JSON"]}})
            except (TimeoutError, OSError):                 # t218u: stalled / dropped body: close quietly
                self.close_connection = True
                return
            # t228u: noncustodial guard. Any POST that carries key material (a seed phrase, private key, keypair bytes, extended key, or a field
            # named like one) is refused before routing: nothing is stored, logged or echoed. Login passwords are account credentials and are
            # exempt from the VALUE check on the auth routes only (field names are still checked).
            pw_keys = ("password", "current_password", "new_password") if p.startswith("/api/auth/") else ()
            why = NC.find_secret({k: v for k, v in body.items() if k not in pw_keys}) or (NC.find_secret({k: "" for k in pw_keys if k in body}) if pw_keys else None)
            if why:
                monitor.event("unusual_activity", reason="key material refused (not stored)", route=p, status=400)
                return self._json(400, {"error": {"code": "SECRET_REFUSED", "message": "Refused and not stored: the request " + why + ". ENCREAZE is noncustodial: "
                                                  "your keys stay in your browser. Never send a seed phrase or private key."}})
            if p in ("/api/auth/login", "/api/auth/change-password") and not lim_auth.check(LG.visitor_key(self.client_address[0], self.headers, None)):
                # t230u: per-visitor limit on password checks across ANY email (the per-email lockout alone let one client try unlimited emails)
                monitor.rate_limited(LG.visitor_key(self.client_address[0], self.headers, None), p)
                return self._json(429, {"error": {"code": "RATE_LIMITED", "message": LG.PLAIN["RATE_LIMITED"]}}, {"Retry-After": "30"})
            try:
                if p == "/api/auth/signup":
                    if breaker.state().get("paused"):
                        return self._json(503, {"error": {"code": "SIGNUP_PAUSED", "message": LG.PLAIN["SIGNUP_PAUSED"]}})
                    res = auth.signup(body.get("email"), body.get("password"), client=self.client_address[0])
                    monitor.event("privilege_change", reason="account created")
                    return self._json(200, res)
                if p == "/api/auth/login":
                    try:
                        tok, info = auth.login(body.get("email"), body.get("password"))
                    except AuthError as e:
                        if e.status == 429:
                            monitor.event("unusual_activity", reason="login throttle reached (repeated failed passwords)", route=p, status=429)
                        raise
                    auth.logout(self._token())        # session fixation hardening: any session cookie sent with the login is revoked; a fresh token is issued
                    return self._json(200, {"logged_in": True, **info},
                                      {"Set-Cookie": f"{COOKIE}={tok}; HttpOnly; SameSite=Strict; Path=/; Max-Age={SESSION_TTL}{self._cookie_sec()}"})
                if p == "/api/auth/logout":
                    auth.logout(self._token())
                    return self._json(200, {"logged_in": False}, {"Set-Cookie": f"{COOKIE}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0{self._cookie_sec()}"})
                if p == "/api/auth/change-password":
                    u0 = self._user()
                    if not u0:
                        return self._json(401, {"error": {"code": "LOGIN_REQUIRED", "message": "log in at /login"}})
                    res = auth.change_password(u0, body.get("current_password"), body.get("new_password"))
                    monitor.event("privilege_change", reason="password changed", account=acct_of(u0))
                    return self._json(200, res, {"Set-Cookie": f"{COOKIE}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0{self._cookie_sec()}"})
                user = self._user()
                if require_login and not user:
                    return self._json(401, {"error": {"code": "LOGIN_REQUIRED", "message": "log in at /login"}})
                if p not in post_routes:
                    return self._json(404, {"error": {"code": "NOT_FOUND", "message": p}})
            except Exception as e:  # noqa: BLE001
                return self._err(e)
            # t227u: paper actions: pause switch, per-visitor limit on live-quote routes, local monitor (account id + route + status only)
            if p != "/api/contracts/preview" and breaker.state().get("paused"):
                return self._json(503, {"error": {"code": "PAUSED", "message": LG.PLAIN["PAUSED"]}})
            if self._limited("POST", p, user):
                return
            # t231u: double-spend guard. A paper action with an Idempotency-Key is applied at most once per account (replayed after that).
            tok, res = None, None
            if G.IDEM.applies(p, body):
                try:
                    g = G.IDEM.begin(A(user).dir, self.headers.get("Idempotency-Key"), p, body)
                except G.GuardError as e:
                    return self._json(e.status, {"error": {"code": e.code, "message": e.message}})
                except Exception as e:  # noqa: BLE001
                    return self._err(e)
                if g and g[0] == "replay":
                    return self._json(200, {**g[1], "replayed": True, "note_replay": "this request id was already applied once; nothing was recorded again"})
                tok = g[1] if g else None
            status = 500
            try:
                res = post_routes[p](body, user)
                status = 200
                if isinstance(res, dict) and p in G.IDEMPOTENT_ROUTES:
                    sc = self._zscore()                   # t231u: zeropointLuck on every paper-action answer (score only; never changes the action)
                    if sc is not None:
                        res = {**res, "zeropoint_luck": {"score": sc, "mode": "score", "blocks": False}}
            except Exception as e:  # noqa: BLE001
                status = self._err(e)
            else:
                self._json(200, res)
            finally:
                if tok is not None:
                    G.IDEM.finish(tok, json.loads(json.dumps(res, default=str)) if status == 200 else None)
            try:
                monitor.paper_action(acct_of(user), p, status, breaker)
            except OSError:
                pass

        def do_PUT(self):
            self._json(405, {"error": {"code": "METHOD", "message": "GET/POST only"}})

        do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = do_PUT      # t219u: HEAD / OPTIONS got the stdlib's HTML 501 page without our headers

    class S(ThreadingHTTPServer):
        daemon_threads = True
        request_queue_size = LG.LISTEN_BACKLOG
        _slots = __import__("threading").BoundedSemaphore(LG.MAX_CONNECTIONS)

        def process_request(self, request, client_address):
            # t227u: at most MAX_CONNECTIONS requests in progress; beyond that an immediate 503 (no thread is started)
            if not self._slots.acquire(blocking=False):
                try:
                    body = json.dumps({"error": {"code": "BUSY", "message": LG.PLAIN["BUSY"]}}).encode()
                    head = "HTTP/1.0 503 Service Unavailable\r\nContent-Type: application/json\r\nContent-Length: %d\r\nRetry-After: 5\r\nConnection: close\r\n" % len(body)
                    head += "".join(f"{k}: {v}\r\n" for k, v in {**SECURITY_HEADERS, **extra_headers}.items())
                    request.settimeout(2)
                    request.sendall(head.encode() + b"\r\n" + body)
                except OSError:
                    pass
                finally:
                    self.shutdown_request(request)
                return
            try:
                super().process_request(request, client_address)
            except Exception:
                self._slots.release()
                raise

        def process_request_thread(self, request, client_address):
            try:
                super().process_request_thread(request, client_address)
            finally:
                self._slots.release()

        def handle_error(self, request, client_address):
            # t218u: never print a traceback (with request-derived values) into the server log; one line, exception type only
            import sys
            sys.stderr.write("ENCREAZE: request error (%s)\n" % (sys.exc_info()[0].__name__ if sys.exc_info()[0] else "unknown"))

    facts["handler"] = H
    ZP.bind(iface_spec, facts)
    return S((host, port), H)
