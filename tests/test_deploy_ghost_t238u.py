"""t238u: deployment readiness + PAPER ghostSign / ghostTransfer for deployment. Live sources are replaced by labelled offline fixtures here
(fixture rent / fixture SOL price); nothing is deployed, signed or broadcast."""
import json
import os
import stat
import threading
import urllib.request

import pytest

from encreaze_app import deploy_ghost as DG

FIX_RENT = {82: 1461600, 0: 890880, 1000: 7850880}      # fixture values (offline), not live data


def fixture_rpc(method, params):
    assert method == "getMinimumBalanceForRentExemption"
    return FIX_RENT[params[0]]


def down_rpc(method, params):
    raise OSError("fixture: rpc down")


def price_ok(sym):
    return {"status": "ok", "usd": "100", "source": "fixture"}


def price_down(sym):
    return {"status": "unavailable", "reason": "fixture: down"}


MAN = lambda: {"ok": True, "manifest_sha256": "f" * 64}


def dg(tmp_path, rpc=fixture_rpc):
    return DG.DeployGhost(tmp_path / "ops", rpc=rpc, manifest_check=MAN)


def test_plan_is_paper_nothing_deployed_and_fee_is_zero(tmp_path):
    p = dg(tmp_path).plan(price_ok)
    assert p["mode"] == "LIVE" and p["deployed"] is False and p["ready_to_launch"] is False
    assert all(s["deployed"] is False for s in p["steps"])
    assert p["fees"]["paper_fee_charged_usd"] == "0.00" and p["fees"]["sponsored"] is False and p["fees"]["paymaster"] is None
    ids = [s["id"] for s in p["steps"]]
    assert ids[:3] == ["site_launch_candidate", "pbot_mint", "pbot_protection_program"] and "contract_ethereumLoss" in ids
    mint = p["steps"][1]["network_estimate_without_ghost"]
    assert mint["status"] == "ok" and mint["network_lamports"] == 1461600 + 2 * 5000 and mint["usd"] == "0.14716"
    assert p["steps"][2]["network_estimate_without_ghost"]["status"] == "unavailable"
    assert all(s["network_estimate_without_ghost"]["status"] == "unavailable" for s in p["steps"] if s["kind"] == "paper_contract")
    w, g = p["fees"]["network_estimate_without_ghost"], p["fees"]["network_estimate_with_ghost_if_settled"]
    assert w["lamports"] == 1461600 + 10000 + 5000 and w["charged"] is False and g["lamports"] == 1461600 + 10000 and g["saved_lamports"] == 5000 and g["charged"] is False
    assert all(any("explicit yes" in b for b in s["blockers"]) for s in p["steps"])


def test_failed_rent_feed_is_unavailable_not_filled_in(tmp_path):
    p = dg(tmp_path, rpc=down_rpc).plan(price_ok)
    m = p["steps"][1]["network_estimate_without_ghost"]
    assert m["status"] == "unavailable" and "network_lamports" not in m
    assert p["fees"]["network_estimate_without_ghost"]["usd"] is None and p["live"]["rent_status"] == "unavailable"


def test_failed_price_feed_gives_no_usd(tmp_path):
    p = dg(tmp_path).plan(price_down)
    assert p["steps"][1]["network_estimate_without_ghost"]["usd"] is None and p["live"]["sol_usd"] is None
    assert p["fees"]["network_estimate_without_ghost"]["usd"] is None


def test_record_writes_paper_ghostsign_and_ghosttransfer_once(tmp_path):
    d = dg(tmp_path)
    r = d.record(price_ok)
    assert r["already_recorded"] is False and r["deployed"] is False and r["paper_fee_charged_usd"] == "0.00"
    assert len(r["ghostsign_seqs"]) == len(DG._steps()) and len(r["ghosttransfer_seqs"]) == 1
    assert r["chain_ok"] == {"ghostsign": True, "ghosttransfer": True}
    recs = [json.loads(l) for l in (tmp_path / "ops" / "deploy-ghostsign-paper.jsonl").read_text().splitlines()]
    assert all(str(x["signature"]).startswith("ghostsign-paper-v1:") or str(x["signature"]).startswith("mock-wallet-sig-") for x in recs)
    assert all(x["moves_funds"] is False and x["signed"] is False and x["sent"] is False and x["deployed"] is False and x["network_fee_usd"] == "0.00" for x in recs)
    xs = [json.loads(l) for l in (tmp_path / "ops" / "deploy-ghosttransfer-paper.jsonl").read_text().splitlines()]
    assert xs[0]["broadcast"] is False and xs[0]["charged"] is False and xs[0]["units"] == str(1461600 + 10000) and xs[0]["unit"] == "lamports"
    again = d.record(price_ok)
    assert again["already_recorded"] is True
    assert len((tmp_path / "ops" / "deploy-ghostsign-paper.jsonl").read_text().splitlines()) == len(recs)
    s = d.summary()
    assert s["ghostsign"]["records"] == len(recs) and s["ghostsign"]["recorded_fee_usd"] == "0" and s["ghosttransfer"]["batches_settled"] == 0
    assert s["ghosttransfer"]["net_batch_per_chain_lamports"] == {"network:solana": 1471600}


def test_concurrent_records_write_one_set(tmp_path):
    d1, d2 = dg(tmp_path), dg(tmp_path)          # two instances (like the CLI and another process) share the file lock
    ths = [threading.Thread(target=(d1 if i % 2 else d2).record, args=(price_ok,)) for i in range(8)]
    [t.start() for t in ths]
    [t.join() for t in ths]
    assert len((tmp_path / "ops" / "deploy-ghostsign-paper.jsonl").read_text().splitlines()) == len(DG._steps())
    assert len((tmp_path / "ops" / "deploy-ghosttransfer-paper.jsonl").read_text().splitlines()) == 1


def test_records_are_private_files_and_hold_no_key_material(tmp_path):
    dg(tmp_path).record(price_ok)
    for n in ("deploy-ghostsign-paper.jsonl", "deploy-ghosttransfer-paper.jsonl"):
        p = tmp_path / "ops" / n
        assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        body = p.read_text().lower()
        assert "private_key" not in body and "secret" not in body and "seed" not in body
    assert stat.S_IMODE(os.stat(tmp_path / "ops").st_mode) == 0o700


def test_a_changed_manifest_changes_the_plan_and_blocks(tmp_path):
    d = DG.DeployGhost(tmp_path / "ops", rpc=fixture_rpc, manifest_check=lambda: {"ok": False, "manifest_sha256": "e" * 64})
    p = d.plan(price_ok)
    assert p["plan_id"] != dg(tmp_path).plan(price_ok)["plan_id"]
    assert any("manifest" in b for b in p["steps"][0]["blockers"])


def test_no_deploy_function_exists():
    assert not hasattr(DG.DeployGhost, "deploy") and not hasattr(DG, "deploy")


def test_http_readiness_needs_login_is_read_only(tmp_path, mk, fetch, monkeypatch):
    from test_accounts_t205u import Client
    from test_launch_t227u import serve
    monkeypatch.setattr(DG, "_rpc", fixture_rpc)
    monkeypatch.setattr(DG.DeployGhost, "_manifest_now", lambda self: {"ok": True, "manifest_sha256": "a" * 64})
    s, base, pool, auth = serve(tmp_path, mk, fetch)
    try:
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(base + "/api/deploy/readiness", timeout=10)
        assert e.value.code == 401
        c = Client(base).signup_login("deploy-t238u@example.com")
        st, body = c.call("/api/deploy/readiness")
        assert st == 200 and body["deployed"] is False and body["fees"]["paper_fee_charged_usd"] == "0.00" and body["mode"] == "LIVE"
        assert body["recorded"]["ghostsign"] is None                       # the web route never records
        st, _ = c.call("/api/deploy/readiness", {"record": True})
        assert st in (404, 405)
    finally:
        s.shutdown()
        s.server_close()


def test_cli_summary_reads_only(tmp_path, capsys):
    from encreaze_app.cli import main
    assert main(["--ops-dir", str(tmp_path / "ops2"), "deploy-ghost", "--summary"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["deployed"] is False and out["ghostsign"] is None


def test_record_is_refused_while_paused_and_writes_nothing(tmp_path):
    from encreaze_app import launch as LG
    LG.Breaker(tmp_path / "ops").pause("audit test")
    with pytest.raises(DG.DeployRefused):
        dg(tmp_path).record(price_ok)
    assert not (tmp_path / "ops" / "deploy-ghostsign-paper.jsonl").exists()
    LG.Breaker(tmp_path / "ops").resume()
    assert dg(tmp_path).record(price_ok)["already_recorded"] is False


def test_live_costs_are_cached_so_visits_do_not_multiply_rpc_calls(tmp_path):
    n = []
    def counting(method, params):
        n.append(method)
        return FIX_RENT[params[0]]
    d = DG.DeployGhost(tmp_path / "ops", rpc=counting, manifest_check=MAN)
    for _ in range(5):
        d.plan(price_ok)
    assert len(n) == 3


def test_account_id_is_cached_and_stable(tmp_path):
    """t238u audit F3: account_id no longer re-reads the accounts file per request; the id stays the same and unknown emails are still refused."""
    import secrets as _s
    from encreaze_app.auth import Auth, AuthError
    a = Auth(tmp_path / "acct" / "users.json", iterations=1000)
    a.signup("cache-t238u@example.com", _s.token_urlsafe(16))
    first = a.account_id("cache-t238u@example.com")
    calls = []
    orig = a._load
    a._load = lambda: (calls.append(1), orig())[1]
    assert a.account_id("cache-t238u@example.com") == first and calls == []
    with pytest.raises(AuthError):
        a.account_id("nobody-t238u@example.com")
    assert Auth(tmp_path / "acct" / "users.json", iterations=1000).account_id("cache-t238u@example.com") == first
