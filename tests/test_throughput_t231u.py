"""t231u throughput scenarios (paper only, in-process throwaway server, offline price fixtures, random test passwords never printed).
Each test measures real wall-clock numbers. When ENCREAZE_THROUGHPUT_OUT is set, the measurements are appended there as JSON lines (the t231u report
quotes them). Assertions are correctness first (no lost, duplicated or overdrawn writes) with deliberately low speed floors, so slower machines pass."""
import json
import os
import secrets
import statistics
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest

from test_accounts_t205u import Client
from test_launch_t227u import serve


@pytest.fixture
def site(tmp_path, mk, fetch):
    s, base, pool, auth = serve(tmp_path, mk, fetch, limits={"account_write": (100000, 100000), "account_live": (100000, 100000), "anon_api": (100000, 100000)})
    yield base, pool, auth
    s.shutdown()
    s.server_close()


def record(name, **m):
    out = os.environ.get("ENCREAZE_THROUGHPUT_OUT")
    if out:
        with open(out, "a") as f:
            f.write(json.dumps({"scenario": name, **m}) + "\n")


def jpost(base, cookie, path, body):
    req = urllib.request.Request(base + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"Cookie": cookie, "Content-Type": "application/json", "X-Encreaze": "paper"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def timed(fn, n, workers):
    lat, codes = [], []
    lock = threading.Lock()
    def one(i):
        t0 = time.perf_counter()
        s = fn(i)
        dt = time.perf_counter() - t0
        with lock:
            lat.append(dt)
            codes.append(s)
    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(one, range(n)))
    wall = time.perf_counter() - t0
    lat.sort()
    return {"requests": n, "workers": workers, "wall_s": round(wall, 3), "rps": round(n / wall, 1), "p50_ms": round(statistics.median(lat) * 1000, 1),
            "p95_ms": round(lat[int(len(lat) * 0.95) - 1] * 1000, 1), "max_ms": round(lat[-1] * 1000, 1)}, codes


def post(base, cookie, path, body, key):
    req = urllib.request.Request(base + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"Cookie": cookie, "Content-Type": "application/json", "X-Encreaze": "paper", "Idempotency-Key": key})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def test_throughput_health_endpoint(site):
    base, pool, auth = site
    def get(i):
        with urllib.request.urlopen(base + "/api/health", timeout=30) as r:
            return r.status
    m, codes = timed(get, 400, 16)
    record("GET /api/health", **m)
    assert codes.count(200) == 400 and m["rps"] > 20


def test_throughput_paper_receives_no_lost_or_duplicated_writes(site):
    base, pool, auth = site
    email = "tp-recv-t231u@example.com"
    c = Client(base).signup_login(email)
    m, codes = timed(lambda i: post(base, c.cookie, "/api/receive", {"asset": "USDC", "units": "1.5", "note": f"r{i}"}, secrets.token_hex(12)), 200, 8)
    record("POST /api/receive (unique Idempotency-Keys)", **m)
    app = pool.for_account(auth.account_id(email))
    n = sum(1 for e in app.wallet.records() if e["event"] == "WALLET_RECEIVE")
    assert codes.count(200) == 200 and n == 200 and app.wallet.balances()["USDC"] == Decimal("300")
    assert app.wallet.ledger.verify()["ok"] if hasattr(app.wallet.ledger, "verify") else True
    assert m["rps"] > 5


def test_throughput_mixed_receive_send_swap_keeps_exact_balances(site):
    base, pool, auth = site
    email = "tp-mixed-t231u@example.com"
    c = Client(base).signup_login(email)
    assert post(base, c.cookie, "/api/receive", {"asset": "USDC", "units": "1000"}, secrets.token_hex(12)) == 200
    assert post(base, c.cookie, "/api/receive", {"asset": "SOL", "units": "100"}, secrets.token_hex(12)) == 200
    to = "So11111111111111111111111111111111111111112"
    def act(i):
        k = i % 3
        if k == 0:
            return post(base, c.cookie, "/api/receive", {"asset": "USDC", "units": "2"}, secrets.token_hex(12))
        if k == 1:
            return post(base, c.cookie, "/api/send", {"asset": "USDC", "units": "1", "to": to}, secrets.token_hex(12))
        st, pv = jpost(base, c.cookie, "/api/swap", {"source": "wallet:SOL", "to": "USDC", "units": "0.5", "dry_run": True})   # t236u: quote shown first
        return post(base, c.cookie, "/api/swap", {"source": "wallet:SOL", "to": "USDC", "units": "0.5", "quote_id": pv.get("quote_id")}, secrets.token_hex(12))
    m, codes = timed(act, 150, 8)
    record("mixed receive / send / swap", **m)
    app = pool.for_account(auth.account_id(email))
    b = app.wallet.balances()
    assert codes.count(200) == 150
    assert b["USDC"] == Decimal(1000) + 50 * 2 - 50 * 1 + 50 * Decimal("0.5") * 100 and b["SOL"] == Decimal(100) - 50 * Decimal("0.5")


def test_throughput_duplicate_storm_applies_once(site):
    base, pool, auth = site
    email = "tp-dup-t231u@example.com"
    c = Client(base).signup_login(email)
    key = secrets.token_hex(12)
    m, codes = timed(lambda i: post(base, c.cookie, "/api/receive", {"asset": "USDC", "units": "9"}, key), 120, 12)
    record("duplicate storm: 120 copies of one request id", **m)
    app = pool.for_account(auth.account_id(email))
    n = sum(1 for e in app.wallet.records() if e["event"] == "WALLET_RECEIVE")
    assert n == 1 and set(codes) <= {200, 409} and app.wallet.balances()["USDC"] == Decimal(9)


def test_throughput_overview_under_concurrent_readers(site):
    base, pool, auth = site
    cs = [Client(base).signup_login(f"tp-ov{i}-t231u@example.com") for i in range(4)]
    def get(i):
        req = urllib.request.Request(base + "/api/overview", headers={"Cookie": cs[i % 4].cookie})
        with urllib.request.urlopen(req, timeout=60) as r:
            d = json.loads(r.read())
            assert "balance" in d and "assets" in d
            return r.status
    m, codes = timed(get, 60, 8)
    record("GET /api/overview (4 accounts, offline price fixtures)", **m)
    assert codes.count(200) == 60
