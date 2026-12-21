"""t260u: IPFS hardening (L-1 secret scan, L-2 mandatory reserves encryption, info: CID/redirect/size/tracked-only reads)
and Step 2 off-box pinning tier (Pinata + PSA + remote gateway failover). All remote services are REAL local http.server
mocks on 127.0.0.1; no fabricated results."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from encreaze_app import db as DB
from encreaze_app import ipfs_store as IPFS
from encreaze_app.auth import Auth
from encreaze_app.noncustodial import b58encode
from encreaze_app import config as C
from encreaze_app.server import make_server

OWNER_EMAIL_T = C.OWNER_EMAIL   # t265u: the configured owner account (synthetic in tests; conftest sets ENCREAZE_OWNER_EMAIL)

OFFLINE_RPC = ["http://127.0.0.1:59981"]
OFFLINE_GW = ["http://127.0.0.1:59982"]
ENV_KEYS = ("ENCREAZE_PINATA_JWT", "ENCREAZE_PINATA_API_URL", "ENCREAZE_IPFS_REMOTE_PIN_URL",
            "ENCREAZE_IPFS_REMOTE_PIN_TOKEN", "ENCREAZE_IPFS_REMOTE_GATEWAYS")
_REPO = Path(__file__).resolve().parents[1]
KUBO = str(_REPO / "bin" / "ipfs") if (_REPO / "bin" / "ipfs").is_file() else (shutil.which("ipfs") or str(_REPO / "bin" / "ipfs"))   # t265u: repo-relative, else PATH
KUBO_REPO = str(_REPO / "data" / "ipfs-repo")


@pytest.fixture(autouse=True)
def _clear_remote_env(monkeypatch):
    for k in ENV_KEYS:
        monkeypatch.delenv(k, raising=False)


def _store(tmp_path, **kw):
    db = DB.Database(tmp_path / "t.db")
    kw.setdefault("rpc_urls", OFFLINE_RPC)
    kw.setdefault("gateway_urls", OFFLINE_GW)
    kw.setdefault("timeout", 1.0)
    return db, IPFS.IpfsStore(db, key_dir=tmp_path / "keys", **kw)


def _kubo_env():
    env = {k: v for k, v in os.environ.items() if k not in ("STELLAR_DESK_SECRET", "ROUTINE_WEBHOOK_SECRET_52E89E851DF4")}
    if Path(KUBO_REPO).is_dir() or "IPFS_PATH" not in env:
        env["IPFS_PATH"] = KUBO_REPO
    return env


def _kubo_alive() -> bool:
    try:
        with urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:5001/api/v0/version", method="POST"), timeout=1.5) as r:
            return r.status == 200
    except Exception:
        return False


def _ipfs_cli(*args, stdin: bytes | None = None):
    return subprocess.run([KUBO, *args], env=_kubo_env(), input=stdin, capture_output=True, timeout=30)


def _cidv1_raw(data: bytes) -> str:
    """CIDv1 (raw codec, sha2-256), identical to Kubo 'ipfs add --cid-version=1' for small files."""
    mh = b"\x01\x55\x12\x20" + hashlib.sha256(data).digest()
    return "b" + base64.b32encode(mh).decode().lower().rstrip("=")


def _canon(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


# ---------------------------------------------------------------------------
# Mock remote services (real HTTP servers on 127.0.0.1)
# ---------------------------------------------------------------------------
class _MockState:
    def __init__(self):
        self.pinata_auth: list = []
        self.pinata_bodies: list = []
        self.psa_auth: list = []
        self.psa_bodies: list = []
        self.blocks: dict = {}
        self.mode = "ok"  # ok | redirect | big | tamper


def _make_handler(state: _MockState):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body: bytes, ctype="application/json", extra=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            auth = self.headers.get("Authorization")
            if self.path.startswith("/data/testAuthentication"):
                state.pinata_auth.append(auth)
                return self._send(200 if auth == "Bearer test-pinata-jwt" else 401, b'{"message":"ok"}')
            if self.path.startswith("/pins"):
                state.psa_auth.append(auth)
                return self._send(200 if auth == "Bearer test-psa-token" else 401, b'{"count":0,"results":[]}')
            if self.path.startswith("/ipfs/"):
                cid = self.path.split("/ipfs/", 1)[1]
                if state.mode == "redirect":
                    return self._send(302, b"", extra={"Location": "http://127.0.0.1:1/ipfs/" + cid})
                if state.mode == "big":
                    return self._send(200, b"x" * (IPFS.MAX_IPFS_READ_BYTES + 10), "application/octet-stream")
                data = state.blocks.get(cid)
                if data is None:
                    return self._send(404, b"not found", "text/plain")
                if state.mode == "tamper":
                    data = data + b" "
                return self._send(200, data, "application/octet-stream")
            return self._send(404, b"{}")

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n)
            auth = self.headers.get("Authorization")
            if self.path == "/pinning/pinFileToIPFS":
                state.pinata_auth.append(auth)
                state.pinata_bodies.append((self.headers.get("Content-Type"), body))
                if auth != "Bearer test-pinata-jwt":
                    return self._send(401, b'{"error":"unauthorized"}')
                ctype = self.headers.get("Content-Type")
                boundary = ("--" + ctype.split("boundary=", 1)[1]).encode()
                first = body.split(boundary)[1]
                file_bytes = first.split(b"\r\n\r\n", 1)[1][:-2]
                cid = _cidv1_raw(file_bytes)
                state.blocks[cid] = file_bytes
                return self._send(200, json.dumps({"IpfsHash": cid, "PinSize": len(file_bytes), "Timestamp": "t"}).encode())
            if self.path == "/pins":
                state.psa_auth.append(auth)
                state.psa_bodies.append(json.loads(body.decode()))
                if auth != "Bearer test-psa-token":
                    return self._send(401, b'{"error":"unauthorized"}')
                cid = json.loads(body.decode())["cid"]
                return self._send(202, json.dumps({"requestid": "req-123", "status": "queued", "created": "t",
                                                   "pin": {"cid": cid, "name": "x"}, "delegates": []}).encode())
            return self._send(404, b"{}")
    return H


@pytest.fixture
def mock_remote():
    state = _MockState()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    state.url = "http://127.0.0.1:%d" % srv.server_address[1]
    try:
        yield state
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# L-1: recursive secret refusal
# ---------------------------------------------------------------------------
def _solana_secret_b58() -> str:
    return b58encode(bytes(range(64)))


L1_CASES = {
    "base58_solana_top": lambda: {"k": _solana_secret_b58()},
    "base58_solana_nested": lambda: {"a": {"b": [{"c": "wallet export: " + _solana_secret_b58()}]}},
    "embedded_hex_sentence": lambda: {"note": "the key is " + "ab" * 32 + " keep safe"},
    "embedded_hex_in_hash_field_with_text": lambda: {"sha256": "digest " + "cd" * 32},
    "embedded_0x_hex": lambda: {"items": ["0x" + "ef" * 32]},
    "byte_array_64": lambda: {"outer": {"arr": list(range(64))}},
    "jwt_nested": lambda: {"deep": [{"tok": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N"}]},
    "secret_in_dict_key": lambda: {"S" + "A" * 55: "x"},
    "pem_nested": lambda: {"a": [{"b": "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----"}]},
    "stellar_seed_nested": lambda: {"a": {"b": "S" + "B" * 55}},
}


@pytest.mark.parametrize("name", sorted(L1_CASES))
def test_l1_recursive_secret_refusal(tmp_path, name):
    db, store = _store(tmp_path)
    with pytest.raises(IPFS.IpfsError) as exc:
        store.pin_snapshot(L1_CASES[name](), snapshot_type="custom")
    assert exc.value.status == 400 and exc.value.code == "SECRET_REFUSED"
    assert db.list_ipfs_snapshots() == []


def test_l1_legit_metadata_allowed(tmp_path):
    db, store = _store(tmp_path)
    payload = {
        "sha256": "09d71464e90509e1b07ee6e985bee8177b4923da194625f660b791240ecf031c",
        "tx_hash": "0x" + "12" * 32,
        "sender_address": "F3umEjswLSYnkAp2TTCdFKG7wrKaC82V24n5keBV2uJ4",
        "cid": "bafkreiaj24kgj2ifbhq3a7xg5gc352axpneshwqziys7myfxsesa5tyddq",
        "nested": {"block_hash": "34" * 32, "list": [1, 2, 3]},
    }
    res = store.pin_snapshot(payload, snapshot_type="nodes_senders")
    assert res["cid"].startswith("local-sha256-")


def test_l1_live_zpe_key_refused_without_echo(tmp_path):
    keys = tmp_path / "keys"
    keys.mkdir(mode=0o700)
    raw_key = os.urandom(32)
    stored = base64.urlsafe_b64encode(raw_key)
    (keys / ".zpe.key").write_bytes(stored)
    os.chmod(keys / ".zpe.key", 0o600)
    db = DB.Database(tmp_path / "t.db")
    store = IPFS.IpfsStore(db, key_dir=keys, rpc_urls=OFFLINE_RPC, gateway_urls=[], timeout=0.5)
    for form in (stored.decode(), raw_key.hex(), base64.b64encode(raw_key).decode()):
        with pytest.raises(IPFS.IpfsError) as exc:
            store.pin_snapshot({"outer": [{"note": "copied " + form + " here"}]}, snapshot_type="custom")
        assert exc.value.code == "SECRET_REFUSED"
        assert form not in exc.value.message
    assert db.list_ipfs_snapshots() == []


# ---------------------------------------------------------------------------
# L-2 + info hardening
# ---------------------------------------------------------------------------
def test_l2_sensitive_defaults_encrypted_and_explicit_false_refused(tmp_path):
    db, store = _store(tmp_path)
    for scope in ("reserves", "company", "accounts", "treasury"):
        res = store.pin_snapshot({"v": 1}, snapshot_type=scope)
        assert res["encrypted"] is True, scope
        row = db.get_ipfs_snapshot(res["cid"])
        assert "AES-256-GCM" in row["payload_mirror"]
        with pytest.raises(IPFS.IpfsError) as exc:
            store.pin_snapshot({"v": 1}, snapshot_type=scope, encrypt=False)
        assert exc.value.status == 400 and exc.value.code == "ENCRYPTION_REQUIRED"
    res = store.pin_snapshot({"snapshot_type": "reserves", "v": 2}, snapshot_type="custom")
    assert res["encrypted"] is True


def test_info_cid_trailing_newline_rejected(tmp_path):
    db, store = _store(tmp_path)
    cid = "bafkreiaj24kgj2ifbhq3a7xg5gc352axpneshwqziys7myfxsesa5tyddq"
    for bad in (cid + "\n", cid + "\r\n", " " + cid, cid + " "):
        with pytest.raises(IPFS.IpfsError) as exc:
            store.retrieve(bad)
        assert exc.value.status == 400 and exc.value.code == "BAD_CID"


def test_info_untracked_cid_rejected(tmp_path):
    db, store = _store(tmp_path)
    with pytest.raises(IPFS.IpfsError) as exc:
        store.retrieve("bafkreiaj24kgj2ifbhq3a7xg5gc352axpneshwqziys7myfxsesa5tyddq")
    assert exc.value.status == 404


def _record(db, cid, data: bytes):
    db.record_ipfs_snapshot(cid=cid, snapshot_type="custom", account_id="owner", encrypted=False,
                            sha256=hashlib.sha256(data).hexdigest(), size_bytes=len(data),
                            tiers=[], payload_mirror=data.decode())


def test_info_redirect_and_oversize_rejected(tmp_path, mock_remote):
    db, store = _store(tmp_path, gateway_urls=[mock_remote.url])
    payload_bytes = _canon({"x": 1})
    cid = _cidv1_raw(payload_bytes)
    _record(db, cid, payload_bytes)
    mock_remote.blocks[cid] = payload_bytes
    assert store.retrieve(cid)["served_by"] == "kubo_gateway_local"
    mock_remote.mode = "redirect"
    got = store.retrieve(cid)
    assert got["served_by"] == "db_mirror"
    assert any(a["tier"] == "kubo_gateway_local" and "redirect" in str(a.get("error")) for a in got["attempts"])
    mock_remote.mode = "big"
    got = store.retrieve(cid)
    assert got["served_by"] == "db_mirror"
    assert any(a["tier"] == "kubo_gateway_local" and a.get("error") == "RESPONSE_TOO_LARGE" for a in got["attempts"])


# ---------------------------------------------------------------------------
# Step 2: off-box pinning
# ---------------------------------------------------------------------------
def test_step2_honest_unconfigured_status(tmp_path):
    db, store = _store(tmp_path)
    st = store.aggregate_status()
    assert st["off_box_redundant"] is False
    assert st["remote_pinning_service"]["configured"] is False
    assert st["remote_pinning_service"]["provider"] is None
    assert st["remote_pinning_service"]["active"] is False
    assert st["remote_gateways"]["configured"] is False and st["remote_gateways"]["count"] == 0
    assert st["modules"]["zeropointReserve"]["ipfs_storage"]["off_box_redundant"] is False
    assert st["modules"]["zeropointReserves"]["ipfs_storage"]["remote_pinning_configured"] is False
    res = store.pin_snapshot({"a": 1}, snapshot_type="custom")
    assert res["remote_pinned"] is False and res["remote_provider"] is None


def test_step2_insecure_remote_urls_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("ENCREAZE_IPFS_REMOTE_GATEWAYS", "http://example.com,https://gateway.example,ftp://x")
    db, store = _store(tmp_path)
    assert store.remote_gateway_urls == ["https://gateway.example"]
    assert store.remote_gateway_rejected == 2


def test_step2_pinata_pin_and_status(tmp_path, mock_remote, monkeypatch):
    monkeypatch.setenv("ENCREAZE_PINATA_JWT", "test-pinata-jwt")
    monkeypatch.setenv("ENCREAZE_PINATA_API_URL", mock_remote.url)
    db, store = _store(tmp_path)
    payload = {"kind": "offbox", "n": 7}
    res = store.pin_snapshot(payload, snapshot_type="custom")
    assert res["remote_provider"] == "pinata"
    assert res["remote_pinned"] is True
    assert res["ipfs_pinned"] is True  # local Kubo offline; remote Pinata supplied the real content CID
    assert res["cid"] == _cidv1_raw(_canon(payload))
    assert "Bearer test-pinata-jwt" in mock_remote.pinata_auth
    ctype, body = mock_remote.pinata_bodies[-1]
    assert ctype.startswith("multipart/form-data") and b'{"cidVersion": 1}' in body
    assert "test-pinata-jwt" not in json.dumps(res)
    st = store.aggregate_status()
    assert st["remote_pinning_service"]["configured"] is True
    assert st["remote_pinning_service"]["provider"] == "pinata"
    assert st["remote_pinning_service"]["active"] is True
    assert st["off_box_redundant"] is True
    monkeypatch.setenv("ENCREAZE_PINATA_JWT", "wrong")
    store2 = IPFS.IpfsStore(db, key_dir=tmp_path / "keys", rpc_urls=OFFLINE_RPC, gateway_urls=[], timeout=1.0)
    st2 = store2.aggregate_status()
    assert st2["remote_pinning_service"]["configured"] is True and st2["off_box_redundant"] is False


def test_step2_psa_pin(tmp_path, mock_remote, monkeypatch):
    if not _kubo_alive():
        pytest.skip("Local Kubo daemon not running")
    if not Path(KUBO).is_file():
        pytest.skip("local bin/ipfs binary not bundled in public export")
    monkeypatch.setenv("ENCREAZE_IPFS_REMOTE_PIN_URL", mock_remote.url)
    monkeypatch.setenv("ENCREAZE_IPFS_REMOTE_PIN_TOKEN", "test-psa-token")
    db = DB.Database(tmp_path / "t.db")
    store = IPFS.IpfsStore(db, key_dir=tmp_path / "keys", gateway_urls=[], timeout=3.0)
    res = store.pin_snapshot({"kind": "t260u_psa_test"}, snapshot_type="custom")
    try:
        assert res["remote_provider"] == "psa"
        assert res["remote_pinned"] is True
        assert res["remote_request_id"] == "req-123"
        assert mock_remote.psa_bodies[-1]["cid"] == res["cid"]
        assert "Bearer test-psa-token" in mock_remote.psa_auth
        st = store.aggregate_status()
        assert st["remote_pinning_service"]["provider"] == "psa" and st["off_box_redundant"] is True
    finally:
        _ipfs_cli("pin", "rm", res["cid"])


def test_step2_remote_gateway_failover_with_sha256(tmp_path, mock_remote, monkeypatch):
    payload = {"kind": "remote-gw", "v": 3}
    payload_bytes = _canon(payload)
    cid = _cidv1_raw(payload_bytes)
    mock_remote.blocks[cid] = payload_bytes
    monkeypatch.setenv("ENCREAZE_IPFS_REMOTE_GATEWAYS", mock_remote.url)
    db, store = _store(tmp_path)  # local Kubo RPC + local gateway offline
    _record(db, cid, payload_bytes)
    got = store.retrieve(cid)
    assert got["served_by"] == "remote_gateway_1"
    assert got["sha256_verified"] is True and got["payload"] == payload
    mock_remote.mode = "tamper"
    got = store.retrieve(cid)
    assert got["served_by"] == "db_mirror"
    assert any(a["tier"] == "remote_gateway_1" and a["status"] == "integrity_mismatch" for a in got["attempts"])
    st = store.aggregate_status()
    assert st["remote_gateways"]["configured"] is True and st["remote_gateways"]["count"] == 1
    assert st["off_box_redundant"] is False


# ---------------------------------------------------------------------------
# HTTP: L-2 via API, tracked-only cat, unindexed live Kubo pin, CSP
# ---------------------------------------------------------------------------
def _req(base, method, path, body=None, cookie=None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {}
    if body is not None:
        headers["Content-Type"] = "application/json"
        headers["X-Encreaze"] = "paper"
    if cookie:
        headers["Cookie"] = cookie
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=8.0) as r:
            return r.status, dict(r.headers), r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read().decode()


def test_http_l2_tracked_only_and_status(tmp_path):
    if not Path(KUBO).is_file():
        pytest.skip("local bin/ipfs binary not bundled in public export")
    from encreaze_app.accounts import AccountApps
    acct_dir = tmp_path / "accounts"
    acct_dir.mkdir(mode=0o700)
    auth = Auth(acct_dir / "users.json", iterations=1000)
    pool = AccountApps(tmp_path / "ledger", chain_reader=False)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = make_server(pool, port=port, auth=auth, require_login=True, ops_dir=tmp_path / "ops")
    base = "http://127.0.0.1:%d" % port
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    stray = None
    try:
        pw = "OwnerStrongPass!2026"
        assert _req(base, "POST", "/api/auth/signup", {"email": OWNER_EMAIL_T, "password": pw})[0] == 200
        st, h, _ = _req(base, "POST", "/api/auth/login", {"email": OWNER_EMAIL_T, "password": pw})
        ck = h["Set-Cookie"].split(";", 1)[0]

        st, _, b = _req(base, "POST", "/api/ipfs/snapshot", {"snapshot_type": "reserves"}, ck)
        assert st == 200 and json.loads(b)["encrypted"] is True
        st, _, b = _req(base, "POST", "/api/ipfs/snapshot", {"snapshot_type": "reserves", "encrypt": False}, ck)
        assert st == 400 and json.loads(b)["error"]["code"] == "ENCRYPTION_REQUIRED"
        st, _, b = _req(base, "POST", "/api/ipfs/snapshot",
                        {"snapshot_type": "custom", "payload": {"note": "k " + _solana_secret_b58()}}, ck)
        assert st == 400 and json.loads(b)["error"]["code"] == "SECRET_REFUSED"

        st, _, b = _req(base, "GET", "/api/ipfs/status", cookie=ck)
        js = json.loads(b)
        assert st == 200 and js["off_box_redundant"] is False and js["remote_pinning_service"]["configured"] is False

        if _kubo_alive():
            stray = _ipfs_cli("add", "-Q", "--cid-version=1", "--pin=true", stdin=b'{"t260u":"unindexed stray pin"}').stdout.decode().strip()
            assert stray.startswith("b")
            st, _, b = _req(base, "GET", "/api/ipfs/cat/" + stray, cookie=ck)
            assert st == 404, (st, b)
            cid = json.loads(_req(base, "GET", "/api/ipfs/snapshots", cookie=ck)[2])["snapshots"][0]["cid"]
            st, _, _ = _req(base, "GET", "/api/ipfs/cat/" + cid + "%0A", cookie=ck)
            assert st == 400
            st, _, b = _req(base, "GET", "/api/ipfs/cat/" + cid, cookie=ck)
            assert st == 200 and json.loads(b)["sha256_verified"] is True

        for page in ("/testnet", "/manage-company"):
            st, h, html = _req(base, "GET", page)
            csp = h.get("Content-Security-Policy", "")
            assert "style-src 'self'" in csp and "script-src 'self'" in csp and "'unsafe-inline'" not in csp
    finally:
        srv.shutdown()
        srv.server_close()
        if stray:
            _ipfs_cli("pin", "rm", stray)
        dbp = tmp_path / "data" / "encreaze.db"
        if dbp.exists() and _kubo_alive():
            c = sqlite3.connect(str(dbp))
            for (cid_,) in c.execute("SELECT cid FROM ipfs_snapshots"):
                if not cid_.startswith("local-sha256-"):
                    _ipfs_cli("pin", "rm", cid_)
