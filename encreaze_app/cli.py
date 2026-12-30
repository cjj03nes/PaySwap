"""./encreaze serve [--port 8795] [--ledger-dir DIR] [--accounts FILE] | verify | status   (PAPER, 127.0.0.1 only)
t227u operator commands (this computer's terminal only; nothing is sent): pause --reason TEXT | resume | ops-status | pending-approvals |
approve-position --account ID --id POSITION | manifest [--check] | deploy-ghost [--record | --summary] (t238u, paper)"""
from __future__ import annotations

import argparse
import json
import sys

from . import config as C


def main(argv=None) -> int:
    """Command line: serve the PAPER site on 127.0.0.1, check ledgers, and the t227u operator commands (pause / resume / ops-status / approvals / manifest)."""
    ap = argparse.ArgumentParser(prog="encreaze", description="ENCREAZE local PAPER dapp (no deploy, no keys, nothing sent)")
    ap.add_argument("--ledger-dir", default=str(C.DEFAULT_LEDGER_DIR), help="site ledger directory (default ledger/)")
    ap.add_argument("--ops-dir", default=None, help="pause switch + monitor directory (default ops/)")
    sp = ap.add_subparsers(dest="cmd", required=True)
    s = sp.add_parser("serve", help="serve the site on 127.0.0.1")
    s.add_argument("--port", type=int, default=None, help="listen port (default: $PORT if set, else 8795)")
    s.add_argument("--host", default=None, help="bind host (default: $ENCREAZE_BIND_HOST or 127.0.0.1; 0.0.0.0 only with ENCREAZE_ALLOW_CONTAINER_BIND=1 and ENCREAZE_ALLOWED_HOSTS)")
    s.add_argument("--accounts", default=None, help="local accounts file (default accounts/users.json)")
    s.add_argument("--secure-cookies", action="store_true", help="mark the session cookie Secure (required when served over HTTPS behind a proxy)")
    rp = sp.add_parser("reset-password", help="operator password reset from this terminal (prompts; nothing is sent)")
    rp.add_argument("--email", required=True)
    rp.add_argument("--accounts", default=None)
    sp.add_parser("verify", help="hash-chain check of the site ledgers")
    pz = sp.add_parser("pause", help="t227u: pause every paper action (circuit breaker); reads keep working")
    pz.add_argument("--reason", default="paused by the operator")
    sp.add_parser("resume", help="t227u: resume paper actions")
    os_ = sp.add_parser("ops-status", help="t227u: pause state + the latest monitor events (no secrets are ever in them)")
    os_.add_argument("--last", type=int, default=20)
    sp.add_parser("pending-approvals", help="t227u: farm / stake positions waiting for operator approval (account id + position id)")
    apv = sp.add_parser("approve-position", help="t227u: operator approval of a pending farm / stake position (paper record only)")
    apv.add_argument("--account", required=True)
    apv.add_argument("--id", required=True)
    mf = sp.add_parser("manifest", help="t227u: write or check the SHA-256 manifest of the reviewed launch-candidate files")
    mf.add_argument("--check", action="store_true")
    mf.add_argument("--file", default=None)
    sp.add_parser("status", help="balance and holdings (live prices)")
    dg = sp.add_parser("deploy-ghost", help="t238u: deployment readiness plan + PAPER ghostSign / ghostTransfer records (nothing is deployed, signed or sent)")
    dg.add_argument("--record", action="store_true", help="write the paper ghostSign approvals + ghostTransfer fee-leg records once for this plan")
    dg.add_argument("--summary", action="store_true", help="show the recorded deployment ghost records only")
    a = ap.parse_args(argv)
    from pathlib import Path
    if a.cmd == "reset-password":
        import getpass
        from .auth import Auth, AuthError
        pw = getpass.getpass("new password (min 10 chars, not echoed): ")
        if pw != getpass.getpass("repeat: "):
            print("passwords do not match; nothing changed")
            return 1
        try:
            from .server import DEFAULT_ACCOUNTS
            print(json.dumps(Auth(a.accounts or DEFAULT_ACCOUNTS).set_password_offline(a.email, pw)))
        except AuthError as e:
            print(e.message)
            return 1
        return 0
    from . import launch as LG
    ops = Path(a.ops_dir) if a.ops_dir else None
    if a.cmd == "pause":
        print(json.dumps(LG.Breaker(ops).pause(a.reason, by="operator", monitor=LG.Monitor(ops))))
        return 0
    if a.cmd == "resume":
        print(json.dumps(LG.Breaker(ops).resume(by="operator", monitor=LG.Monitor(ops))))
        return 0
    if a.cmd == "ops-status":
        print(json.dumps({"breaker": LG.Breaker(ops).state(), "monitor_file": str(LG.Monitor(ops).path), "latest": LG.Monitor(ops).tail(a.last)}, indent=1))
        return 0
    if a.cmd == "deploy-ghost":
        from .deploy_ghost import DeployGhost
        d = DeployGhost(ops)
        if a.summary:
            print(json.dumps(d.summary(), indent=1))
            return 0
        from pbot_api.market import ApiMarket
        from .prices import PriceBook
        pb = PriceBook(ApiMarket())
        from .deploy_ghost import DeployRefused
        try:
            out = d.record(pb.spot, by="operator (this computer's terminal)") if a.record else d.plan(pb.spot)
        except DeployRefused as e:
            print("refused: " + str(e))
            return 3
        if a.record:
            LG.Monitor(ops).event("privilege_change", reason="deployment readiness ghost records written (paper; nothing deployed)", by="operator")
        print(json.dumps(out, indent=1, default=str))
        return 0
    if a.cmd == "manifest":
        from . import release
        out = release.check(a.file) if a.check else release.write(a.file)
        print(json.dumps(out, indent=1))
        return 0 if out.get("ok", True) else 1
    from .core import Encreaze
    if a.cmd in ("pending-approvals", "approve-position"):
        from .accounts import ID_RE
        root = Path(a.ledger_dir) / "accounts"
        if a.cmd == "pending-approvals":
            rows = []
            for d in sorted(p for p in root.glob("*") if p.is_dir() and ID_RE.match(p.name)) if root.exists() else []:
                app = Encreaze(d, holder="acct-" + d.name, account=d.name)
                done = app.book.approvals()
                rows += [{"account": d.name, "id": e["id"], "usd": e.get("usd")} for e in app.book.events() if e.get("status") == "pending_approval" and e.get("id") not in done]
            print(json.dumps({"pending": rows}, indent=1))
            return 0
        if not ID_RE.match(a.account) or not (root / a.account).is_dir():
            print("no such account id; nothing changed")
            return 1
        from .core import SiteError
        app = Encreaze(root / a.account, holder="acct-" + a.account, account=a.account)
        try:
            res = app.farm_approve({"id": a.id})
        except SiteError as e:
            print("refused: " + LG.PLAIN.get(e.code, e.message))
            return 1
        LG.Monitor(ops).event("privilege_change", reason="operator approved a pending position", by="operator", account=a.account, position=a.id)
        print(json.dumps({**res, "approved_by": "operator (this computer's terminal)"}))
        return 0
    if a.cmd in ("verify", "status"):
        # t205u: every account has its own ledger directory under <ledger-dir>/accounts/<id>/; check each one (no account data is printed besides counts)
        dirs = sorted(p for p in (Path(a.ledger_dir) / "accounts").glob("*") if p.is_dir()) if (Path(a.ledger_dir) / "accounts").exists() else []
        out, ok = {}, True
        for d in dirs:
            app = Encreaze(d, holder="acct-" + d.name, account=d.name)
            v = app.verify() if a.cmd == "verify" else app.overview()["balance"]
            out[d.name] = v
            if a.cmd == "verify":
                ok = ok and all(x["chain_ok"] for x in v.values())
        print(json.dumps({"accounts": len(dirs), "per_account": out}, indent=1, default=str))
        return 0 if ok else 1
    from .server import make_server, resolve_bind_host, resolve_port
    import os as _os
    try:
        bind_host = resolve_bind_host(a.host if a.host is not None else (_os.environ.get("ENCREAZE_BIND_HOST") or None))
        port = resolve_port(a.port)
    except SystemExit as e:
        print(str(e), file=sys.stderr)
        return 2
    from .auth import Auth
    from .accounts import AccountApps
    import os
    srv = make_server(AccountApps(a.ledger_dir), port, host=bind_host, auth=Auth(a.accounts) if a.accounts else None,
                      secure_cookies=bool(a.secure_cookies or os.environ.get("ENCREAZE_SECURE_COOKIES") == "1"), ops_dir=ops)
    print(f"ENCREAZE (LIVE, noncustodial) on http://{bind_host}:{port}/  ledgers: {a.ledger_dir}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
