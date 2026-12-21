"""t205u / t206u: every account has its own credentials and its own balance (starts at $0.00; moves only with deposits, withdrawals, real connected-wallet
balances and live price changes); two accounts cannot read or change each other's data. Individual tokenized stocks are supported assets.
Offline: conftest fixture market / fetch (internal test fixtures, never served) + a fake chain API below. No password is printed."""
import json
import secrets
import threading
import urllib.error
import urllib.request
from decimal import Decimal

import pytest

from encreaze_app import assets as AS
from encreaze_app import config as C
from encreaze_app.accounts import AccountApps
from encreaze_app.auth import Auth
from encreaze_app.onchain import ChainReader
from encreaze_app.prices import PriceBook
from encreaze_app.server import make_server

AAPLX = dict((s, m) for s, _n, m, _d, _k in AS.TOKENIZED_STOCKS)["AAPLx"]
WATCHED = "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM"     # any valid base58 32-byte public address (test only; the fake chain API answers for it)


class FakeChain:
    """fake public chain API: one Solana address holding 1.5 SOL and 2 AAPLx; Robinhood has no reader (unavailable)."""
    def rpc(self, url, method, params, timeout=15):
        if method == "getBalance":
            return {"value": 1_500_000_000 if params[0] == WATCHED else 0}
        if method == "getTokenAccountsByOwner":
            if params[0] != WATCHED or params[1]["programId"].startswith("Tokenkeg"):
                return {"value": []}
            return {"value": [{"account": {"data": {"parsed": {"info": {"mint": AAPLX, "tokenAmount": {"amount": "200000000", "decimals": 8}}}}}}]}
        raise AssertionError(method)

    def get(self, url, timeout=15):
        raise AssertionError(url)


class Client:
    def __init__(self, base):
        self.base, self.cookie = base, None

    def call(self, path, body=None):
        h = {"Cookie": self.cookie} if self.cookie else {}
        data = None
        if body is not None:
            h.update({"Content-Type": "application/json", "X-Encreaze": "paper"})
            data = json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=data, headers=h, method="POST" if body is not None else "GET")
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                if r.headers.get("Set-Cookie", "").startswith("enc_session="):
                    self.cookie = r.headers["Set-Cookie"].split(";")[0]
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def signup_login(self, email):
        pw = secrets.token_urlsafe(16)                    # random, never printed
        assert self.call("/api/auth/signup", {"email": email, "password": pw})[0] == 200
        assert self.call("/api/auth/login", {"email": email, "password": pw})[0] == 200
        return self


@pytest.fixture
def pool_srv(tmp_path, mk, fetch):
    fc = FakeChain()
    pool = AccountApps(tmp_path / "led", market=mk, prices=PriceBook(mk, fetch=fetch, ttl=0, hist_ttl=0, fail_ttl=0), net=__import__("conftest").FakeNet(),
                       venue_prices=mk.prices, chain_reader=ChainReader(get=fc.get, rpc=fc.rpc, ttl=0))
    auth = Auth(tmp_path / "acct" / "users.json", iterations=1000)
    s = make_server(pool, 0, auth=auth)
    port = s.server_address[1]
    s.server_close()
    s = make_server(pool, port, auth=auth)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{port}", pool, auth, tmp_path
    s.shutdown()
    s.server_close()


def total(c):
    s, d = c.call("/api/overview")
    assert s == 200, d
    return Decimal(d["balance"]["total_usd"]), d


def test_new_accounts_start_at_zero_and_are_separate(pool_srv):
    base, pool, auth, tmp = pool_srv
    a = Client(base).signup_login("alice@example.com")
    b = Client(base).signup_login("bob@example.com")
    ta, da = total(a)
    tb, db = total(b)
    assert ta == 0 and tb == 0 and da["account"] != db["account"] and da["holder"] != db["holder"]
    # each account has its own random id and its own ledger directory; no plaintext password in the accounts file
    users = json.loads((tmp / "acct" / "users.json").read_text())["users"]
    assert {u["id"] for u in users.values()} == {da["account"], db["account"]}
    assert (tmp / "led" / "accounts" / da["account"]).is_dir() and (tmp / "led" / "accounts" / db["account"]).is_dir()
    # alice deposits (paper record) 2 SOL -> only alice's balance moves
    s, r = a.call("/api/receive", {"asset": "SOL", "units": "2"})
    assert s == 200 and r["recorded"]
    ta, _ = total(a)
    tb, _ = total(b)
    assert ta == Decimal("200") and tb == 0          # fixture SOL price 100
    # bob cannot see alice's records and cannot spend her SOL
    assert [x for x in b.call("/api/activity")[1]["activity"] if x["event"] != "TOKEN_DEFINED"] == []   # only the token's own definition record
    assert b.call("/api/asset/SOL")[1]["asset"]["amount"] == "0"
    s, r = b.call("/api/send", {"asset": "SOL", "units": "1", "to": C.RECEIVE_ADDRESS})
    assert s == 422 and r["error"]["code"] == "INSUFFICIENT_PAPER_BALANCE"
    assert [x["event"] for x in a.call("/api/activity")[1]["activity"] if x["ledger"] == "wallet"] == ["WALLET_RECEIVE"]
    # alice's ledger files hold her records; bob's wallet ledger is empty
    assert (tmp / "led" / "accounts" / da["account"] / "wallet-paper.jsonl").read_text().count("WALLET_RECEIVE") == 1
    assert (tmp / "led" / "accounts" / db["account"] / "wallet-paper.jsonl").read_text().strip() == ""
    # the legacy shared ledger directory is not used by any account
    assert not (tmp / "led" / "wallet-paper.jsonl").exists()


def test_balance_moves_with_withdrawals_and_live_price_changes(pool_srv, mk):
    base, *_ = pool_srv
    a = Client(base).signup_login("carol@example.com")
    assert total(a)[0] == 0
    a.call("/api/receive", {"asset": "SOL", "units": "2"})
    assert total(a)[0] == Decimal("200")
    s, r = a.call("/api/send", {"asset": "SOL", "units": "0.5", "to": C.RECEIVE_ADDRESS})
    assert s == 200 and r["sent"] is False and r["signed"] is False
    assert total(a)[0] == Decimal("150")
    mk.usd["SOL"] = Decimal(120)                      # market moves: marketPrice = avg(120 market, 100 DefiLlama) = 110
    t, d = total(a)
    assert t == Decimal("165") and next(x for x in d["assets"] if x["symbol"] == "SOL")["price"]["usd"] == "110"


def test_connected_wallet_real_balance_is_per_account(pool_srv, fetch):
    base, *_ = pool_srv
    a = Client(base).signup_login("dave@example.com")
    b = Client(base).signup_login("erin@example.com")
    s, r = b.call("/api/wallets/connect", {"chain": "solana", "address": WATCHED})
    assert s == 200
    b.call("/api/wallets/connect", {"chain": "robinhood", "address": "0x" + "ab" * 20})
    tb, d = total(b)
    sol = next(x for x in d["assets"] if x["symbol"] == "SOL")
    aapl = next(x for x in d["assets"] if x["symbol"] == "AAPLx")
    assert sol["onchain_units"] == "1.5" and Decimal(sol["balance_usd"]) == Decimal("150")
    assert aapl["onchain_units"] == "2" and aapl["balance_usd"] is None          # no fixture price for AAPLx -> unavailable, left out of the total
    assert any(x["symbol"] == "AAPLx" for x in d["balance"]["incomplete"])
    assert tb == Decimal("150") and d["balance"]["breakdown"]["onchain_usd"] == "150"
    assert [x["chain"] for x in d["balance"]["onchain_unavailable"]] == ["robinhood"]
    # alice sees none of it
    ta, da = total(a)
    assert ta == 0 and da["balance"]["onchain"] == [] and a.call("/api/wallets")[1]["wallets"] == {}


def test_tokenized_stocks_listed_under_category():
    stocks = [a for a in C.SUPPORTED if a.get("parent") == C.STOCKS]
    assert len(stocks) == len(AS.TOKENIZED_STOCKS) >= 20
    assert C.BY_SYMBOL[C.STOCKS]["category"] and C.BY_SYMBOL[C.STOCKS]["order"] == 21
    for i, a in enumerate(stocks, 1):
        assert a["mint"] and a["native_chain"] == AS.SOLANA and a["kraken_pair"].endswith("xUSD") and a["sub_order"] == f"21.{i}"
        assert a["symbol"] in C.WALLET_ASSETS
    assert {"AAPLx", "NVDAx", "TSLAx", "SPYx"} <= set(C.STOCK_SYMBOLS)


def test_stock_detail_receive_and_category_list(app):
    d = app.asset_detail("AAPLx")
    assert d["receive"]["address"] == C.RECEIVE_ADDRESS and d["receive"]["network"] == "Solana"
    assert d["asset"]["price"]["status"] == "SOURCE FAILED"          # fixture has no AAPLx price: shown unavailable, never filled
    cat = app.asset_detail("Tokenized Stocks".replace(" ", "-").upper())
    assert [s["symbol"] for s in cat["stocks"]] == C.STOCK_SYMBOLS


def test_jupiter_price_batch_is_chunked_to_50(app, fetch):
    app.prices.jup_batch()
    calls = [u for u in fetch.calls if "price/v3" in u]
    assert calls and all(len(u.split("ids=")[1].split(",")) <= 50 for u in calls)
