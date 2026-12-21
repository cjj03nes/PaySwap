"""t232u: Zerion as one read-only source (offline fake fetch; the real key is never used, read or printed by these tests)."""
import json
import urllib.parse

from encreaze_app import zerion as ZR
from encreaze_app.zerion import Zerion
from encreaze_app import config as C
from test_accounts_t205u import Client
from test_launch_t227u import serve

SOL = C.RECEIVE_ADDRESS
EVM = "0x7e5f4552091a69125d5dfcb7b8c2659029395bdf"


def q(url):
    return dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))


def test_solana_never_sends_the_positions_filter_and_evm_asks_robinhood_defi():
    s = q(ZR.positions_url(SOL))
    assert s == {"currency": "usd"} and "filter[positions]" not in ZR.positions_url(SOL)
    e = q(ZR.positions_url(EVM))
    assert e == {"currency": "usd", "filter[chain_ids]": "robinhood", "filter[positions]": "only_complex"}
    assert ZR.positions_url("not an address!") is None


def test_real_fields_are_kept_and_missing_values_stay_none():
    row = {"id": "p1", "attributes": {"protocol": "Morpho", "position_type": "deposit", "quantity": {"numeric": "1.5"}, "value": None, "group_id": "g1",
                                      "fungible_info": {"symbol": "USDC"}}, "relationships": {"chain": {"data": {"id": "robinhood"}}}}
    z = Zerion(fetch=lambda url, timeout=20: {"data": [row]})
    p = z.positions(EVM)
    assert p["status"] == "ok" and p["positions"][0] == {"id": "p1", "chain": "robinhood", "protocol": "Morpho", "position_type": "deposit", "name": None, "token": "USDC",
                                                         "quantity": "1.5", "value_usd": None, "price_usd": None, "group_id": "g1"}


def test_failure_is_unavailable_with_no_invented_positions_and_no_key_in_the_answer(tmp_path, monkeypatch):
    def boom(url, timeout=20):
        raise RuntimeError("HTTP 401")
    p = Zerion(fetch=boom).positions(SOL)
    assert p["status"] == "unavailable" and p["positions"] is None and "401" in p["reason"]
    kf = tmp_path / "z.env"
    kf.write_text("ZERION_API_KEY=test-only-not-a-real-key\n")
    monkeypatch.delenv("ZERION_API_KEY", raising=False)
    seen = {}
    class R:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b'{"data": []}'
    def fake_open(req, timeout=20):
        seen["auth"], seen["ua"] = req.get_header("Authorization"), req.get_header("User-agent")
        return R()
    monkeypatch.setattr(ZR.urllib.request, "urlopen", fake_open)
    out = ZR.http_get(ZR.BASE + "/chains/", key_path=kf)
    assert out == {"data": []} and seen["auth"].startswith("Basic ") and seen["ua"] == ZR.UA
    assert "test-only-not-a-real-key" not in json.dumps(Zerion(fetch=lambda u, timeout=20: {"data": []}).chains())


def test_defi_positions_endpoint_queries_nothing_without_a_registered_wallet(tmp_path, mk, fetch):
    s, base, pool, auth = serve(tmp_path, mk, fetch)
    try:
        c = Client(base).signup_login("zerion-t232u@example.com")
        st, r = c.call("/api/defi-positions")
        assert st == 200 and r["wallets"] == [] and r["counted_in_balance"] is False and "nothing was queried" in r["note"]
        assert Client(base).call("/api/defi-positions")[0] == 401
    finally:
        s.shutdown()
        s.server_close()
