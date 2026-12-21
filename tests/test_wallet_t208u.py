"""t228u NONCUSTODIAL wallet tests (this file kept its t208u name because other test files import its Client / site fixture).
Wallets are created by the owner's browser module (web/static/ncwallet.js, run in Node here as the browser). The server stores PUBLIC addresses only,
refuses key material anywhere, and verifies an ed25519 ownership proof. No private key, seed or password is printed by these tests: key checks run inside
Node from the owner's encrypted backup file and return true/false only."""
import json
import os
import re
import secrets
import stat
import threading
import urllib.error
import urllib.request

import pytest

from encreaze_app import config as C
from encreaze_app import hdwallet as H
from encreaze_app import interop as I
from encreaze_app import noncustodial as NC
from encreaze_app.accounts import AccountApps
from encreaze_app.auth import Auth, AuthError
from encreaze_app.onchain import ChainReader
from encreaze_app.prices import PriceBook
from encreaze_app.server import make_server

OWNER = C.RECEIVE_ADDRESS
DESK = C.DESK_USDC_ADDRESS


class NoChain:
    def rpc(self, url, method, params, timeout=15):
        if method == "getBalance":
            return {"value": 0}
        return {"value": []}

    def get(self, url, timeout=15):
        raise AssertionError(url)


class Client:
    def __init__(self, base):
        self.base, self.cookie, self.seen = base, None, []

    def call(self, path, body=None):
        h = {"Cookie": self.cookie} if self.cookie else {}
        data = None
        if body is not None:
            h.update({"Content-Type": "application/json", "X-Encreaze": "paper"})
            data = json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=data, headers=h, method="POST" if body is not None else "GET")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                if r.headers.get("Set-Cookie", "").startswith("enc_session="):
                    self.cookie = r.headers["Set-Cookie"].split(";")[0]
                raw = r.read() or b"{}"
                self.seen.append(raw.decode())
                return r.status, json.loads(raw)
        except urllib.error.HTTPError as e:
            raw = e.read() or b"{}"
            self.seen.append(raw.decode())
            return e.code, json.loads(raw)

    def signup_login(self, email):
        pw = secrets.token_urlsafe(16)                    # random, never printed
        assert self.call("/api/auth/signup", {"email": email, "password": pw})[0] == 200
        assert self.call("/api/auth/login", {"email": email, "password": pw})[0] == 200
        return self


@pytest.fixture
def site(tmp_path, mk, fetch):
    nc = NoChain()
    pool = AccountApps(tmp_path / "led", market=mk, prices=PriceBook(mk, fetch=fetch, ttl=0, hist_ttl=0, fail_ttl=0), net=__import__("conftest").FakeNet(),
                       venue_prices=mk.prices, chain_reader=ChainReader(get=nc.get, rpc=nc.rpc, ttl=0))
    auth = Auth(tmp_path / "acct" / "users.json", iterations=1000)
    s = make_server(pool, 0, auth=auth)
    port = s.server_address[1]
    s.server_close()
    s = make_server(pool, port, auth=auth)
    th = threading.Thread(target=s.serve_forever, daemon=True)
    th.start()
    yield f"http://127.0.0.1:{port}", auth, tmp_path
    s.shutdown()
    s.server_close()


def asset_addr(p, sym, chain):
    return [x["address"] for x in p["asset_addresses"] if x["symbol"] == sym and x["chain"] == chain][0]


import ncclient as NCC  # noqa: E402
from ncclient import browser_wallet, create_wallet, leakcheck, specs_and_challenge  # noqa: E402


def _create(self, keep_backup=False):
    return create_wallet(self, keep_backup=keep_backup)


Client.create_wallet = _create          # t228u: the test plays the owner's browser (ncwallet.js in Node) and registers PUBLIC addresses only


def public_only_keys(x, out=None):
    out = set() if out is None else out
    if isinstance(x, dict):
        for k, v in x.items():
            out.add(k)
            public_only_keys(v, out)
    elif isinstance(x, list):
        for v in x:
            public_only_keys(v, out)
    return out


# ---- t228u: the browser module (ncwallet.js) -------------------------------------------------------------------------------------------------
VEC_JS = r"""
const W = require(process.argv[1]); const nc = require("node:crypto"); const T = W._t, h = T.hex, fh = T.fromHex;
(async () => {
  const o = {}; const bip39 = (m) => new Uint8Array(nc.pbkdf2Sync(Buffer.from(m), Buffer.from("mnemonic"), 2048, 64, "sha512"));
  o.keccak_empty = h(T.keccak256(new Uint8Array(0))); o.ripemd_empty = h(T.ripemd160(new Uint8Array(0)));
  let k = true, r = true; for (const n of [0, 1, 55, 56, 63, 64, 135, 136, 137, 300]) { const b = nc.randomBytes(n);
    if (h(T.keccak256(b)) !== nc.createHash("keccak-256").update(b).digest("hex")) k = false; if (h(T.ripemd160(b)) !== nc.createHash("ripemd160").update(b).digest("hex")) r = false; }
  o.keccak_matches_openssl = k; o.ripemd_matches_openssl = r;
  const s1 = fh("000102030405060708090a0b0c0d0e0f");
  o.bip32_m0h = h(T.secpPublic(await T.bip32Priv(s1, "m/0'")).compressed); o.bip32_m0h1 = h(T.secpPublic(await T.bip32Priv(s1, "m/0'/1")).compressed);
  o.slip10_m0h = "00" + h(await T.edPublic(await T.slip10Ed(s1, "m/0'")));
  const ab = bip39("abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon about");
  o.eth = await W.addressFor(ab, "evm", "m/44'/60'/0'/0/0"); o.btc = await W.addressFor(ab, "bitcoin", "m/44'/0'/0'/0/0"); o.sol = await W.addressFor(ab, "solana", "m/44'/501'/0'/0'");
  o.xlm = await W.addressFor(bip39("illness spike retreat truth genius clock brain pass fit cave bargain toe"), "stellar", "m/44'/148'/0'");
  const sk = fh("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60");
  o.rfc8032_pub = h(await T.edPublic(sk)); o.rfc8032_sig = h(await T.edSign(sk, new Uint8Array(0)));
  const msg = nc.randomBytes(40), seed = nc.randomBytes(32), pub = await T.edPublic(seed), sig = await T.edSign(seed, msg);
  const der = Buffer.concat([Buffer.from("302a300506032b6570032100", "hex"), Buffer.from(pub)]);
  o.sig_verifies_in_openssl = nc.verify(null, msg, nc.createPublicKey({ key: der, format: "der", type: "spki" }), Buffer.from(sig));
  process.stdout.write(JSON.stringify(o));
})();
"""


def test_browser_wallet_matches_published_vectors():
    import subprocess
    v = json.loads(subprocess.run(["node", "-e", VEC_JS, str(C.WEB / "static" / "ncwallet.js")], capture_output=True, text=True, timeout=120).stdout)
    assert v["keccak_empty"] == "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470" and v["keccak_matches_openssl"] is True
    assert v["ripemd_empty"] == "9c1185a5c5e9fc54612808977ee8f548b2258d31" and v["ripemd_matches_openssl"] is True
    assert v["bip32_m0h"] == "035a784662a4a20a65bf6aab9ae98a6c068a81c52e4b032c0fb5400c706cfccc56"          # BIP32 test vector 1
    assert v["bip32_m0h1"] == "03501e454bf00751f24b1b489aa925215d66af2234e3891c3b21a52bedb3cd711c"
    assert v["slip10_m0h"] == "008c8a13df77a28f3445213a0f432fde644acaa215fc72dcdf300d5efaa85d350c"         # SLIP-0010 ed25519 vector 1
    assert v["eth"] == "0x9858EfFD232B4033E47d90003D41EC34EcaEda94" and v["btc"] == "1LqBGSKuX5yYUonjxT5qGfpUsXKYYWeabA"   # public BIP39 test mnemonic
    assert v["sol"] == "HAgk14JpMQLgt6rVgv7cBQFJWFto5Dqxi472uT3DKpqk"
    assert v["xlm"] == "GDRXE2BQUC3AZNPVFSCEZ76NJ3WWL25FYFK6RGZGIEKWE4SOOHSUJUJ6"                              # Stellar SEP-0005
    assert v["rfc8032_pub"] == "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"             # RFC 8032 test 1
    assert v["rfc8032_sig"].startswith("e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155")
    assert v["sig_verifies_in_openssl"] is True


def test_browser_wallet_uses_csprng_no_storage_no_network():
    src = (C.WEB / "static" / "ncwallet.js").read_text()
    code = "\n".join(l for l in src.splitlines() if not l.strip().startswith("//"))
    assert "getRandomValues" in code and "Math.random" not in code
    for banned in ("localStorage", "sessionStorage", "indexedDB", "document.cookie", "fetch(", "XMLHttpRequest", "sendBeacon", "WebSocket", "console.log"):
        assert banned not in code, banned                     # the key module never stores, never talks to the network, never logs
    ui = (C.WEB / "static" / "ncwallet-ui.js").read_text()
    assert "NCWallet.newWallet" in ui and "encryptBackup" in ui and "download(" in ui
    posted = re.findall(r'api\("(/api/[^"]+)",\s*(\{[^)]*\})', ui)
    assert {p for p, _ in posted} == {"/api/wallet/challenge", "/api/wallet/verify", "/api/wallet/register"}
    for _, body in posted:
        assert "seed" not in body and "backup" not in body and "pass" not in body       # only addresses + proof are sent
    for page in ("localStorage", "sessionStorage", "indexedDB"):
        assert page not in ui


def test_new_wallets_are_generated_client_side_not_on_the_server():
    """The server package has no key generator: no keygen.js, no vault.py, no node subprocess, no wallet master key, no AES of key material."""
    app = C.ROOT / "encreaze_app"
    assert not (app / "keygen.js").exists() and not (app / "vault.py").exists()
    for f in app.glob("*.py"):
        src = f.read_text()
        assert "run_keygen" not in src and "randomBytes" not in src and "AESGCM" not in src, f.name
        if f.name not in ("cli.py",):
            assert "subprocess" not in src, f.name
    html = (C.WEB / "dashboard.html").read_text()
    assert '<script src="/static/ncwallet.js"></script><script src="/static/ncwallet-ui.js"></script>' in html


def test_server_ed25519_verify_matches_rfc8032():
    pub = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
    sig = bytes.fromhex("e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b")
    assert NC.ed25519_verify(pub, b"", sig) is True
    assert NC.ed25519_verify(pub, b"x", sig) is False and NC.ed25519_verify(pub, b"", sig[:63] + bytes([sig[63] ^ 1])) is False


# ---- t228u: signup + registration ------------------------------------------------------------------------------------------------------------
def test_signup_creates_no_wallet_and_no_key_files(site):
    base, auth, tmp = site
    a = Client(base).signup_login("fresh-t228u@example.com")
    s, w = a.call("/api/account-wallet")
    assert s == 200 and w["personal_wallet"] is None and w["status"] == "not_created" and w["custody"] == "noncustodial"
    assert auth.personal_wallet("fresh-t228u@example.com") is None
    assert not list(tmp.rglob("wallet-master.key")) and not list(tmp.rglob("secrets"))
    assert not (tmp / "acct" / "public-wallets.json").exists()
    r = a.call("/api/receive/SOL")[1]
    assert r["address"] is None and r["wallet_status"] == "not_created" and OWNER not in json.dumps(r)   # never the owner's address in its place
    ov = a.call("/api/overview")[1]
    assert ov["receive_address"] is None


def test_two_accounts_create_their_own_wallets_in_the_browser(site):
    base, auth, tmp = site
    a = Client(base).signup_login("alice-t208u@example.com")
    b = Client(base).signup_login("bob-t208u@example.com")
    pa, owner_a = a.create_wallet(keep_backup=True)
    pb, owner_b = b.create_wallet(keep_backup=True)
    for p in (pa, a.call("/api/account-wallet")[1]["personal_wallet"]):
        assert p["solana"] == pa["solana"]
    for p in (pa, pb):
        assert I.check_address("solana", p["solana"])[0] and I.check_address("ethereum", p["evm"])[0] and I.check_address("bitcoin", p["bitcoin"])[0]
        assert {p["solana"], p["evm"].lower(), p["bitcoin"]}.isdisjoint({OWNER, DESK, C.RECEIVE_ADDRESS, C.DESK_USDC_ADDRESS})
        assert set(p) == {"account", "solana", "evm", "bitcoin", "created", "custody", "noncustodial", "source", "proof", "chain_addresses", "asset_addresses", "hd"}
        assert p["noncustodial"] is True and p["source"] == "browser" and "you hold the keys" in p["custody"]
        assert not {"enc", "ct", "iv", "salt", "seed_hex", "private_key", "ciphertext"} & public_only_keys(p)
    assert pa["solana"] != pb["solana"] and pa["evm"].lower() != pb["evm"].lower() and pa["bitcoin"] != pb["bitcoin"]
    _, r = a.call("/api/receive/SOL")
    assert r["address"] == asset_addr(pa, "SOL", "solana") and r["main_wallet_address"] == pa["solana"] and r["personal"] is True
    _, r = a.call("/api/receive/ETH")
    assert r["address"] == asset_addr(pa, "ETH", "ethereum") and r["network"] == "Ethereum" and r["main_wallet_address"] == pa["evm"]
    _, r = b.call("/api/receive/BTC")
    assert r["address"] == asset_addr(pb, "BTC", "bitcoin")
    _, r = a.call("/api/receive/XLM")
    assert r["address"] == asset_addr(pa, "XLM", "stellar") and r["address"].startswith("G")
    _, ov = a.call("/api/overview")
    assert ov["receive_address"] == pa["solana"] and ov["personal_wallet"]["solana"] == pa["solana"]
    _, rec = a.call("/api/receive", {"asset": "SOL", "units": "1"})
    assert rec["to_address"] == asset_addr(pa, "SOL", "solana") and rec["onchain"] is False
    # every API response and every server file: no seed and no derived private key in any encoding (checked from the OWNER's backup, inside Node)
    reg = auth.registry
    server_files = [reg.path.read_text(), reg.issued_path.read_text(), auth.path.read_text()]
    for cl, owner in ((a, owner_a), (b, owner_b)):
        res = leakcheck(owner, cl.seen + server_files)
        assert res["leaked"] is False and res["forms_checked"] >= 6 * 99 and res["texts_checked"] == len(cl.seen) + 3
    stored = json.loads(reg.path.read_text())["wallets"]
    for w in stored.values():
        assert set(w) <= {"account", "created", "registered", "source", "custody", "proof", "addresses", "onchain", "replaced"}
        assert all(set(x) <= NC.PublicWalletRegistry.STORED_FIELDS for x in w["addresses"]) and len(w["addresses"]) == 98
        assert set(w["proof"]) == {"alg", "address", "verified_at", "statement", "addresses_proved"}   # t231u: + count of addresses proved


def test_leakcheck_detects_a_planted_seed():
    """sanity check of the leak audit itself, on a THROWAWAY test wallet: a text that embeds its seed is flagged (never printed)."""
    sp = H.specs()
    w = browser_wallet(sp, passphrase="throwaway-test-passphrase")
    owner = {"backup": w["backup"], "passphrase": "throwaway-test-passphrase", "specs": sp}
    planted = NCC.node({"op": "plant", "backup": w["backup"], "passphrase": "throwaway-test-passphrase"})["text"]
    assert leakcheck(owner, [planted])["leaked"] is True
    assert leakcheck(owner, [json.dumps(w["addresses"]), json.dumps(w["backup"])])["leaked"] is False     # public addresses + ciphertext only
    del planted


def test_backup_is_encrypted_in_the_browser_and_restores():
    sp = H.specs()
    w = browser_wallet(sp, backup_check="correct horse battery staple")
    b = w["backup_check"]
    assert b["roundtrip"] is True and b["wrong_passphrase_refused"] is True and b["rederive_matches"] is True
    assert b["kdf"] == "PBKDF2-SHA256" and b["iterations"] == 600000 and b["cipher"] == "AES-256-GCM"
    assert b["fields"] == ["cipher", "ciphertext", "created", "format", "iv", "kdf", "note", "public"]


SEED12 = "abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon about"     # public BIP39 TEST mnemonic


def _secret_samples():
    """Random / public-test key-shaped inputs, generated here and never printed."""
    import base64
    raw = secrets.token_bytes(64)
    sol_secret = NC.b58encode(raw)
    wif_payload = b"\x80" + secrets.token_bytes(32) + b"\x01"
    import hashlib
    wif = NC.b58encode(wif_payload + hashlib.sha256(hashlib.sha256(wif_payload).digest()).digest()[:4])
    stellar_s = "S" + base64.b32encode(secrets.token_bytes(35)).decode()[:55]
    return {"hex32": secrets.token_hex(32), "seed12": SEED12, "sol_secret": sol_secret, "wif": wif, "xprv": "xprv" + secrets.token_hex(50),
            "stellar": stellar_s, "bytes": list(raw)}


@pytest.mark.parametrize("kind", ["hex32", "seed12", "sol_secret", "wif", "xprv", "stellar", "bytes", "field_seed", "field_private_key", "field_mnemonic"])
def test_server_refuses_key_material_anywhere(site, kind):
    base, auth, tmp = site
    a = Client(base).signup_login("refuse-t228u@example.com")
    specs, ch = specs_and_challenge(a)
    w = browser_wallet(specs, ch["message"])
    sam = _secret_samples()
    body = {"addresses": w["addresses"], "proof": w["proof"], "proofs": w["proofs"]}
    if kind.startswith("field_"):
        body[kind[len("field_"):]] = "anything"
    elif kind == "bytes":
        body["client"] = sam["bytes"]
    else:
        body["addresses"] = [dict(body["addresses"][0], address=sam[kind])] + body["addresses"][1:]
    s, r = a.call("/api/wallet/register", body)
    assert s == 400 and r["error"]["code"] == "SECRET_REFUSED"
    assert auth.personal_wallet("refuse-t228u@example.com") is None and not (tmp / "acct" / "public-wallets.json").exists()
    secret_text = json.dumps(sam[kind] if not kind.startswith("field_") else "anything")
    assert (kind.startswith("field_") or secret_text.strip('"') not in json.dumps(r))                         # never echoed
    # the same material in ANY other POST (a memo, a note, signup) is refused before routing
    for path, b in (("/api/send", {"asset": "SOL", "units": "1", "to": OWNER, "memo": sam["seed12"]}), ("/api/receive", {"asset": "SOL", "units": "1", "note": sam["hex32"]}),
                    ("/api/wallets/connect", {"chain": "solana", "address": sam["sol_secret"]}), ("/api/auth/signup", {"email": "x-t228u@example.com", "password": "p" * 12, "seed_phrase": "x"})):
        s, r = a.call(path, b)
        assert s == 400 and r["error"]["code"] == "SECRET_REFUSED", path
    logs = " ".join(p.read_text() for p in tmp.rglob("*") if p.is_file() and p.suffix in (".log", ".jsonl", ".json"))
    for v in (sam["hex32"], sam["sol_secret"], sam["wif"]):
        assert v not in logs


def test_login_password_is_not_a_wallet_key_and_is_never_stored(site):
    base, auth, tmp = site
    pw = secrets.token_urlsafe(18)
    c = Client(base)
    assert c.call("/api/auth/signup", {"email": "pw-t228u@example.com", "password": pw})[0] == 200
    assert c.call("/api/auth/login", {"email": "pw-t228u@example.com", "password": pw})[0] == 200
    c.create_wallet()
    everything = " ".join(p.read_text(errors="ignore") for p in tmp.rglob("*") if p.is_file())
    assert pw not in everything and pw not in " ".join(c.seen)


def test_registration_requires_a_valid_one_time_ownership_proof(site):
    base, auth, tmp = site
    a = Client(base).signup_login("proof-a-t228u@example.com")
    b = Client(base).signup_login("proof-b-t228u@example.com")
    specs, ch = specs_and_challenge(a)
    w = browser_wallet(specs, ch["message"])
    s, r = a.call("/api/wallet/register", {"addresses": w["addresses"]})
    assert s == 400 and r["error"]["code"] == "PROOF_REQUIRED"
    _, ch = a.call("/api/wallet/challenge", {})
    bad = dict(w["proof"], signature=("0" * 128))
    s, r = a.call("/api/wallet/register", {"addresses": w["addresses"], "proof": bad, "proofs": w["proofs"]})
    assert s == 400 and r["error"]["code"] == "BAD_ADDRESS_PROOF"          # t231u: w's per-address proofs signed the OLD challenge (checked first)
    s, r = a.call("/api/wallet/register", {"addresses": w["addresses"], "proof": w["proof"], "proofs": w["proofs"]})        # the challenge was used up by the failed try
    assert s == 400 and r["error"]["code"] == "CHALLENGE_EXPIRED"
    _, ch_b = b.call("/api/wallet/challenge", {})                                                       # B's challenge signed by A's key does not work for A
    w2 = browser_wallet(specs, ch_b["message"])
    a.call("/api/wallet/challenge", {})
    s, r = a.call("/api/wallet/register", {"addresses": w2["addresses"], "proof": w2["proof"], "proofs": w2["proofs"]})
    assert s == 400 and r["error"]["code"] == "BAD_ADDRESS_PROOF"          # t231u: signed over B's challenge (the per-address proofs fail first)
    assert auth.personal_wallet("proof-a-t228u@example.com") is None
    reg = auth.registry                                                                                  # expiry (10 minutes)
    t = [1000.0]
    reg.clock = lambda: t[0]
    aid = auth.account_id("proof-a-t228u@example.com")
    c = reg.challenge(aid)
    w3 = browser_wallet(specs, c["message"])
    t[0] += NC.CHALLENGE_TTL + 1
    with pytest.raises(NC.NCError) as e:
        reg.register(aid, {"addresses": w3["addresses"], "proof": w3["proof"], "proofs": w3["proofs"]})
    assert e.value.code == "CHALLENGE_EXPIRED"


def test_registration_checks_every_public_address(site):
    base, auth, tmp = site
    a = Client(base).signup_login("shape-t228u@example.com")
    specs, ch = specs_and_challenge(a)
    w = browser_wallet(specs, ch["message"])
    A = w["addresses"]
    btc_i = [i for i, x in enumerate(A) if x["id"] == "chain:bitcoin"][0]
    bad_btc = A[btc_i]["address"][:-1] + ("2" if A[btc_i]["address"][-1] != "2" else "3")
    cases = [(A[:-1], "BAD_ADDRESSES"), (A[:-1] + [{"id": "chain:mars", "address": A[0]["address"]}], "BAD_ADDRESSES"),
             (A[:btc_i] + [dict(A[btc_i], address=bad_btc)] + A[btc_i + 1:], "BAD_ADDRESS"),
             ([A[0], dict(A[1], address=A[0]["address"] if specs[1]["kind"] == "solana" else A[1]["address"])] + A[2:], None),
             ([dict(A[0], path="m/44'/501'/9'/0'")] + A[1:], "BAD_ADDRESSES")]
    for addrs, code in cases:
        if code is None:
            continue
        s, r = a.call("/api/wallet/register", {"addresses": addrs, "proof": w["proof"], "proofs": w["proofs"]})
        assert s == 400 and r["error"]["code"] == code, code
    sol_rows = [i for i, x in enumerate(specs) if x["kind"] == "solana"]
    dup = list(A)
    dup[sol_rows[1]] = dict(dup[sol_rows[1]], address=A[sol_rows[0]]["address"])
    s, r = a.call("/api/wallet/register", {"addresses": dup, "proof": w["proof"], "proofs": w["proofs"]})
    assert s == 400 and r["error"]["code"] == "REPEATED_ADDRESS"
    s, r = a.call("/api/wallet/register", {"addresses": A, "proof": w["proof"], "proofs": w["proofs"], "note": "x"})
    assert s == 400 and r["error"]["code"] == "UNKNOWN_FIELDS"
    assert auth.personal_wallet("shape-t228u@example.com") is None


def test_owner_desk_project_and_other_accounts_addresses_are_refused(site):
    base, auth, tmp = site
    a = Client(base).signup_login("taken-a-t228u@example.com")
    b = Client(base).signup_login("taken-b-t228u@example.com")
    pa = a.create_wallet()
    specs, ch = specs_and_challenge(b)
    w = browser_wallet(specs, ch["message"])
    usdc_mint = C.BY_SYMBOL["USDC"]["mint"]
    for sol in (OWNER, DESK, usdc_mint, pa["solana"]):
        addrs = [dict(x, address=sol) if x["id"] == "chain:solana" else x for x in w["addresses"]]
        s, r = b.call("/api/wallet/register", {"addresses": addrs, "proof": w["proof"], "proofs": w["proofs"]})
        assert s == 409 and r["error"]["code"] == "ADDRESS_TAKEN"
    assert auth.personal_wallet("taken-b-t228u@example.com") is None


def test_backup_file_proves_control_and_replace_needs_consent(site):
    base, auth, tmp = site
    a = Client(base).signup_login("restore-t228u@example.com")
    pa, owner = a.create_wallet(keep_backup=True)
    _, ch = a.call("/api/wallet/challenge", {})
    proof = NCC.node({"op": "prove", "backup": owner["backup"], "passphrase": owner["passphrase"], "specs": owner["specs"], "message": ch["message"]})["proof"]
    s, r = a.call("/api/wallet/verify", {"proof": proof})
    assert s == 200 and r["verified"] is True and r["address"] == pa["solana"]
    # same backup registered again = idempotent; a DIFFERENT wallet needs replace (the UI asks first)
    specs, ch = specs_and_challenge(a)
    w2 = browser_wallet(specs, ch["message"])
    s, r = a.call("/api/wallet/register", {"addresses": w2["addresses"], "proof": w2["proof"], "proofs": w2["proofs"]})
    assert s == 409 and r["error"]["code"] == "WALLET_EXISTS"
    _, ch = a.call("/api/wallet/challenge", {})
    w3 = browser_wallet(specs, ch["message"])
    s, r = a.call("/api/wallet/register", {"addresses": w3["addresses"], "proof": w3["proof"], "proofs": w3["proofs"], "replace": True})
    assert s == 200 and r["personal_wallet"]["solana"] == [x for x in w3["addresses"] if x["id"] == "chain:solana"][0]["address"]
    assert auth.registry.issued_contains(pa["solana"])                       # the old addresses stay retired: never reused by anyone
    b = Client(base).signup_login("restore-b-t228u@example.com")
    s, r = b.call("/api/wallets/connect", {"chain": "solana", "address": pa["solana"]})
    assert s == 400 and r["error"]["code"] == "ADDRESS_IS_ENCREAZE_ISSUED"


def test_registry_files_are_owner_only_public_only_and_outside_web_root(site):
    base, auth, tmp = site
    Client(base).signup_login("perm-t208u@example.com").create_wallet()
    reg = auth.registry
    for p in (reg.path, reg.issued_path):
        assert stat.S_IMODE(os.stat(p).st_mode) == 0o600 and C.WEB.resolve() not in p.resolve().parents
    assert set(json.loads(reg.issued_path.read_text())) == {"addresses", "note"}
    s, _ = Client(base).call("/static/../accounts/public-wallets.json")
    assert s in (400, 403, 404)


def test_cannot_connect_an_encreaze_registered_address(site):
    base, auth, tmp = site
    a = Client(base).signup_login("c1-t208u@example.com")
    b = Client(base).signup_login("c2-t208u@example.com")
    pa = a.create_wallet()
    s, r = b.call("/api/wallets/connect", {"chain": "solana", "address": pa["solana"]})
    assert s == 400 and r["error"]["code"] == "ADDRESS_IS_ENCREAZE_ISSUED"
    s, r = b.call("/api/wallets/connect", {"chain": "ethereum", "address": pa["evm"].lower()})
    assert s == 400


def test_legacy_server_wallets_are_left_unused_and_never_exported(tmp_path):
    """A pre-t228u wallets.json (server-generated, ciphertext) is never decrypted, exported or shown; the account must create a new wallet."""
    acct = tmp_path / "acct"
    acct.mkdir()
    legacy = {"wallets": {"0123456789abcdef": {"addresses": {"solana": "x"}, "enc": {"alg": "AES-256-GCM", "ct": secrets.token_hex(40), "iv": secrets.token_hex(12)}}}}
    (acct / "wallets.json").write_text(json.dumps(legacy))
    auth = Auth(acct / "users.json", iterations=1000)
    d = {"users": {"old-t228u@example.com": {"email": "old-t228u@example.com", "id": "0123456789abcdef", "pw": "x", "created": "t", "wallets": {}}}}
    auth._save(d)
    assert auth.personal_wallet("old-t228u@example.com") is None
    rep = auth.registry.legacy_report()
    assert rep["legacy_server_wallets"] == 1 and "never decrypted" in rep["handling"]
    assert json.loads((acct / "wallets.json").read_text()) == legacy                     # untouched


def test_onchain_lookup_is_recorded_not_blocking(site, offline_chain_usage):
    base, auth, tmp = site
    a = Client(base).signup_login("oc-t210u@example.com")
    p = a.create_wallet()
    assert p["solana"] in offline_chain_usage.calls and p["bitcoin"] in offline_chain_usage.calls
    assert {c["onchain"] for c in p["chain_addresses"]} == {"unused"}


# ---- kept from t210u: key-free public on-chain lookups -------------------------------------------------------------------------------
from encreaze_app.onchain import ChainUsage  # noqa: E402


class FakeRPC:
    def __init__(self, sol_acct=None, sigs=(), nonce=0, code="0x", bal=0, btc_tx=0, fail=()):
        self.__dict__.update(sol_acct=sol_acct, sigs=list(sigs), nonce=nonce, code=code, bal=bal, btc_tx=btc_tx, fail=set(fail))

    def rpc(self, url, method, params):
        if method in self.fail:
            raise OSError("fixture: connection refused")
        return {"getAccountInfo": {"value": self.sol_acct}, "getSignaturesForAddress": self.sigs, "eth_getTransactionCount": hex(self.nonce),
                "eth_getCode": self.code, "eth_getBalance": hex(self.bal)}[method]

    def get(self, url):
        if "btc" in self.fail:
            raise OSError("fixture: 503")
        return {"chain_stats": {"tx_count": self.btc_tx}, "mempool_stats": {"tx_count": 0}}


ADDRS = {"solana": "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM", "evm": "0x7E5F4552091A69125d5DfCb7b8C2659029395Bdf", "bitcoin": "1BgGZ9tcN4rm9KBzDn7KprQz87SZ26SAMH"}


@pytest.mark.parametrize("kw,chain", [({"sol_acct": {"lamports": 1}}, "solana"), ({"sigs": [{"signature": "x"}]}, "solana"), ({"nonce": 3}, "ethereum"),
                                      ({"code": "0x6080"}, "ethereum"), ({"bal": 5}, "ethereum"), ({"btc_tx": 2}, "bitcoin")])
def test_chain_usage_detects_used_addresses(kw, chain):
    f = FakeRPC(**kw)
    r = ChainUsage(get=f.get, rpc=f.rpc).check(ADDRS)
    assert r["status"] == "in_use" and chain in r["in_use"]


def test_chain_usage_unused_and_failed():
    f = FakeRPC()
    r = ChainUsage(get=f.get, rpc=f.rpc).check(ADDRS)
    assert r["status"] == "all_unused" and set(r["checked_unused"]) == {"solana", "ethereum", "bnb", "arbitrum", "cronos", "bitcoin"}
    f = FakeRPC(fail={"getAccountInfo", "btc"})
    r = ChainUsage(get=f.get, rpc=f.rpc).check(ADDRS)
    assert r["status"] == "partial" and {x["chain"] for x in r["failed_sources"]} == {"solana", "bitcoin"}
    assert "solana" not in r["checked_unused"] and "bitcoin" not in r["checked_unused"]     # a failed lookup is never counted as unused


def test_live_chain_usage_if_network_works():
    """live, read-only: known-used public addresses must read in_use where the source answers. Skips if no source answered."""
    known = {"solana": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "evm": "0x7E5F4552091A69125d5DfCb7b8C2659029395Bdf", "bitcoin": "1BgGZ9tcN4rm9KBzDn7KprQz87SZ26SAMH"}
    r = ChainUsage(timeout=8).check(known)
    answered = [x for x in r["results"] if x["status"] != "failed"]
    if not answered:
        pytest.skip("no public chain source answered (network)")
    for x in answered:
        if x["chain"] in ("solana", "ethereum", "bitcoin"):
            assert x["status"] == "in_use", x["chain"]



def test_bitcoin_fallback_source_and_double_failure():
    calls = []

    def get(url):
        calls.append(url)
        if "mempool.space" in url:
            raise OSError("fixture: SSL EOF")
        return {"chain_stats": {"tx_count": 0}, "mempool_stats": {"tx_count": 0}}
    r = ChainUsage(get=get, rpc=FakeRPC().rpc).bitcoin(ADDRS["bitcoin"])
    assert r["status"] == "unused" and r["source"].startswith("blockstream.info") and "mempool.space" in r["fallback_after"][0]
    r = ChainUsage(get=lambda u: (_ for _ in ()).throw(OSError("down")), rpc=FakeRPC().rpc).bitcoin(ADDRS["bitcoin"])
    assert r["status"] == "failed" and "mempool.space" in r["reason"] and "blockstream.info" in r["reason"]



def test_t211u_no_shared_deposit_address_and_no_mixing(site):
    """bank-account rule: each account's receive addresses are its own; A's address never appears in B's views, the owner's shared address is not
    shown as a logged-in account's receive address, and a paper deposit lands only on the account that recorded it."""
    base, auth, tmp = site
    a = Client(base).signup_login("bank-a-t211u@example.com")
    b = Client(base).signup_login("bank-b-t211u@example.com")
    pa, pb = a.create_wallet(), b.create_wallet()
    views = ["/api/overview", "/api/receive/SOL", "/api/receive/USDC", "/api/receive/ETH", "/api/receive/BTC", "/api/receive/JUP", "/api/interop",
             "/api/wallets", "/api/account-wallet", "/api/asset/SOL"]
    for me, mine, other in ((a, pa, pb), (b, pb, pa)):
        for v in views:
            s, d = me.call(v)
            txt = json.dumps(d)
            assert s == 200, v
            for k in ("solana", "evm", "bitcoin"):
                assert other[k] not in txt and other[k].lower() not in txt.lower(), (v, k)        # never another account's address
            if v != "/api/overview":                                                              # overview may describe owner payout rules elsewhere
                assert OWNER not in txt, v
        chains = {c["id"]: c for c in me.call("/api/wallets")[1]["chains"]}
        assert chains["solana"]["receive_on_file"] == mine["solana"] and chains["ethereum"]["receive_on_file"] == mine["evm"]
        assert chains["bitcoin"]["receive_on_file"] == mine["bitcoin"] and chains["stellar"]["receive_on_file"] is None
        r = me.call("/api/interop/route", {"chain": "solana", "asset": "USDC", "units": "1"})[1]
        assert r["destination"]["address"] == mine["solana"]
    # paper deposit on A only
    ra = a.call("/api/receive", {"asset": "SOL", "units": "2"})[1]
    assert ra["to_address"] == asset_addr(pa, "SOL", "solana")                 # t215u: recorded against A's own SOL asset address
    sa = [x for x in a.call("/api/overview")[1]["assets"] if x["symbol"] == "SOL"][0]
    sb = [x for x in b.call("/api/overview")[1]["assets"] if x["symbol"] == "SOL"][0]
    assert str(sa["wallet_units"]) == "2" and str(sb["wallet_units"]) in ("0", "None", "0.0")
    # B sending to A's personal address records a debit on B only; nothing is credited to A (paper, nothing sent)
    b.call("/api/receive", {"asset": "SOL", "units": "1"})
    s, r = b.call("/api/send", {"asset": "SOL", "units": "1", "to": pa["solana"]})
    assert s == 200 and r.get("sent") in (False, None)
    sa2 = [x for x in a.call("/api/overview")[1]["assets"] if x["symbol"] == "SOL"][0]
    assert str(sa2["wallet_units"]) == "2"
