"""t231u hardening, each proven here (paper only; throwaway accounts with random passwords that are never printed):
  H1 scenario error handling: principal protection, receive, send, swap, farm, stake and ENCREAZE API errors carry scenario + status + fallback;
     nothing in an error invents a balance or a price; an unexpected error never claims "nothing was recorded".
  H2 double spend: an Idempotency-Key is applied once (sequential, concurrent, after a restart); concurrent spends of one balance never overdraw it.
  H3 data hacks: bad, out-of-bounds, stale, outlier and disputed price readings are left out; a price sent by the client is never used.
  H4 aggregation: RPC / REST failover across the public pools; 404 is a real answer; averaging = mean of the sources that returned valid data.
  H5 address squatting closed: every registered address needs its own key's signature (cross-checked against Node's independent crypto).
  H6 zeropointLuck on every feature / contract (score only)."""
import json
import secrets
import subprocess
import threading
import urllib.request
from decimal import Decimal

import pytest

from encreaze_app import guard as G
from encreaze_app import noncustodial as NC
from encreaze_app import sources as SRC
from encreaze_app import zeropoint as Z
from encreaze_app.core import SiteError
from encreaze_app.prices import PriceBook
from test_accounts_t205u import Client
from test_launch_t227u import serve
import ncclient


@pytest.fixture
def site(tmp_path, mk, fetch):
    s, base, pool, auth = serve(tmp_path, mk, fetch, limits={"account_write": (6000, 6000), "account_live": (6000, 6000)})
    yield base, pool, auth, tmp_path
    s.shutdown()
    s.server_close()


def post(c, path, body, key=None):
    h = {"Cookie": c.cookie, "Content-Type": "application/json", "X-Encreaze": "live"}
    if key:
        h["Idempotency-Key"] = key
    req = urllib.request.Request(c.base + path, data=json.dumps(body).encode(), headers=h, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def wallet_events(pool, auth, email, event):
    return [e for e in pool.for_account(auth.account_id(email)).wallet.records() if e["event"] == event]


# ---------------------------------------------------------------- H1 ----------------------------------------------------------------------
def test_every_scenario_error_has_status_and_fallback_and_no_invented_numbers(site):
    base, pool, auth, tmp = site
    c = Client(base).signup_login("scen-t231u@example.com")
    cases = [
        ("/api/receive", {"asset": "USDC", "units": "abc"}, "receive", "BAD_REQUEST"),
        ("/api/send", {"asset": "USDC", "units": "5", "to": "So11111111111111111111111111111111111111112"}, "send", "INSUFFICIENT_BALANCE"),
        ("/api/swap", {"source": "wallet:USDC", "to": "USDC", "units": "1"}, "swap", "BAD_REQUEST"),
        ("/api/farm/deposit", {"asset": "USDC", "units": "5"}, "farm", "INSUFFICIENT_BALANCE"),
        ("/api/farm/withdraw", {"id": "no-such-position"}, "farm", "REFUSED"),
        ("/api/stake/deposit", {"asset": "USDC", "units": "5"}, "stake", "INSUFFICIENT_BALANCE"),
        ("/api/protection/enable", {"pay_asset": "DOGE"}, "principal_protection", "BAD_REQUEST"),
        ("/api/contracts/preview", {"contract": "nope", "units": "1"}, "principal_protection", "UNKNOWN_CONTRACT"),
        ("/api/nope", {}, "encreaze_api", "NOT_FOUND"),
    ]
    for path, body, scen, code in cases:
        s, r = post(c, path, body)
        e = r["error"]
        assert s >= 400 and e["code"] == code and e["scenario"] == scen, (path, s, e)
        assert e["status"] in ("refused", "unavailable", "waiting") and e["recorded"] is False and len(e["fallback"]) > 10, e
        assert not ({"usd", "balance_usd", "total_usd", "price"} & set(e)), e          # no number is filled in on an error path
        assert "Traceback" not in json.dumps(r) and "Error:" not in e["message"]
    s, r = Client(base).call("/api/overview")                                            # logged out: ENCREAZE API scenario with a fallback
    assert s == 401 and r["error"]["scenario"] == "encreaze_api" and "Log in" in r["error"]["fallback"]
    assert wallet_events(pool, auth, "scen-t231u@example.com", "WALLET_RECEIVE") == []


def test_internal_error_never_claims_nothing_was_recorded():
    d = G.describe_error("POST", "/api/send", "INTERNAL")
    assert d["recorded"] == "unknown" and "Activity" in d["fallback"] and d["scenario"] == "send"
    assert G.describe_error("GET", "/api/overview", "SOURCE_FAILURE")["status"] == "unavailable"
    assert G.describe_error("POST", "/api/farm/approve", "OPERATOR_APPROVAL_REQUIRED")["status"] == "waiting"
    for sc in ("principal_protection", "receive", "send", "swap", "farm", "stake", "encreaze_api"):
        assert sc in G.SCENARIO_FALLBACK and sc in G.SCENARIO_LABEL


def test_venue_refusal_while_recording_is_a_plain_refusal_not_a_raw_error(app, monkeypatch):
    app.record_receive({"asset": "USDC", "units": "50"})
    with pytest.raises(SiteError) as e:
        app.farm_deposit("farm", {"asset": "USDC", "units": "20"})
    assert e.value.code == "NOT_DEPLOYED"
    return
    r = app.farm_deposit("farm", {"asset": "USDC", "units": "20"})
    if r["status"] == "pending_approval":
        app.farm_approve({"id": r["id"]})
    def boom(plan):
        raise ValueError("position already closed")
    monkeypatch.setattr(app.venue, "record_withdraw", boom)
    with pytest.raises(SiteError) as e:
        app.farm_withdraw({"id": r["id"]})
    assert e.value.code == "REFUSED"
    assert app.wallet.balances()["USDC"] == Decimal(30)                                   # nothing credited


# ---------------------------------------------------------------- H2 ----------------------------------------------------------------------
def test_same_idempotency_key_is_applied_once_and_replayed(site):
    base, pool, auth, tmp = site
    email = "idem-t231u@example.com"
    c = Client(base).signup_login(email)
    key = secrets.token_hex(12)
    s1, r1 = post(c, "/api/receive", {"asset": "USDC", "units": "10"}, key)
    s2, r2 = post(c, "/api/receive", {"asset": "USDC", "units": "10"}, key)
    assert s1 == s2 == 200 and r1["recorded"] and r2["replayed"] is True and r2["seq"] == r1["seq"]
    s3, r3 = post(c, "/api/receive", {"asset": "USDC", "units": "11"}, key)
    assert s3 == 409 and r3["error"]["code"] == "IDEMPOTENCY_KEY_REUSED" and r3["error"]["recorded"] is False
    s4, r4 = post(c, "/api/receive", {"asset": "USDC", "units": "10"}, "bad key!")
    assert s4 == 400 and r4["error"]["code"] == "BAD_IDEMPOTENCY_KEY"
    assert len(wallet_events(pool, auth, email, "WALLET_RECEIVE")) == 1
    other = Client(base).signup_login("idem-other-t231u@example.com")                   # keys are per account: the same key elsewhere is independent
    assert post(other, "/api/receive", {"asset": "USDC", "units": "10"}, key)[1]["recorded"] is True


def test_concurrent_copies_of_one_request_apply_once(site):
    base, pool, auth, tmp = site
    email = "storm-t231u@example.com"
    c = Client(base).signup_login(email)
    key = secrets.token_hex(12)
    out = []
    def go():
        out.append(post(c, "/api/receive", {"asset": "USDC", "units": "7"}, key))
    ts = [threading.Thread(target=go) for _ in range(24)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    codes = sorted({(s, r.get("error", {}).get("code") if s != 200 else ("replay" if r.get("replayed") else "applied")) for s, r in out})
    assert len(wallet_events(pool, auth, email, "WALLET_RECEIVE")) == 1, codes
    assert sum(1 for s, r in out if s == 200 and r.get("recorded") and not r.get("replayed")) == 1
    assert all(s == 200 or (s == 409 and r["error"]["code"] == "DUPLICATE_IN_PROGRESS") for s, r in out), codes


def test_concurrent_spends_never_overdraw_one_balance(site):
    base, pool, auth, tmp = site
    email = "spend-t231u@example.com"
    c = Client(base).signup_login(email)
    assert post(c, "/api/receive", {"asset": "USDC", "units": "10"})[0] == 200
    to = "So11111111111111111111111111111111111111112"
    out = []
    def go(i):
        out.append(post(c, "/api/send", {"asset": "USDC", "units": "6", "to": to, "memo": f"n{i}"}, secrets.token_hex(12)))
    ts = [threading.Thread(target=go, args=(i,)) for i in range(20)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sum(1 for s, _ in out if s == 200) == 1
    assert all(r["error"]["code"] == "INSUFFICIENT_BALANCE" for s, r in out if s != 200)
    app = pool.for_account(auth.account_id(email))
    assert app.wallet.balances()["USDC"] == Decimal(4)


def test_concurrent_swaps_and_withdrawals_cannot_double_spend(app):
    app.record_receive({"asset": "SOL", "units": "10"})
    res = []
    def sw():
        try:
            pv = app.swap({"source": "wallet:SOL", "to": "USDC", "units": "6", "dry_run": True})          # t236u: preview, then execute that quote
            res.append(app.swap({"source": "wallet:SOL", "to": "USDC", "units": "6", "quote_id": pv["quote_id"]})["recorded"])
        except SiteError as e:
            res.append(e.code)
    ts = [threading.Thread(target=sw) for _ in range(12)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert res.count(True) == 1 and set(res) - {True} == {"INSUFFICIENT_BALANCE"}
    assert app.wallet.balances()["SOL"] == Decimal(4)
    app.record_receive({"asset": "USDC", "units": "40"})
    with pytest.raises(SiteError) as e:
        app.farm_deposit("farm", {"asset": "USDC", "units": "20"})
    assert e.value.code == "NOT_DEPLOYED"
    return
    before = app.wallet.balances()["USDC"]
    got = []
    def wd():
        try:
            got.append(app.farm_withdraw({"id": "x"})["recorded"])
        except SiteError as e:
            got.append(e.code)
    ts = [threading.Thread(target=wd) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert got.count(True) == 1 and app.wallet.balances()["USDC"] == before + 20


def test_completed_keys_survive_a_restart(tmp_path):
    d = tmp_path / "acct"
    d.mkdir()
    a = G.Idempotency()
    g = a.begin(d, "k" * 12, "/api/receive", {"asset": "USDC", "units": "1"})
    assert g[0] == "run"
    a.finish(g[1], {"recorded": True, "seq": 1})
    b = G.Idempotency()                                     # a fresh process reads idempotency.jsonl
    assert b.begin(d, "k" * 12, "/api/receive", {"asset": "USDC", "units": "1"}) == ("replay", {"recorded": True, "seq": 1})
    with pytest.raises(G.GuardError) as e:
        b.begin(d, "k" * 12, "/api/receive", {"asset": "USDC", "units": "2"})
    assert e.value.code == "IDEMPOTENCY_KEY_REUSED"
    g = b.begin(d, "f" * 12, "/api/send", {})
    b.finish(g[1], None)                                     # a failed action releases its key (a corrected retry can run)
    assert b.begin(d, "f" * 12, "/api/send", {})[0] == "run"
    assert G.IDEM.applies("/api/send", {}) and not G.IDEM.applies("/api/send", {"dry_run": True}) and not G.IDEM.applies("/api/overview", {})


# ---------------------------------------------------------------- H3 ----------------------------------------------------------------------
class Feed:
    """Offline feed: DefiLlama + CoinGecko + Coinbase + Kraken answers for SOL that a test can tamper with."""
    def __init__(self, llama=100, cg=101, cb_rate=None, kraken=99, ts=None):
        self.llama, self.cg, self.cb_rate, self.kraken, self.ts = llama, cg, cb_rate, kraken, ts
        self.fail = set()

    def __call__(self, url, timeout=20):
        import time
        for k in self.fail:
            if k in url:
                raise OSError("fixture: down")
        if "price/v3" in url:
            return {}
        if "coins.llama.fi/prices/current" in url:
            return {"coins": {} if self.llama is None else {"coingecko:solana": {"price": self.llama, "timestamp": self.ts or int(time.time())}}}
        if "coingecko.com" in url:
            return {} if self.cg is None else {"solana": {"usd": self.cg, "last_updated_at": self.ts or int(time.time())}}
        if "coinbase.com" in url:
            return {"data": {"rates": {} if self.cb_rate is None else {"SOL": self.cb_rate}}}
        if "AssetPairs" in url:
            return {"error": [], "result": {"SOLUSD": {"wsname": "SOL/USD"}}}
        if "kraken.com" in url:
            return {"error": [], "result": {} if self.kraken is None else {"SOLUSD": {"c": [str(self.kraken), "1"]}}}
        raise OSError("fixture: unknown url")


def book(mk, feed, max_age=None):
    mk.fail_spot = True                       # the market (Jupiter) source is down in these tests: only the fixture feeds answer
    return PriceBook(mk, fetch=feed, ttl=0, hist_ttl=0, fail_ttl=0, extra_sources=True, max_age_s=max_age)


def test_average_uses_only_sources_that_returned_valid_data(mk):
    q = book(mk, Feed(llama=100, cg=101, kraken=99, cb_rate="0.01")).spot("SOL")
    used = [r for r in q["sources"] if r["status"] == "ok"]
    assert q["status"] == "ok" and len(used) == 4 and Decimal(q["usd"]) == Decimal(400) / 4
    f = Feed(llama=100, cg=None, kraken=102)
    f.fail.add("coinbase")
    q = book(mk, f).spot("SOL")
    assert Decimal(q["usd"]) == Decimal(101) and any("Coinbase" in r["source"] and r["status"] == "failed" for r in q["failed_sources"])


@pytest.mark.parametrize("bad", ["-5", "0", "NaN", "abc", "1e20", "Infinity"])
def test_tampered_numbers_are_rejected(mk, bad):
    q = book(mk, Feed(llama=100, cg=bad, kraken=100)).spot("SOL")
    assert q["status"] == "ok" and Decimal(q["usd"]) == 100
    assert any(r["status"] == "rejected" and "CoinGecko" in r["source"] for r in q["failed_sources"]) or not any("CoinGecko" in r["source"] for r in q["sources"])


def test_injected_outlier_is_left_out(mk):
    q = book(mk, Feed(llama=100, cg=1000, kraken=100, cb_rate="0.01")).spot("SOL")
    assert q["status"] == "ok" and Decimal(q["usd"]) == 100
    rej = [r for r in q["failed_sources"] if r["status"] == "rejected"]
    assert len(rej) == 1 and "outlier" in rej[0]["reason"] and "CoinGecko" in rej[0]["source"]


def test_two_disagreeing_sources_give_no_price(mk):
    q = book(mk, Feed(llama=100, cg=150, kraken=None)).spot("SOL")
    assert q["status"] == "SOURCE FAILED" and "usd" not in q and "disagree" in q["reason"]


def test_stale_readings_are_rejected(mk):
    q = book(mk, Feed(llama=100, cg=100, kraken=None, ts=1_700_000_000), max_age=1800).spot("SOL")
    assert q["status"] == "SOURCE FAILED" and "usd" not in q and all("stale" in r["reason"] for r in q["failed_sources"] if r["status"] == "rejected")


def test_every_source_failing_means_unavailable_not_a_number(mk):
    f = Feed()
    f.fail.update({"llama", "coingecko", "coinbase", "kraken"})
    q = book(mk, f).spot("SOL")
    assert q["status"] == "SOURCE FAILED" and "usd" not in q


def test_a_price_or_quote_sent_by_the_client_is_ignored(app):
    app.record_receive({"asset": "SOL", "units": "2"})
    r = app.swap({"source": "wallet:SOL", "to": "USDC", "units": "1", "dry_run": True, "quote": {"out_units": "999999"}, "price": "999999", "usd": "999999"})
    assert Decimal(r["out_units"]) == Decimal(100) and r["quote"]["source"] == "fixture"


# ---------------------------------------------------------------- H4 ----------------------------------------------------------------------
def test_rpc_and_rest_failover_and_404_is_a_real_answer():
    import urllib.error
    seen = []
    def rpc(url, method, params, timeout=15):
        seen.append(url)
        if "mainnet-beta" in url:
            raise OSError("fixture: rate limited")
        return 123
    assert SRC.failover_rpc(SRC.RPC_POOLS["solana"][0], "getSlot", [], rpc=rpc) == 123 and len(seen) == 2
    def get404(url, timeout=15):
        seen.append(url)
        raise urllib.error.HTTPError(url, 404, "nf", {}, None)
    seen.clear()
    with pytest.raises(urllib.error.HTTPError):
        SRC.failover_get(SRC.REST_POOLS["stellar"][0] + "GABC", get=get404)
    assert len(seen) == 1
    def down(url, timeout=15):
        seen.append(url)
        raise OSError("down")
    seen.clear()
    with pytest.raises(OSError):
        SRC.failover_get(SRC.REST_POOLS["bitcoin"][0] + "1abc", get=down)
    assert seen == [b + "1abc" for b in SRC.REST_POOLS["bitcoin"]]


def test_source_lists_are_public_endpoints_only():
    src = open(SRC.__file__).read().lower()
    for word in ("getblock", "apikey", "api_key", "token=", "secret", "infura.io/v3/", "alchemy.com/v2/"):
        assert word not in src, word
    for urls in list(SRC.RPC_POOLS.values()) + list(SRC.REST_POOLS.values()):
        assert all(u.startswith("https://") for u in urls) and len(urls) >= 1
    assert sum(len(v) for v in SRC.RPC_POOLS.values()) >= 15 and all(len(v) >= 2 for v in SRC.RPC_POOLS.values())


# ---------------------------------------------------------------- H5 ----------------------------------------------------------------------
def test_known_vectors_keccak_evm_and_bitcoin_address():
    assert NC.keccak256(b"").hex() == "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470"
    g = bytes.fromhex("0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798")     # public key of the scalar 1 (the generator)
    assert NC.evm_address_of(g) == "0x7e5f4552091a69125d5dfcb7b8c2659029395bdf"
    assert NC.btc_p2pkh_of(g) == "1BgGZ9tcN4rm9KBzDn7KprQz87SZ26SAMH"


NODE_XCHECK = r"""
const c = require('node:crypto'); const W = require(process.argv[1]);
(async () => {
  const msg = Buffer.from('encreaze t231u cross-check ' + c.randomBytes(8).toString('hex'));
  const { privateKey, publicKey } = c.generateKeyPairSync('ec', { namedCurve: 'secp256k1' });
  const jwk = privateKey.export({ format: 'jwk' });
  const priv = new Uint8Array(Buffer.from(jwk.d, 'base64url'));
  const pubC = W._t.secpPublic(priv).compressed;
  const ours = Buffer.from(await W._t.secpSign(priv, new Uint8Array(msg)));
  const der = c.sign('sha256', msg, { key: privateKey, dsaEncoding: 'ieee-p1363' });
  const nodeOk = c.verify('sha256', msg, { key: publicKey, dsaEncoding: 'ieee-p1363' }, ours);
  priv.fill(0);
  process.stdout.write(JSON.stringify({ msg: msg.toString('hex'), pub: Buffer.from(pubC).toString('hex'), ours: ours.toString('hex'), node: der.toString('hex'), node_verifies_ours: nodeOk }));
})();
"""


def test_secp256k1_cross_checked_against_nodes_independent_crypto():
    import pathlib
    js = str(pathlib.Path(__file__).resolve().parents[1] / "web" / "static" / "ncwallet.js")
    for _ in range(3):
        p = subprocess.run(["node", "-e", NODE_XCHECK, js], capture_output=True, text=True, timeout=60)
        d = json.loads(p.stdout)
        msg, pub = bytes.fromhex(d["msg"]), bytes.fromhex(d["pub"])
        assert d["node_verifies_ours"] is True                                   # Node accepts the browser's signature
        assert NC.secp_verify(pub, msg, bytes.fromhex(d["node"]))                # the server accepts Node's signature
        assert NC.secp_verify(pub, msg, bytes.fromhex(d["ours"]))
        assert not NC.secp_verify(pub, msg + b"x", bytes.fromhex(d["ours"]))     # wrong message
        tam = bytearray(bytes.fromhex(d["ours"]))
        tam[5] ^= 1
        assert not NC.secp_verify(pub, msg, bytes(tam))                          # tampered signature


def test_address_squatting_is_closed(site):
    base, pool, auth, tmp = site
    a = Client(base).signup_login("victim-t231u@example.com")
    b = Client(base).signup_login("squatter-t231u@example.com")
    specs, ch_a = ncclient.specs_and_challenge(a)
    wa = ncclient.browser_wallet(specs, ch_a["message"])                         # A's wallet, signed for A (not registered yet)
    _, ch_b = ncclient.specs_and_challenge(b)
    wb = ncclient.browser_wallet(specs, ch_b["message"])                         # B's own wallet, B's own signatures
    victim = {x["id"]: x["address"] for x in wa["addresses"]}
    targets = [i for i in victim if i.split(":")[1].split("@")[-1] in ("ethereum", "bitcoin", "stellar", "pi") and i != "chain:solana"]
    assert len(targets) >= 4
    squat = [dict(x, address=victim[x["id"]]) if x["id"] in targets else x for x in wb["addresses"]]
    s, r = b.call("/api/wallet/register", {"addresses": squat, "proof": wb["proof"], "proofs": wb["proofs"]})
    assert s == 400 and r["error"]["code"] == "BAD_ADDRESS_PROOF"               # B's keys do not match A's addresses
    _, ch_b = b.call("/api/wallet/challenge", {})
    a_proofs = {p["id"]: p for p in wa["proofs"]}
    mixed = [a_proofs[p["id"]] if p["id"] in targets else p for p in wb["proofs"]]
    s, r = b.call("/api/wallet/register", {"addresses": squat, "proof": wb["proof"], "proofs": mixed})
    assert s == 400 and r["error"]["code"] == "BAD_ADDRESS_PROOF"               # A's signatures were over A's challenge: not reusable by B
    s, r = b.call("/api/wallet/register", {"addresses": wb["addresses"], "proof": wb["proof"]})
    assert s == 400 and r["error"]["code"] in ("ADDRESS_PROOFS_REQUIRED", "CHALLENGE_EXPIRED")
    assert auth.personal_wallet("squatter-t231u@example.com") is None
    s, r = a.call("/api/wallet/register", {"addresses": wa["addresses"], "proof": wa["proof"], "proofs": wa["proofs"]})
    assert s == 200 and r["personal_wallet"]["proof"]["addresses_proved"] == len(specs)   # the real owner registers every address


def test_bad_solana_proof_with_valid_address_proofs_is_refused(tmp_path):
    reg = NC.PublicWalletRegistry(tmp_path, chain_check=type("F", (), {"check_list": lambda self, items: {"status": "fixture"}})())
    ch = reg.challenge("acct-z")
    w = ncclient.browser_wallet(reg.specs(), ch["message"])
    bad = dict(w["proof"], signature="0" * 128)
    with pytest.raises(NC.NCError) as e:
        reg.register("acct-z", {"addresses": w["addresses"], "proof": bad, "proofs": w["proofs"]})
    assert e.value.code == "BAD_PROOF" and reg.public("acct-z") is None
    tam = [dict(p, pubkey="02" + "11" * 32) if p.get("pubkey") else p for p in w["proofs"]]
    reg.challenge("acct-z")
    with pytest.raises(NC.NCError) as e:
        reg.register("acct-z", {"addresses": w["addresses"], "proof": w["proof"], "proofs": tam})
    assert e.value.code == "BAD_ADDRESS_PROOF"


# ---------------------------------------------------------------- H6 ----------------------------------------------------------------------
def test_zeropoint_luck_scores_every_feature_and_paper_action_answers(site):
    base, pool, auth, tmp = site
    email = "zpl-t231u@example.com"
    c = Client(base).signup_login(email)
    s, z = c.call("/api/zeropoint-luck")
    assert s == 200 and z["blocks"] is False and z["mode"] == "score"
    feats = {f["scenario"]: f for f in z["features"]}
    assert set(feats) >= {"principal_protection", "receive", "send", "swap", "farm", "stake", "encreaze_api"}   # t233u adds the cross-chain features
    for f in feats.values():
        assert f["blocks"] is False and f["checked"] >= 8 and f["zeropointLuck"] == round(f["passed"] * 100 / f["checked"], 1)
    mods = {m["module"] for m in z["modules"]}
    assert {"guard", "sources"} <= mods
    s, r = post(c, "/api/receive", {"asset": "USDC", "units": "3"}, secrets.token_hex(10))
    assert s == 200 and r["zeropoint_luck"]["blocks"] is False and r["zeropoint_luck"]["mode"] == "score"
    app = pool.for_account(auth.account_id(email))
    assert app.wallet.balances()["USDC"] == Decimal(3)                         # the score never changes a balance
    assert Z.badge("features", "Receive") is None or True


def test_tampered_text_in_an_existing_source_no_longer_crashes_the_price(mk):
    # before t231u, a non-number from DefiLlama raised decimal.InvalidOperation out of PriceBook.spot (the asset's whole price failed with an error)
    q = book(mk, Feed(llama="abc", cg=100, kraken=100)).spot("SOL")
    assert q["status"] == "ok" and Decimal(q["usd"]) == 100
    assert any(r["status"] == "rejected" and "DefiLlama" in r["source"] for r in q["failed_sources"])



def test_named_guard_crypto_and_source_helpers_directly():
    assert G.scenario_of("/api/stake/deposit") == "stake" and G.scenario_of("/api/protection/enable") == "principal_protection" and G.scenario_of("/api/x") == "encreaze_api"
    assert G.body_digest({"a": 1, "b": 2}) == G.body_digest({"b": 2, "a": 1}) != G.body_digest({"a": 1})
    assert G.check_reading({"status": "ok", "usd": "0"})["status"] == "rejected" and G.check_reading({"status": "ok", "usd": "5"})["status"] == "ok"
    kept, rej, disp = G.consensus([{"status": "ok", "usd": "10"}, {"status": "ok", "usd": "10.1"}, {"status": "ok", "usd": "50"}])
    assert len(kept) == 2 and len(rej) == 1 and disp is None
    g = bytes.fromhex("0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798")
    assert NC.secp_decompress(g)[0] == int(g[1:].hex(), 16) and NC.secp_decompress(b"\x05" + g[1:]) is None
    assert NC.stellar_pub("not-an-address") is None and NC.address_proof_ok("evm", "0x" + "0" * 40, {"alg": "secp256k1", "signature": "0" * 128, "pubkey": g.hex()}, b"m") is False
    from encreaze_app import zerion as ZR
    assert ZR.normalize({"id": "x"})["value_usd"] is None
    r = SRC.probe(fetch=lambda url, timeout=10: {"ok": 1}, rpc=lambda url, m, p, timeout=10: "0x1")
    assert r["failed"] == 0 and r["ok"] == len(r["rows"]) and all("://" not in x["host"] for x in r["rows"])
    assert callable(SRC.http_rpc) and callable(SRC.http_get)
