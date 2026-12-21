"""t228u test helper: create a noncustodial wallet the way the browser does (tests/nc_wallet_cli.js loads web/static/ncwallet.js) and register its PUBLIC
addresses with the server. The seed exists only inside short-lived Node processes; Python holds at most the owner's ENCRYPTED backup file (as the owner's
disk would), never the seed, and nothing secret is printed."""
import json
import secrets
import subprocess
from pathlib import Path

CLI = Path(__file__).resolve().with_name("nc_wallet_cli.js")


def node(req, timeout=180):
    p = subprocess.run(["node", str(CLI)], input=json.dumps(req), capture_output=True, text=True, timeout=timeout)
    out = json.loads(p.stdout or "{}")
    assert "error" not in out, out
    return out


def browser_wallet(specs, message=None, passphrase=None, backup_check=None):
    req = {"op": "create", "specs": specs}
    for k, v in (("message", message), ("passphrase", passphrase), ("backup_check", backup_check)):
        if v:
            req[k] = v
    return node(req)


def specs_and_challenge(client):
    s, sp = client.call("/api/wallet/specs")
    assert s == 200, sp
    s, ch = client.call("/api/wallet/challenge", {})
    assert s == 200, ch
    return sp["specs"], ch


def create_wallet(client, keep_backup=False):
    """client: any test Client with .call(path, body=None). Returns the registered personal_wallet (public), plus (backup, passphrase) if asked."""
    specs, ch = specs_and_challenge(client)
    pw = secrets.token_urlsafe(16) if keep_backup else None
    w = browser_wallet(specs, ch["message"], passphrase=pw)
    s, r = client.call("/api/wallet/register", {"addresses": w["addresses"], "proof": w["proof"], "proofs": w["proofs"]})   # t231u: per-address proofs
    assert s == 200, r
    if keep_backup:
        return r["personal_wallet"], {"backup": w["backup"], "passphrase": pw, "specs": specs}
    return r["personal_wallet"]


def leakcheck(owner, texts):
    return node({"op": "leakcheck", "backup": owner["backup"], "passphrase": owner["passphrase"], "specs": owner["specs"], "texts": texts})
