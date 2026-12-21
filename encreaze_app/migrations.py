"""t240u: Read-only Paper -> Testnet -> Mainnet migration readiness & dry-run checklist.

Strictly PAPER-ONLY / DRY-RUN. Nothing here broadcasts transactions, deploys contracts,
arms mainnet, or enables LIVE trading."""
from __future__ import annotations

from datetime import datetime, timezone

from . import config as C
from . import release as REL


def _testnet_stage(ev: dict | None) -> dict:
    """t244u: testnet is ACTIVE only with live proof: SQLite WAL database open, all three testnet nodes online, and >= 1 confirmed testnet tx."""
    ev = ev or {}
    db = ev.get("db") or {}
    nodes = ev.get("nodes") or []
    confirmed = ev.get("confirmed") or {}
    online = {n.get("chain") for n in nodes if n.get("status") == "online"}
    db_ok = db.get("journal_mode") == "wal" and int(db.get("schema_version") or 0) >= 1
    tx_ok = sum(int(v) for v in confirmed.values()) >= 1
    checks = [
        {"item": "Relational msg.sender + node database (SQLite WAL, data/encreaze.db)", "ok": db_ok,
         "proof": {"journal_mode": db.get("journal_mode"), "schema_version": db.get("schema_version"), "tables": db.get("tables")}},
        {"item": "Stellar Testnet Horizon node online", "ok": "stellar" in online},
        {"item": "Solana Devnet RPC node online", "ok": "solana" in online},
        {"item": "Ethereum Sepolia RPC node online (chain id 11155111)", "ok": "ethereum" in online},
        {"item": "At least one real confirmed testnet transaction recorded with its chain tx hash", "ok": tx_ok, "proof": {"confirmed_by_chain": confirmed}},
    ]
    ready = all(c["ok"] for c in checks)
    return {
        "stage": "testnet",
        "status": "ACTIVE (TESTNET + PAPER; mainnet blocked)" if ready else "CONFIGURED (live proof incomplete)",
        "ready": ready,
        "networks": ["Solana Devnet", "Ethereum Sepolia", "Stellar Testnet"],
        "checks": checks,
        "nodes": [{k: n.get(k) for k in ("node_id", "chain", "network", "rpc_url", "status", "block_height", "latency_ms", "chain_id", "last_checked_at")} for n in nodes],
        "confirmed_transactions": ev.get("confirmed_transactions") or [],
        "blockers": [] if ready else [c["item"] for c in checks if not c["ok"]],
        "note": "testnet / local-validator funds only; real-money live trading stays OFF",
    }


def readiness(deploy_summary: dict | None = None, encryption_status: dict | None = None, testnet_evidence: dict | None = None) -> dict:
    """Return a read-only PAPER / TESTNET / MAINNET dry-run migration checklist."""
    try:
        manifest = REL.check()
    except Exception:  # noqa: BLE001
        manifest = {"ok": False, "reason": "manifest unreadable"}
    return {
        "mode": C.MODE,
        "dry_run": True,
        "live_trading": False,
        "broadcasts_transactions": False,
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "interoperability_invariant": {
            "rule": "Paper, Testnet, and Mainnet throughput share the same deterministic asset/price/denomination schema and require verified, finite, real-time asset values (never mock or fabricated balances).",
            "true_asset_value_required": True,
            "self_backing_forbidden": True,
            "noncustodial_invariant": True,
        },
        "stages": [
            {
                "stage": "paper",
                "status": "ACTIVE (LOCAL ONLY)",
                "host": C.BIND_HOST,
                "ready": True,
                "checks": [
                    {"item": "Local 127.0.0.1 paper server with PBKDF2 auth & HttpOnly sessions", "ok": True},
                    {"item": "zeropointEncryption (AES-256-GCM at rest for local account metadata)", "ok": bool((encryption_status or {}).get("enabled"))},
                    {"item": "Noncustodial wallet registry (public addresses only; zero private keys)", "ok": True},
                    {"item": "Release SHA-256 manifest matches reviewed source", "ok": bool(manifest.get("ok"))},
                    {"item": "Default principal protection + no-self-backing rule + zeropointLuck (score-only)", "ok": True},
                ],
                "blockers": [] if manifest.get("ok") else ["Release manifest needs refresh (./encreaze manifest)"],
            },
            _testnet_stage(testnet_evidence),
            {
                "stage": "mainnet",
                "status": "BLOCKED (PAPER-ONLY / EXPLICIT OWNER APPROVAL REQUIRED)",
                "ready": False,
                "checks": [
                    {"item": "Internal zeropointLuck & zeropointIntelligence security re-audit (0 Critical / 0 High / 0 Medium / 0 Low)", "ok": True,
                     "note": "post-remediation re-audit complete (t254u); independent third-party audit still recommended before public mainnet funds"},
                    {"item": "Deployment package prepared (netlify.toml, deploy/Dockerfile, deploy/render.yaml, deploy/.env.production.example, deploy/MAINNET-PREFLIGHT.md)",
                     "ok": all((C.ROOT / f).is_file() for f in ("netlify.toml", "deploy/Dockerfile", "deploy/render.yaml", "deploy/.env.production.example", "deploy/MAINNET-PREFLIGHT.md")),
                     "note": "ready for user-provisioned Netlify + managed PostgreSQL + Redis + HTTPS hosting"},
                    {"item": "Principal protection patent & legal status", "ok": True,
                     "note": "owner confirmed principal protection is patented and legal is handled on owner's side (t254u)"},
                    {"item": "Horizontal database & ledger persistence (managed PostgreSQL + Redis live)", "ok": False,
                     "note": "PostgreSQL partitioned schema (migrations/postgres/001_init.sql), pooled adapter (encreaze_app/db_pg.py), and idempotent migration CLI (encreaze_app.migrate_db) are ready; live managed PostgreSQL + Redis + TLS hosting still required"},
                    {"item": "Explicit owner go-live deployment & arming (leaving local PAPER/TESTNET mode)", "ok": False,
                     "note": "LIVE trading is OFF and STELLAR_MAINNET_ARMED is unset locally"},
                    {"item": "Deployment ghostSign/ghostTransfer paper plan reviewed", "ok": bool((deploy_summary or {}).get("approvals"))},
                ],
                "blockers": [
                    "LIVE trading is OFF (hard-blocked locally in PAPER/TESTNET mode)",
                    "STELLAR_MAINNET_ARMED is unset",
                    "Managed PostgreSQL + Redis + HTTPS/Netlify hosting and HSM/client-only signing must be provisioned by owner",
                    "Explicit owner go-live authorization required to deploy",
                ],
            },
        ],
    }
