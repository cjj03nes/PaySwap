"""t263u: staging deployment preflight regressions.

- PostgreSQL adapter must expose the v3 ipfs_snapshots methods (they were orphaned as nested
  functions inside validate_ddl, so a PostgreSQL-backed staging server would fail on IPFS snapshots).
- migrate_db dry-run / migrate carries ipfs_snapshots rows.
- deploy/render.yaml declares the off-box IPFS pinning placeholders with sync: false and never arms mainnet.
"""
from __future__ import annotations

import json
import re
from contextlib import contextmanager

from encreaze_app import config as C
from encreaze_app import db as DB
from encreaze_app import db_pg as PG
from encreaze_app import migrate_db as MIGCLI


class _Cur:
    def __init__(self, log):
        self.log = log
        self.description = None
        self._rows = []
        self.rowcount = 1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.log.append((sql, params))
        low = sql.strip().lower()
        if low.startswith("select coalesce(max(version), 0)"):
            self.description = [("version",)]
            self._rows = [(1,)]
        elif "returning *" in low and "insert into ipfs_snapshots" in low:
            cols = ["cid", "snapshot_type", "account_id", "encrypted", "sha256", "size_bytes", "tiers_json", "payload_mirror", "created_at"]
            self.description = [(c,) for c in cols]
            self._rows = [tuple(params)]
        else:
            self.description = []
            self._rows = []

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _Conn:
    def __init__(self, log):
        self.log = log

    def cursor(self):
        return _Cur(self.log)

    def commit(self):
        pass

    def rollback(self):
        pass


class _Pool:
    def __init__(self):
        self.log = []
        self.conn = _Conn(self.log)

    @contextmanager
    def connection(self):
        yield self.conn

    def close(self):
        pass


def test_postgres_adapter_exposes_ipfs_snapshot_methods():
    for name in ("record_ipfs_snapshot", "get_ipfs_snapshot", "list_ipfs_snapshots"):
        assert callable(getattr(PG.PostgresDB, name, None)), f"PostgresDB.{name} missing"


def test_postgres_record_ipfs_snapshot_is_parameterized():
    pool = _Pool()
    pg = PG.PostgresDB("postgresql://u:p@127.0.0.1:5432/encreaze", pool=pool, auto_migrate=False)
    hostile = "bafk'; DROP TABLE ipfs_snapshots; --"
    row = pg.record_ipfs_snapshot(
        cid=hostile, snapshot_type="nodes_senders", account_id="company", encrypted=False,
        sha256="ab" * 32, size_bytes=12, tiers=[{"tier": "db_mirror"}], payload_mirror='{"ok":true}',
    )
    calls = [c for c in pool.log if "INSERT INTO ipfs_snapshots" in c[0]]
    assert len(calls) == 1
    assert hostile not in calls[0][0]
    assert hostile in calls[0][1]
    assert row["cid"] == hostile and row["snapshot_type"] == "nodes_senders"


def test_migrate_cli_counts_and_migrates_ipfs_snapshots(tmp_path):
    (tmp_path / "accounts").mkdir()
    (tmp_path / "data").mkdir()
    (tmp_path / "ledger").mkdir()
    db = DB.Database(tmp_path / "data" / "encreaze.db")
    db.record_ipfs_snapshot(
        cid="bafkreitest0001", snapshot_type="nodes_senders", account_id="company", encrypted=False,
        sha256="cd" * 32, size_bytes=20, tiers=[{"tier": "db_mirror", "status": "mirrored"}], payload_mirror='{"n":1}',
    )
    db.record_ipfs_snapshot(
        cid="bafkreitest0002", snapshot_type="reserves", account_id="company", encrypted=True,
        sha256="ef" * 32, size_bytes=30, tiers=[{"tier": "db_mirror", "status": "mirrored"}], payload_mirror='{"ciphertext":"zz"}',
    )
    assert db.schema_version() == 3

    dr = MIGCLI.dry_run(root=tmp_path)
    assert dr["writes"] == 0
    assert dr["would_migrate"]["ipfs_snapshots"] == 2
    assert dr["ddl"]["ipfs_snapshots_table"] is True
    assert dr["source_sqlite"]["schema_version"] == 3
    assert dr["source_sqlite"]["tables"]["ipfs_snapshots"] == 2

    pool = _Pool()
    res = MIGCLI.migrate_to_target("postgresql://u:p@127.0.0.1:5432/encreaze", root=tmp_path, pg_pool=pool)
    assert res["migrated"]["ipfs_snapshots"] == 2
    assert res["migrated"] == dr["would_migrate"]
    inserts = [c for c in pool.log if "INSERT INTO ipfs_snapshots" in c[0]]
    assert len(inserts) == 2
    assert {c[1][0] for c in inserts} == {"bafkreitest0001", "bafkreitest0002"}


def test_render_blueprint_has_offbox_ipfs_placeholders_and_no_mainnet_arming():
    ry = (C.ROOT / "deploy" / "render.yaml").read_text()
    for key in ("ENCREAZE_PINATA_JWT", "ENCREAZE_IPFS_REMOTE_PIN_URL", "ENCREAZE_IPFS_REMOTE_PIN_TOKEN", "ENCREAZE_IPFS_REMOTE_GATEWAYS"):
        m = re.search(rf"- key: {key}\n\s+sync: false\n", ry)
        assert m, f"{key} must be declared with sync: false"
    assert not re.search(r"^\s*- key: STELLAR_MAINNET_ARMED", ry, re.M)
    assert "value: PAPER" in ry
    env = (C.ROOT / "deploy" / ".env.production.example").read_text()
    for key in ("ENCREAZE_PINATA_JWT", "ENCREAZE_IPFS_REMOTE_PIN_URL", "ENCREAZE_IPFS_REMOTE_PIN_TOKEN", "ENCREAZE_IPFS_REMOTE_GATEWAYS"):
        assert re.search(rf"^{key}=\s*$", env, re.M), f"{key} must be an empty placeholder"
    assert not re.search(r"^STELLAR_MAINNET_ARMED=", env, re.M)
    # No JWT-shaped value anywhere in deploy artifacts
    jwt = re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")
    for f in (C.ROOT / "deploy").iterdir():
        assert not jwt.search(f.read_text()), f"JWT-like value in {f}"
    assert not jwt.search((C.ROOT / "netlify.toml").read_text())
    json.dumps(PG.validate_ddl())

# ---------------------------------------------------------------------------
# t265u: opt-in container bind guard tests (moved here per request)

import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest

from encreaze_app.server import make_server, resolve_bind_host, resolve_port

ROOT = C.ROOT
CLEAN = ("ENCREAZE_ALLOW_CONTAINER_BIND", "ENCREAZE_BIND_HOST", "ENCREAZE_ALLOWED_HOSTS", "PORT",
         "STELLAR_DESK_SECRET", "ROUTINE_WEBHOOK_SECRET_52E89E851DF4", "STELLAR_MAINNET_ARMED", "ENCREAZE_PINATA_JWT")


@pytest.fixture(autouse=True)
def _clean_bind_env(monkeypatch):
    for k in CLEAN:
        monkeypatch.delenv(k, raising=False)


def test_default_bind_host_is_loopback():
    assert C.BIND_HOST == "127.0.0.1"
    assert resolve_bind_host() == "127.0.0.1"
    assert resolve_bind_host(None) == "127.0.0.1"
    assert resolve_bind_host("127.0.0.1") == "127.0.0.1"


@pytest.mark.parametrize("allow,hosts", [(None, None), ("1", None), ("1", "  , "), (None, "staging.encreaze.example"),
                                          ("true", "staging.encreaze.example"), ("0", "staging.encreaze.example")])
def test_container_bind_refused_without_both_opt_ins(monkeypatch, allow, hosts):
    if allow is not None:
        monkeypatch.setenv("ENCREAZE_ALLOW_CONTAINER_BIND", allow)
    if hosts is not None:
        monkeypatch.setenv("ENCREAZE_ALLOWED_HOSTS", hosts)
    with pytest.raises(SystemExit, match="refusing to bind"):
        resolve_bind_host("0.0.0.0")


@pytest.mark.parametrize("host", ["::", "localhost", "10.0.0.5", "192.168.1.2"])
def test_other_hosts_always_refused(monkeypatch, host):
    monkeypatch.setenv("ENCREAZE_ALLOW_CONTAINER_BIND", "1")
    monkeypatch.setenv("ENCREAZE_ALLOWED_HOSTS", "staging.encreaze.example")
    with pytest.raises(SystemExit, match="refusing to bind"):
        resolve_bind_host(host)


def test_make_server_refuses_container_bind_by_default(app):
    with pytest.raises(SystemExit):
        make_server(app, 0, host="0.0.0.0")


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def test_container_bind_accepted_with_opt_in(monkeypatch, app):
    monkeypatch.setenv("ENCREAZE_ALLOW_CONTAINER_BIND", "1")
    monkeypatch.setenv("ENCREAZE_BIND_HOST", "0.0.0.0")
    monkeypatch.setenv("ENCREAZE_ALLOWED_HOSTS", "staging.encreaze.example")
    assert resolve_bind_host("0.0.0.0") == "0.0.0.0"
    srv = make_server(app, 0, host="0.0.0.0", require_login=False)
    try:
        assert srv.server_address[0] == "0.0.0.0"
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/health", headers={"Host": "staging.encreaze.example"})
        with urllib.request.urlopen(req, timeout=5) as r:
            assert r.status == 200
        bad = urllib.request.Request(f"http://127.0.0.1:{port}/api/health", headers={"Host": "evil.example"})
        with pytest.raises(urllib.error.HTTPError) as ei:
            urllib.request.urlopen(bad, timeout=5)
        assert ei.value.code == 421
    finally:
        srv.shutdown()
        srv.server_close()


def test_port_resolution(monkeypatch):
    assert resolve_port(None) == 8795
    monkeypatch.setenv("PORT", "10000")
    assert resolve_port(None) == 10000
    assert resolve_port(9123) == 9123
    monkeypatch.setenv("PORT", "abc")
    with pytest.raises(SystemExit):
        resolve_port(None)


def _cli_env(**extra):
    env = {k: v for k, v in os.environ.items() if k not in CLEAN}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update(extra)
    return env


def _run_cli(tmp_path, args, env, wait_health=None):
    cmd = [sys.executable, "-m", "encreaze_app", "--ledger-dir", str(tmp_path / "ledger"), "--ops-dir", str(tmp_path / "ops"), "serve",
           "--accounts", str(tmp_path / "accounts" / "users.json"), *args]
    p = subprocess.Popen(cmd, cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if wait_health is None:
        out, err = p.communicate(timeout=20)
        return p.returncode, out, err
    deadline = time.time() + 20
    while time.time() < deadline:
        if p.poll() is not None:
            out, err = p.communicate()
            return p.returncode, out, err
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{wait_health[0]}/api/health", headers={"Host": wait_health[1]})
            with urllib.request.urlopen(req, timeout=2) as r:
                return "running", r.status, p
        except Exception:
            time.sleep(0.2)
    return "timeout", None, p


@pytest.mark.parametrize("args,extra", [
    (["--host", "0.0.0.0"], {}),
    (["--host", "0.0.0.0"], {"ENCREAZE_ALLOW_CONTAINER_BIND": "1"}),
    (["--host", "0.0.0.0"], {"ENCREAZE_ALLOWED_HOSTS": "staging.encreaze.example"}),
    ([], {"ENCREAZE_BIND_HOST": "0.0.0.0"}),
    ([], {"ENCREAZE_BIND_HOST": "0.0.0.0", "ENCREAZE_ALLOW_CONTAINER_BIND": "1"}),
])
def test_cli_refuses_container_bind_without_opt_in(tmp_path, args, extra):
    code, out, err = _run_cli(tmp_path, [*args, "--port", str(_free_port())], _cli_env(**extra))
    assert code == 2, (code, out, err)
    assert "refusing to bind 0.0.0.0" in err


def _listeners():
    return subprocess.run(["ss", "-ltnH"], capture_output=True, text=True).stdout


def test_cli_container_bind_with_opt_in_and_port_env(tmp_path):
    port = _free_port()
    env = _cli_env(ENCREAZE_ALLOW_CONTAINER_BIND="1", ENCREAZE_BIND_HOST="0.0.0.0",
                   ENCREAZE_ALLOWED_HOSTS="staging.encreaze.example", PORT=str(port))
    state, status, p = _run_cli(tmp_path, [], env, wait_health=(port, "staging.encreaze.example"))
    try:
        assert state == "running", (state, status)
        assert status == 200
        assert re.search(rf"^LISTEN\s+\S+\s+\S+\s+0\.0\.0\.0:{port}\s", _listeners(), re.M), _listeners()
    finally:
        if hasattr(p, "terminate"):
            p.terminate()
            p.wait(timeout=10)


def test_cli_default_binds_loopback_only(tmp_path):
    port = _free_port()
    state, status, p = _run_cli(tmp_path, ["--port", str(port)], _cli_env(PORT="1"), wait_health=(port, f"127.0.0.1:{port}"))
    try:
        assert state == "running" and status == 200
        lst = _listeners()
        assert re.search(rf"^LISTEN\s+\S+\s+\S+\s+127\.0\.0\.1:{port}\s", lst, re.M), lst
        assert not re.search(rf"0\.0\.0\.0:{port}\s", lst)
    finally:
        if hasattr(p, "terminate"):
            p.terminate()
            p.wait(timeout=10)


def test_deploy_configs_declare_container_bind_opt_in_and_no_mainnet():
    df = (ROOT / "deploy" / "Dockerfile").read_text()
    assert "ENCREAZE_ALLOW_CONTAINER_BIND=1" in df and "ENCREAZE_BIND_HOST=0.0.0.0" in df
    assert '"--port"' not in df.split("CMD", 1)[1]
    ry = (ROOT / "deploy" / "render.yaml").read_text()
    assert re.search(r"- key: ENCREAZE_ALLOW_CONTAINER_BIND\n\s+value: \"1\"", ry)
    assert re.search(r"- key: ENCREAZE_BIND_HOST\n\s+value: 0\.0\.0\.0", ry)
    assert re.search(r"- key: ENCREAZE_ALLOWED_HOSTS\n\s+sync: false", ry)
    assert not re.search(r"^\s*- key: STELLAR_MAINNET_ARMED", ry, re.M)
    assert "value: PAPER" in ry
