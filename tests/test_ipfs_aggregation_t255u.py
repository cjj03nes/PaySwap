"""t255u / t256u: Tests for local Kubo IPFS multi-tier aggregation (no SPOF) and all 6 requested ZeroPoint/interop modules."""
from __future__ import annotations

import hashlib
import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import encreaze_app
from encreaze_app import (
    instilledInteroperability,
    zeropointAbilities,
    zeropointIntelligence,
    zeropointLuck,
    zeropointReserve,
    zeropointReserves,
)
from encreaze_app import db as DB
from encreaze_app import ipfs_store as IPFS
from encreaze_app import zeropoint as ZP_MOD
from encreaze_app.auth import Auth
from encreaze_app.core import Encreaze
from encreaze_app import config as C
from encreaze_app.server import SECURITY_HEADERS, make_server

OWNER_EMAIL_T = C.OWNER_EMAIL   # t265u: the configured owner account (synthetic in tests; conftest sets ENCREAZE_OWNER_EMAIL)

# t263u: isolate these local-tier tests from the live off-box Pinata/PSA configuration so a test run
# never uploads test payloads to the real Pinata account and the offline-Kubo assertions stay deterministic.
_REMOTE_ENV_KEYS = ("ENCREAZE_PINATA_JWT", "ENCREAZE_PINATA_API_URL", "ENCREAZE_IPFS_REMOTE_PIN_URL",
                    "ENCREAZE_IPFS_REMOTE_PIN_TOKEN", "ENCREAZE_IPFS_REMOTE_GATEWAYS")


@pytest.fixture(autouse=True)
def _clear_remote_env(monkeypatch):
    for k in _REMOTE_ENV_KEYS:
        monkeypatch.delenv(k, raising=False)


# ---------------------------------------------------------------------------
# 1. All 6 requested symbols cleanly exported and wired
# ---------------------------------------------------------------------------
def test_six_requested_symbols_exported_and_real_data_only():
    for mod in (encreaze_app, ZP_MOD, IPFS):
        for sym in (
            "instilledInteroperability",
            "zeropointAbilities",
            "zeropointIntelligence",
            "zeropointLuck",
            "zeropointReserve",
            "zeropointReserves",
        ):
            assert hasattr(mod, sym), f"{sym} missing from {mod.__name__}"

    assert zeropointLuck.mode == "score"
    assert zeropointLuck.blocks is False
    assert zeropointIntelligence.real_data_only is True
    assert zeropointIntelligence.fabricated_data_allowed is False

    interop_st = instilledInteroperability.status()
    assert interop_st["active"] is True
    assert interop_st["chains_count"] > 0

    abil_st = zeropointAbilities.status()
    assert abil_st["capabilities"]["noncustodial_wallets"] is True
    assert abil_st["capabilities"]["mainnet_blocked"] is True
    assert abil_st["capabilities"]["visa_connected"] is False

    res_st = zeropointReserve.status()
    assert res_st["balance_usd"] == "0.00"
    ress_st = zeropointReserves.status()
    assert ress_st["total_company_paper_usd"] == "0.00"


# ---------------------------------------------------------------------------
# 2. SECRET_REFUSED blocks private keys, seeds, passwords BEFORE IPFS upload
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "bad_payload",
    [
        {"private_key": "0x" + "ab" * 32},
        {"note": "-----BEGIN PRIVATE KEY-----\nMIIEvAIBADANBg\n-----END PRIVATE KEY-----"},
        {"password": "super-secret-password-123"},
        {"mnemonic": "abandon ability able about above absent absorb abstract absurd abuse access accident"},
        {"stellar_key": "S" + "A" * 55},
    ],
)
def test_secret_refused_before_ipfs_upload(tmp_path, bad_payload):
    db = DB.Database(tmp_path / "t.db")
    store = IPFS.IpfsStore(db, key_dir=tmp_path / "keys", rpc_urls=["http://127.0.0.1:59991"], gateway_urls=[])
    with pytest.raises(IPFS.IpfsError) as exc:
        store.pin_snapshot(bad_payload, snapshot_type="custom", account_id="owner", encrypt=False)
    assert exc.value.status == 400
    assert exc.value.code == "SECRET_REFUSED"
    assert db.list_ipfs_snapshots() == []


# ---------------------------------------------------------------------------
# 3. Multi-tier failover (Kubo down -> Gateway -> DB mirror + integrity check)
# ---------------------------------------------------------------------------
def test_multitier_failover_and_sha256_integrity(tmp_path):
    db = DB.Database(tmp_path / "t.db")
    assert db.schema_version() == 3

    # Write while Kubo is offline -> degrades cleanly to DB mirror with local-sha256 id (no crash, no fake CID)
    offline_store = IPFS.IpfsStore(
        db,
        key_dir=tmp_path / "keys",
        rpc_urls=["http://127.0.0.1:59992"],
        gateway_urls=["http://127.0.0.1:59993"],
        timeout=0.5,
    )
    res = offline_store.pin_snapshot({"hello": "failover", "n": 42}, snapshot_type="custom", account_id="acct-1", encrypt=False)
    assert res["ipfs_pinned"] is False
    assert res["cid"].startswith("local-sha256-")
    assert res["redundancy_count"] == 1
    assert res["spof_free"] is False

    got = offline_store.retrieve(res["cid"], account_id="acct-1")
    assert got["served_by"] == "db_mirror"
    assert got["failover_used"] is True
    assert got["sha256_verified"] is True
    assert got["payload"] == {"hello": "failover", "n": 42}

    # Simulate a real IPFS CID where Tier 1 (Kubo RPC) is offline AND Tier 2 (Gateway) returns tampered bytes
    # -> Tier 3 (DB mirror) automatically catches the integrity mismatch and serves the verified payload!
    payload_bytes = json.dumps({"verified": True}, sort_keys=True, separators=(",", ":")).encode("utf-8")
    good_sha = hashlib.sha256(payload_bytes).hexdigest()
    fake_cid = "bafkreihdwdcefgh4dqkjv67uzcmw7ojee6xedzdetojuzjevtenxquvyku"
    db.record_ipfs_snapshot(
        cid=fake_cid,
        snapshot_type="custom",
        account_id="acct-1",
        encrypted=False,
        sha256=good_sha,
        size_bytes=len(payload_bytes),
        tiers=[{"tier": "db_mirror", "status": "mirrored"}],
        payload_mirror=payload_bytes.decode("utf-8"),
    )

    # Monkeypatch _get_gateway to return tampered bytes -> must fail SHA-256 and fall through to db_mirror
    offline_store._get_gateway = lambda base, cid: (b'{"verified":false}', 1.0)
    got2 = offline_store.retrieve(fake_cid, account_id="acct-1")
    assert got2["served_by"] == "db_mirror"
    assert got2["sha256_verified"] is True
    assert got2["payload"] == {"verified": True}
    assert any(a["status"] == "integrity_mismatch" for a in got2["attempts"])


# ---------------------------------------------------------------------------
# 4. Live local Kubo round-trip (public + AES-256-GCM encrypted + Gateway)
# ---------------------------------------------------------------------------

def _kubo_bin() -> str:
    """t265u: repo-local Kubo binary, else one on PATH (fresh checkouts do not ship the binary)."""
    import shutil
    local = Path(__file__).resolve().parents[1] / "bin" / "ipfs"
    return str(local) if local.is_file() else (shutil.which("ipfs") or str(local))


def _set_kubo_repo(env: dict) -> None:
    repo = Path(__file__).resolve().parents[1] / "data" / "ipfs-repo"
    if repo.is_dir() or "IPFS_PATH" not in env:
        env["IPFS_PATH"] = str(repo)

def _kubo_alive() -> bool:
    try:
        req = urllib.request.Request("http://127.0.0.1:5001/api/v0/version", method="POST")
        with urllib.request.urlopen(req, timeout=1.5) as r:
            return r.status == 200
    except Exception:
        return False


def test_live_kubo_public_and_encrypted_roundtrip(tmp_path):
    if not _kubo_alive():
        pytest.skip("Local Kubo daemon not running on 127.0.0.1:5001")
    if not Path(_kubo_bin()).is_file():
        pytest.skip("local bin/ipfs binary not bundled in public export")

    db = DB.Database(tmp_path / "live.db")
    store = IPFS.IpfsStore(db, key_dir=tmp_path / "keys")

    # 4a. Public snapshot: pin -> cat via Kubo RPC -> GET via local Gateway 127.0.0.1:8080
    pub_payload = {"kind": "t255u_test_public", "mode": "PAPER", "mainnet": "BLOCKED"}
    pub = store.pin_snapshot(pub_payload, snapshot_type="nodes_senders", account_id="owner", encrypt=False)
    assert pub["ipfs_pinned"] is True
    assert pub["spof_free"] is True
    assert pub["redundancy_count"] >= 2
    assert pub["cid"].startswith("b")

    got_rpc = store.retrieve(pub["cid"], account_id="owner")
    assert got_rpc["served_by"] == "kubo_rpc_primary"
    assert got_rpc["failover_used"] is False
    assert got_rpc["sha256_verified"] is True
    assert got_rpc["payload"] == pub_payload

    # Force failover past RPC -> Gateway 127.0.0.1:8080 serves the exact verified bytes
    gw_store = IPFS.IpfsStore(db, key_dir=tmp_path / "keys", rpc_urls=["http://127.0.0.1:59994"], gateway_urls=["http://127.0.0.1:8080"], timeout=2.0)
    got_gw = gw_store.retrieve(pub["cid"], account_id="owner")
    assert got_gw["served_by"] == "kubo_gateway_local"
    assert got_gw["failover_used"] is True
    assert got_gw["sha256_verified"] is True
    assert got_gw["payload"] == pub_payload

    # 4b. Encrypted snapshot: verify raw bytes on Kubo are AES-256-GCM ciphertext (plaintext NOT exposed)
    enc_payload = {"kind": "t255u_test_reserves", "reserve_label": "encreazeReserves", "balance_usd": "0.00"}
    enc = store.pin_snapshot(enc_payload, snapshot_type="reserves", account_id="owner", encrypt=True)
    assert enc["ipfs_pinned"] is True
    assert enc["encrypted"] is True

    raw_on_gw = urllib.request.urlopen(f"http://127.0.0.1:8080/ipfs/{enc['cid']}", timeout=3.0).read().decode("utf-8")
    assert "AES-256-GCM" in raw_on_gw
    assert "t255u_test_reserves" not in raw_on_gw

    got_enc = store.retrieve(enc["cid"], account_id="owner", decrypt=True)
    assert got_enc["encrypted"] is True
    assert got_enc["decrypted"] is True
    assert got_enc["payload"] == enc_payload
    # t260u: do not leave test pins behind in the live local Kubo repo
    import os, subprocess
    env = {k: v for k, v in os.environ.items() if k not in ("STELLAR_DESK_SECRET", "ROUTINE_WEBHOOK_SECRET_52E89E851DF4")}
    _set_kubo_repo(env)
    for cid_ in (pub["cid"], enc["cid"]):
        subprocess.run([_kubo_bin(), "pin", "rm", cid_], env=env, capture_output=True, timeout=20)


# ---------------------------------------------------------------------------
# 5. HTTP API RBAC, account scoping, and strict CSP checks
# ---------------------------------------------------------------------------
def _req(base: str, method: str, path: str, body: dict | None = None, cookie: str | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {}
    if body is not None:
        headers["Content-Type"] = "application/json"
        headers["X-Encreaze"] = "paper"
    if cookie:
        headers["Cookie"] = cookie
    req = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5.0) as r:
            return r.status, dict(r.headers), json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = {"raw": raw}
        return e.code, dict(e.headers), parsed


def test_http_ipfs_rbac_scoping_and_strict_csp(tmp_path):
    if not Path(_kubo_bin()).is_file():
        pytest.skip("local bin/ipfs binary not bundled in public export")
    import socket
    from encreaze_app.accounts import AccountApps
    acct_dir = tmp_path / "accounts"
    acct_dir.mkdir(mode=0o700)
    auth = Auth(acct_dir / "users.json", iterations=1000)
    pool = AccountApps(tmp_path / "ledger", chain_reader=False)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = make_server(pool, port=port, auth=auth, require_login=True, ops_dir=tmp_path / "ops")
    base = f"http://127.0.0.1:{port}"
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        # 5a. Logged-out requests rejected with 401
        for method, path, body in (
            ("GET", "/api/ipfs/status", None),
            ("GET", "/api/ipfs/snapshots", None),
            ("POST", "/api/ipfs/snapshot", {"snapshot_type": "nodes_senders"}),
        ):
            st, _, _ = _req(base, method, path, body=body)
            assert st == 401, f"Expected 401 on {method} {path}, got {st}"

        # 5b. Sign up owner and non-owner
        owner_pw = "OwnerStrongPass!2026"
        user_pw = "UserStrongPass!2026"
        st, _, _ = _req(base, "POST", "/api/auth/signup", {"email": OWNER_EMAIL_T, "password": owner_pw})
        assert st == 200
        st, hdrs, _ = _req(base, "POST", "/api/auth/login", {"email": OWNER_EMAIL_T, "password": owner_pw})
        assert st == 200
        owner_cookie = hdrs["Set-Cookie"].split(";", 1)[0]

        st, _, _ = _req(base, "POST", "/api/auth/signup", {"email": "member@example.com", "password": user_pw})
        assert st == 200
        st, hdrs, _ = _req(base, "POST", "/api/auth/login", {"email": "member@example.com", "password": user_pw})
        assert st == 200
        user_cookie = hdrs["Set-Cookie"].split(";", 1)[0]

        # 5c. Non-owner cannot POST /api/ipfs/snapshot -> 403 OWNER_ONLY
        st, _, body = _req(base, "POST", "/api/ipfs/snapshot", {"snapshot_type": "nodes_senders"}, cookie=user_cookie)
        assert st == 403
        assert body["error"]["code"] == "OWNER_ONLY"

        # 5d. Owner pins a snapshot -> 200; non-owner cannot see owner's snapshot in list or /api/ipfs/cat/<cid>
        st, _, snap = _req(base, "POST", "/api/ipfs/snapshot", {"snapshot_type": "reserves", "encrypt": True}, cookie=owner_cookie)
        assert st == 200
        cid = snap["cid"]

        st, _, u_list = _req(base, "GET", "/api/ipfs/snapshots", cookie=user_cookie)
        assert st == 200
        assert u_list["count"] == 0

        st, _, _ = _req(base, "GET", f"/api/ipfs/cat/{cid}", cookie=user_cookie)
        assert st == 404

        st, _, o_cat = _req(base, "GET", f"/api/ipfs/cat/{cid}", cookie=owner_cookie)
        assert st == 200
        assert o_cat["sha256_verified"] is True
        assert o_cat["decrypted"] is True

        # 5e. /api/ipfs/status returns all 6 requested modules
        st, _, ipfs_st = _req(base, "GET", "/api/ipfs/status", cookie=owner_cookie)
        assert st == 200
        for sym in (
            "instilledInteroperability",
            "zeropointAbilities",
            "zeropointIntelligence",
            "zeropointLuck",
            "zeropointReserve",
            "zeropointReserves",
        ):
            assert sym in ipfs_st["modules"]

        # 5f. Strict CSP without 'unsafe-inline' intact
        st, hdrs, health = _req(base, "GET", "/api/health")
        assert st == 200
        assert "'unsafe-inline'" not in hdrs.get("Content-Security-Policy", "")
        assert "style-src 'self'" in SECURITY_HEADERS["Content-Security-Policy"]
        assert health["ipfs_multi_tier"] is True
        for html_name in ("testnet.html", "manage-company.html"):
            txt = (Path(__file__).resolve().parents[1] / "web" / html_name).read_text(encoding="utf-8")
            assert "style=" not in txt, f"inline style= found in {html_name}"
    finally:
        srv.shutdown()
        srv.server_close()
        # t260u: remove pins this test server created in the live local Kubo repo
        import os, sqlite3, subprocess
        dbp = tmp_path / "data" / "encreaze.db"
        if dbp.exists() and _kubo_alive():
            env = {k: v for k, v in os.environ.items() if k not in ("STELLAR_DESK_SECRET", "ROUTINE_WEBHOOK_SECRET_52E89E851DF4")}
            _set_kubo_repo(env)
            for (cid_,) in sqlite3.connect(str(dbp)).execute("SELECT cid FROM ipfs_snapshots"):
                if not cid_.startswith("local-sha256-"):
                    subprocess.run([_kubo_bin(), "pin", "rm", cid_], env=env, capture_output=True, timeout=20)
