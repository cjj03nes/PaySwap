"""t215u (chain address per chain, asset address per asset, derivation paths). t228u: the addresses are derived in the owner's BROWSER (ncwallet.js) from a
seed only the owner holds; the server stores and serves the public addresses. (t216u server-side encryption tests were retired with the server key vault.)
No private key or seed is printed by these tests."""
import json

import pytest

from encreaze_app import config as C
from encreaze_app import hdwallet as H
from encreaze_app import interop as I
from test_wallet_t208u import DESK, OWNER, Client, site  # noqa: F401  (fixture)
from ncclient import create_wallet

EVM = ("ethereum", "bnb", "cronos", "arbitrum", "robinhood")


def every_address(p):
    return [p["solana"], p["evm"], p["bitcoin"]] + [c["address"] for c in p["chain_addresses"]] + [a["address"] for a in p["asset_addresses"]]


def n(a):
    return a.lower() if a.startswith("0x") else a


def keys(x):
    out = set()
    if isinstance(x, dict):
        for k, v in x.items():
            out.add(k)
            out |= keys(v)
    elif isinstance(x, list):
        for v in x:
            out |= keys(v)
    return out


@pytest.fixture
def two(site):  # noqa: F811
    base, auth, tmp = site
    a = Client(base).signup_login("alice-t215u@example.com")
    b = Client(base).signup_login("bob-t215u@example.com")
    pa, pb = create_wallet(a), create_wallet(b)
    return a, b, pa, pb, auth


def test_each_chain_has_its_own_address(two):
    a, b, pa, pb, auth = two
    for p in (pa, pb):
        ch = {c["chain"]: c for c in p["chain_addresses"]}
        assert set(ch) == {"solana", "bitcoin", "stellar", "pi"} | set(EVM)
        assert len({n(c["address"]) for c in ch.values()}) == 9                   # 9 chains, 9 different addresses
        assert len({ch[c]["address"].lower() for c in EVM}) == 5                   # EVM chains never share one address
        assert len({c["path"] + c["kind"] for c in ch.values()}) == 9 and len({c["path"] for c in ch.values()}) == 9
        for c in ch.values():
            fam = "ethereum" if c["chain"] in EVM else c["chain"]
            assert I.check_address(fam, c["address"])[0], c["chain"]
        assert ch["ethereum"]["path"] == "m/44'/60'/0'/0/0" and ch["bnb"]["path"] == "m/44'/60'/1'/0/0" and ch["solana"]["path"] == "m/44'/501'/0'/0'"
        assert ch["stellar"]["address"].startswith("G") and ch["pi"]["address"].startswith("G") and ch["bitcoin"]["address"].startswith("1")
        assert n(ch["ethereum"]["address"]) == n(p["evm"]) and ch["solana"]["address"] == p["solana"] and ch["bitcoin"]["address"] == p["bitcoin"]   # t228u: main = chain address (one seed)


def test_each_asset_has_its_own_address(two):
    a, b, pa, pb, auth = two
    for p in (pa, pb):
        rows = p["asset_addresses"]
        chain_addrs = {n(c["address"]) for c in p["chain_addresses"]}
        assert len({n(r["address"]) for r in rows}) == len(rows)                   # no two assets / chains share an asset address
        assert not ({n(r["address"]) for r in rows} & chain_addrs)                 # asset address != any chain address
        assert len({(r["chain"], r["path"]) for r in rows}) == len(rows)           # every path distinct
        syms = {r["symbol"] for r in rows}
        stocks = [x["symbol"] for x in C.SUPPORTED if x.get("group") == "tokenized-stocks"]
        assert len(stocks) == 23 and set(stocks) <= syms and "TOKENIZED-STOCKS" not in syms
        assert {r["chain"] for r in rows if r["symbol"] == "USDC"} == {"solana", "ethereum", "bnb", "arbitrum", "cronos", "stellar"}
        assert len(syms) == 66 and len(rows) == 89
        assert {x["symbol"] for x in p["hd"]["assets_without_native_address"] if not x["has_solana_wrapped_asset_address"]} == {"GRAM", "USDD", "HYPE", "BCH", "ETC"}
        assert set(p["hd"]["skipped_chains"]) == {"ton", "chainlink-cre"}
        for r in rows:
            fam = "ethereum" if r["chain"] in EVM else r["chain"]
            assert I.check_address(fam, r["address"])[0], (r["symbol"], r["chain"])


def test_no_address_repeats_across_accounts_or_owner_desk(two):
    a, b, pa, pb, auth = two
    A, B = {n(x) for x in every_address(pa)}, {n(x) for x in every_address(pb)}
    assert len(A) == 9 + 89 and len(every_address(pa)) == 3 + 9 + 89 and len(B) == 9 + 89     # t228u: the 3 main addresses ARE chain addresses
    assert not (A & B) and not ({n(OWNER), n(DESK)} & (A | B))
    assert {c["path"] for c in pa["chain_addresses"]} == {c["path"] for c in pb["chain_addresses"]}        # same public layout, different seeds
    reg = auth.registry.issued()
    assert (A | B) <= reg                                                         # every address is in the no-twins registry
    # never shown to the other account
    for me, other in ((a, pb), (b, pa)):
        for v in ("/api/account-wallet", "/api/receive/NVDAx", "/api/receive/USDC", "/api/receive/ETH", "/api/overview"):
            txt = json.dumps(me.call(v)[1]).lower()
            assert not any(n(x).lower() in txt for x in every_address(other)), v


def test_receive_shows_asset_address_and_chain_address(two):
    a, b, pa, pb, auth = two
    ch = {c["chain"]: c for c in pa["chain_addresses"]}
    for sym, chain in (("NVDAx", "solana"), ("ETH", "ethereum"), ("CAKE", "bnb"), ("ARB", "arbitrum"), ("CRO", "cronos"), ("BTC", "bitcoin"), ("PI", "pi"), ("XMR", "solana")):
        r = a.call("/api/receive/" + sym)[1]
        want = [x for x in pa["asset_addresses"] if x["symbol"] == sym and x["chain"] == chain][0]
        assert r["asset_address"] == r["address"] == want["address"] and r["asset_path"] == want["path"]
        assert r["chain_address"] == ch[chain]["address"] and r["chain_path"] == ch[chain]["path"]
        assert r["asset_address"] != r["chain_address"]
    u = a.call("/api/receive/USDC")[1]
    assert len(u["route"]["routes"]) == 6 and len({x["asset_address"].lower() for x in u["route"]["routes"]}) == 6
    assert a.call("/api/receive/TOKENIZED-STOCKS")[1]["address"] is None          # the category itself has no address


def test_t228u_view_is_public_only_and_browser_derived(two):
    a, b, pa, pb, auth = two
    for p in (pa, pb):
        assert not {"enc", "ct", "salt", "iv", "tag", "encryption", "seed_hex"} & keys(p)          # no ciphertext / salt / nonce fields anywhere
        assert "browser" in p["hd"]["seed"] and "never sent" in p["hd"]["seed"] and p["proof"]["alg"] == "ed25519" and p["proof"]["address"] == p["solana"]
        assert p["hd"]["counts"] == {"chain_addresses": 9, "asset_addresses": 89, "assets_with_address": 66}
    d = json.loads(auth.registry.path.read_text())["wallets"]
    for w in d.values():
        assert {x["path"] for x in w["addresses"]} == {x["path"] for x in H.specs()}                # paths come from the server's PUBLIC spec


def test_specs_are_public_and_distinct():
    sp = H.specs()
    assert len(sp) == 98 and len({x["id"] for x in sp}) == 98 and len({(x["kind"], x["path"]) for x in sp}) == 98
    assert all(x["kind"] in ("solana", "stellar") and x["path"].endswith("'") for x in sp if x["chain"] in ("solana", "stellar", "pi"))
