"""t230u security audit fixes, each proven here (paper only; random test passwords and throwaway key-like strings are never printed):
  F1 login / password-change attempts are rate limited per visitor across ANY email (the per-email lockout alone let one client try unlimited emails);
  F2 non-live paper POSTs are rate limited per account, so one account can no longer trip the site-wide pause for every account in about a second;
  F3 key material inside longer text (a sentence, after a label, in quotes, a comma-separated phrase) is refused, never stored;
  F4 the public-wallet registry no longer holds its lock during the on-chain lookup, and re-checks uniqueness before it writes."""
import json
import secrets
import threading
import time

import pytest

from encreaze_app import interop as I
from encreaze_app import launch as LG
from encreaze_app import noncustodial as NC
from test_accounts_t205u import Client
from test_launch_t227u import serve
import ncclient


@pytest.fixture
def mkserve(tmp_path, mk, fetch):
    made = []
    def go(**kw):
        s, base, pool, auth = serve(tmp_path, mk, fetch, **kw)
        made.append(s)
        return base, pool, auth
    yield go
    for s in made:
        s.shutdown()
        s.server_close()


# ---------------------------------------------------------------- F1 ----------------------------------------------------------------------
def test_login_attempts_across_many_emails_are_rate_limited_per_visitor(mkserve):
    base, pool, auth = mkserve(limits={"auth": (60, 5)})
    codes = [Client(base).call("/api/auth/login", {"email": f"nobody{i}@example.com", "password": secrets.token_urlsafe(12)})[0] for i in range(8)]
    assert codes[:5] == [401] * 5 and codes[5:] == [429] * 3
    s, b = Client(base).call("/api/auth/login", {"email": "x@example.com", "password": "y" * 12})
    assert s == 429 and b["error"]["code"] == "RATE_LIMITED" and "x@example.com" not in json.dumps(b)


def test_password_change_attempts_share_the_visitor_limit(mkserve):
    base, pool, auth = mkserve(limits={"auth": (60, 3)})
    c = Client(base).signup_login("pwchange-t230u@example.com")          # one login = one attempt
    codes = [c.call("/api/auth/change-password", {"current_password": "wrong-" + secrets.token_urlsafe(8), "new_password": secrets.token_urlsafe(16)})[0] for _ in range(4)]
    assert codes[:2] == [401, 401] and codes[2:] == [429, 429]


def test_default_auth_limit_still_allows_normal_use(mkserve):
    base, pool, auth = mkserve()
    assert LG.AUTH_LIMIT[1] >= 5
    c = Client(base).signup_login("normal-t230u@example.com")
    assert c.call("/api/auth/me")[1]["logged_in"] is True


# ---------------------------------------------------------------- F2 ----------------------------------------------------------------------
def test_one_account_cannot_trip_the_site_wide_pause(mkserve, monkeypatch):
    monkeypatch.setattr(LG, "BREAKER_ACTIONS_PER_MIN", 8)
    base, pool, auth = mkserve(limits={"account_write": (60, 5)})
    a = Client(base).signup_login("flood-a-t230u@example.com")
    b = Client(base).signup_login("flood-b-t230u@example.com")
    codes = [a.call("/api/receive", {"asset": "USDC", "units": "1"})[0] for _ in range(12)]
    assert codes[:5] == [200] * 5 and set(codes[5:]) == {429}
    assert a.call("/api/health")[1]["paper_actions_paused"] is False
    assert b.call("/api/receive", {"asset": "USDC", "units": "1"})[0] == 200        # another account is not affected


def test_per_account_write_limit_is_per_account_and_reads_are_not_counted(mkserve):
    base, pool, auth = mkserve(limits={"account_write": (60, 3)})
    a = Client(base).signup_login("lim-a-t230u@example.com")
    for _ in range(5):
        assert a.call("/api/activity")[0] == 200                                   # GETs do not use the write bucket
    assert [a.call("/api/wallet/challenge", {})[0] for _ in range(4)] == [200, 200, 200, 429]


# ---------------------------------------------------------------- F3 ----------------------------------------------------------------------
def _gap_values():
    hx, words = secrets.token_hex(32), ["abandon"] * 11 + ["about"]
    sol64 = NC.b58encode(secrets.token_bytes(64))
    return {"sentence": "my key is " + hx, "label": "key:" + hx, "commas": ",".join(words),
            "quoted": '"' + sol64 + '"', "json-ish": '{"k": "' + hx + '"}', "semicolons": ";".join(words)}


def test_signature_hex_is_not_mistaken_for_a_key():
    # the wallet ownership proof sends a 64-byte ed25519 signature as 128 hex characters: it must pass the key-material guard
    assert not I.looks_secret(secrets.token_hex(64)) and not NC.find_secret({"proof": {"signature": secrets.token_hex(64), "alg": "ed25519"}})


def test_looks_secret_finds_key_material_inside_longer_text():
    for name, v in _gap_values().items():
        assert I.looks_secret(v), name
    for ok in ("paid rent", "lunch with Sam, 12 USDC", "0x52908400098527886E0F7030069857D2E4169EE7", "AyeRctPU7GBSgLbVtpUormHBoUGvSbpMtNMR6h8V8Cs1",
               "tx for order 1234", ""):
        assert not I.looks_secret(ok), ok


def test_receive_note_with_embedded_key_is_refused_and_not_stored(mkserve, tmp_path):
    base, pool, auth = mkserve()
    c = Client(base).signup_login("note-t230u@example.com")
    vals = _gap_values()
    for name, v in vals.items():
        s, b = c.call("/api/receive", {"asset": "USDC", "units": "1", "note": v})
        assert s == 400 and b["error"]["code"] == "SECRET_REFUSED", (name, s, b)
        assert v not in json.dumps(b)
    s, b = c.call("/api/receive", {"asset": "USDC", "units": "1", "note": "salary"})
    assert s == 200 and b["recorded"] is True
    blob = b"".join(p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())
    assert not any(v.encode() in blob for v in vals.values())


# ---------------------------------------------------------------- F4 ----------------------------------------------------------------------
class SlowChecker:
    def __init__(self, delay):
        self.delay = delay
    def check_list(self, items):
        time.sleep(self.delay)
        return {"status": "fixture", "scope": "slow offline fixture"}


def _wallet(reg, aid):
    ch = reg.challenge(aid)
    w = ncclient.browser_wallet(NC.PublicWalletRegistry.specs(), ch["message"])
    return {"addresses": w["addresses"], "proof": w["proof"], "proofs": w["proofs"]}


def test_registry_lock_is_not_held_during_the_onchain_lookup(tmp_path):
    reg = NC.PublicWalletRegistry(tmp_path, chain_check=SlowChecker(2.0))
    body = _wallet(reg, "acct-a")
    th = threading.Thread(target=reg.register, args=("acct-a", body))
    th.start()
    time.sleep(0.4)
    t0 = time.monotonic()
    reg.challenge("acct-b")                         # another account's request
    waited = time.monotonic() - t0
    th.join()
    assert waited < 0.5 and reg.public("acct-a") is not None


def test_concurrent_registrations_cannot_both_take_the_same_address(tmp_path):
    # t231u: every address now needs its own key's signature, so the only way two accounts can race for the same addresses is to hold the same
    # keys: account B signs ITS challenge with A's wallet (the owner's backup file), then both register at once. Exactly one wins.
    reg = NC.PublicWalletRegistry(tmp_path, chain_check=SlowChecker(1.0))
    specs = NC.PublicWalletRegistry.specs()
    pw = secrets.token_urlsafe(16)
    ch_a = reg.challenge("acct-a")
    wa = ncclient.browser_wallet(specs, ch_a["message"], passphrase=pw)
    a = {"addresses": wa["addresses"], "proof": wa["proof"], "proofs": wa["proofs"]}
    ch_b = reg.challenge("acct-b")
    pb = ncclient.node({"op": "prove", "backup": wa["backup"], "passphrase": pw, "specs": specs, "message": ch_b["message"], "with_proofs": True})
    b = {"addresses": [dict(x) for x in wa["addresses"]], "proof": pb["proof"], "proofs": pb["proofs"]}
    res = {}
    def go(aid, body):
        try:
            reg.register(aid, body)
            res[aid] = "ok"
        except NC.NCError as e:
            res[aid] = e.code
    ts = [threading.Thread(target=go, args=x) for x in (("acct-a", a), ("acct-b", b))]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(res.values()) == ["ADDRESS_TAKEN", "ok"], res
    owners = [aid for aid in ("acct-a", "acct-b") if reg.public(aid)]
    assert len(owners) == 1


class SignalChecker(SlowChecker):
    def __init__(self, delay):
        super().__init__(delay)
        self.started = threading.Event()
    def check_list(self, items):
        self.started.set()
        return super().check_list(items)


def test_a_wallet_registration_does_not_stall_other_accounts_over_http(mkserve):
    base, pool, auth = mkserve()
    auth.registry.checker = chk = SignalChecker(3.0)   # stands in for the real on-chain lookup (it took about 28 s live in t218u)
    a = Client(base).signup_login("slow-a-t230u@example.com")
    b = Client(base).signup_login("slow-b-t230u@example.com")
    th = threading.Thread(target=ncclient.create_wallet, args=(a,))
    th.start()
    assert chk.started.wait(120)                       # A's register call is now inside the 3 s lookup
    t0 = time.monotonic()
    s1 = b.call("/api/auth/me")[0]
    s2 = b.call("/api/wallet/challenge", {})[0]
    waited = time.monotonic() - t0
    th.join()
    assert s1 == 200 and s2 == 200 and waited < 1.0, waited
    assert a.call("/api/account-wallet")[1]["status"] == "registered"
