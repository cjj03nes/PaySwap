import os
import sys
from decimal import Decimal
from pathlib import Path

sys.dont_write_bytecode = True
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Live actions in tests use the mock transport: no mainnet write, no real funds.
os.environ["ENCREAZE_LIVE_TRANSPORT"] = "mock"
os.environ["ENCREAZE_TEST_WALLET"] = "1"
os.environ.setdefault("ENCREAZE_MODE", "LIVE")

# t265u: tests always run with synthetic owner / treasury values (public addresses of well-known fixtures), regardless of the operator environment.
# t288u: tests never read the operator's local .env.private (point the loader at a path that does not exist)
os.environ["ENCREAZE_PRIVATE_ENV_FILE"] = str(Path(__file__).resolve().parent / "no-such-local-private-env")
os.environ["ENCREAZE_OWNER_EMAIL"] = "owner@encreaze.example"
os.environ["ENCREAZE_TREASURY_SOL_ADDRESS"] = "AyeRctPU7GBSgLbVtpUormHBoUGvSbpMtNMR6h8V8Cs1"
os.environ["ENCREAZE_TREASURY_USDC_ADDRESS"] = "3iUfnjYKZuhDyUbVxFAGjX2bnpuU36gPPn4v9Q22dKEQ"
os.environ["ENCREAZE_TREASURY_BTC_ADDRESS"] = "bc1qxfhtswpwmg45cs0e03dc8frvwepnjfm5nh8de4"
from encreaze_app import config as C  # noqa: E402
from encreaze_app.core import Encreaze  # noqa: E402
from encreaze_app.prices import PriceBook  # noqa: E402
from pbot_api.market import ApiMarket  # noqa: E402
from pbot_token.market import MarketError  # noqa: E402
from pbot.defi.net import SourceError  # noqa: E402
from asset_storage.prices import FixedPriceProvider  # noqa: E402

USD = {"SOL": Decimal(100), "USDC": Decimal(1), "JUP": Decimal(2), "MSOL": Decimal(120), "USDY": Decimal("1.15"), "USYC": Decimal("1.10"), "OUSG": Decimal("105")}


class FakeMarket(ApiMarket):
    """Offline fixture market (same pattern as pbot-api's tests): fixed prices; quotes = units x price_in / price_out; USYC and OUSG untradable."""

    def __init__(self):
        super().__init__(prices=FixedPriceProvider({"USYC": "1.10", "USDY": "1.15", "OUSG": "105"}, source="fixture"))
        self.usd = dict(USD)
        self.fail_spot = False
        self.untradable = {"USYC", "OUSG"}

    def spot_usd(self, symbol):
        s = symbol.upper()
        if s == "USDC":
            return {"symbol": "USDC", "usd": Decimal(1), "source": "par assumption", "at": "t"}
        if self.fail_spot:
            raise MarketError("spot-price", "fixture: source down")
        return {"symbol": s, "usd": self.usd[s], "source": "fixture", "at": "t"}

    def quote(self, i, o, units, slippage_bps=50):
        i, o = i.upper(), o.upper()
        if i in self.untradable or o in self.untradable:
            return {"status": "not quoted", "reason": "fixture: not tradable", "in": i, "out": o}
        return {"status": "quoted", "source": "fixture", "in": i, "out": o, "in_units": str(units), "out_units": str(Decimal(units) * self.usd[i] / self.usd[o]),
                "price_impact_pct": "0", "route": ["fixture"]}

    def backing_to_usdc(self, token, units):
        if token == "USDC":
            return {"status": "quoted", "source": "1:1", "usdc_out": str(Decimal(units))}
        if token in self.untradable:
            return {"status": "not quoted", "reason": "fixture: not tradable"}
        return {"status": "quoted", "usdc_out": str(Decimal(units) * Decimal(self.prices.prices[token]))}


class FakeNet:
    def get(self, url, source, params=None, headers=None, tries=3):
        raise SourceError(source, "fixture: no route")


class FakeFetch:
    def __init__(self):
        self.fail = False
        self.missing = set()
        self.calls = []

    def __call__(self, url, timeout=20):
        self.calls.append(url)
        if self.fail:
            raise OSError("fixture: network down")
        if "price/v3" in url:      # internal test fixture only (never served by the site)
            return {C.BY_SYMBOL[s]["mint"]: {"usdPrice": p} for s, p in (("USDT", 1.0), ("JUP", 2.0), ("JITOSOL", 110.0), ("BONK", 0.00002), ("WIF", 1.5), ("USDC", 1.0))}
        if "coins.llama.fi/prices/current" in url:
            fx = {"coingecko:solana": 100, "coingecko:usd-coin": 1, "coingecko:tether": 1, "coingecko:jupiter-exchange-solana": 2, "coingecko:msol": 120}
            keys = url.split("/prices/current/")[1].split(",")
            return {"coins": {k: {"price": v, "timestamp": 1700000000, "confidence": 0.99} for k, v in fx.items() if k in keys and k not in self.missing}}
        if "coins.llama.fi" in url:
            key = url.split("/chart/")[1].split("?")[0]
            return {"coins": {key: {"prices": [{"timestamp": 1700000000 + 86400 * i, "price": 100 + i} for i in range(30)]}}}
        raise AssertionError(url)


@pytest.fixture(autouse=True)
def offline_market_checks(monkeypatch):
    """t236u: tests never read live gas / liquidity. OFFLINE FIXTURE: 1 gwei on every EVM chain, no DEX pool listed anywhere."""
    from encreaze_app import xchain as X
    monkeypatch.setattr(X, "CHECKS", X.MarketChecks(rpc=lambda url, method, params, timeout=10: hex(10 ** 9), fetch=lambda url, timeout=15: [], ttl=0))


@pytest.fixture
def mk():
    return FakeMarket()


@pytest.fixture
def fetch():
    return FakeFetch()


@pytest.fixture
def app(tmp_path, mk, fetch):
    return Encreaze(tmp_path / "led", market=mk, prices=PriceBook(mk, fetch=fetch, ttl=0, hist_ttl=0, fail_ttl=0), net=FakeNet(), venue_prices=mk.prices, label="TEST")



class OfflineChainUsage:
    """t210u: offline stand-in for the live on-chain usage checker (tests never hit the network unless a test opts in). Every lookup answers
    'unused' from a fixture source unless a test sets in_use / fail."""
    def __init__(self):
        self.in_use, self.fail, self.calls = set(), set(), []

    def check(self, addrs):
        from encreaze_app.onchain import summarize
        res = []
        for chain, key in (("solana", "solana"), ("ethereum", "evm"), ("bitcoin", "bitcoin")):
            a = addrs[key]
            self.calls.append(a)
            if a in self.fail or chain in self.fail:
                res.append({"chain": chain, "source": "fixture", "status": "failed", "reason": "fixture: source down"})
            else:
                res.append({"chain": chain, "source": "fixture", "status": "in_use" if a in self.in_use else "unused"})
        return summarize(res)

    def check_list(self, items):
        """t215u: every chain / asset address looked up on its own chain (offline fixture)."""
        from encreaze_app.onchain import summarize
        self.list_calls = getattr(self, "list_calls", []) + [list(items)]
        res = []
        for it in items:
            a = it["address"]
            self.calls.append(a)
            st = "failed" if (a in self.fail or it["chain"] in self.fail) else ("in_use" if a in self.in_use else "unused")
            r = {"chain": it["chain"], "source": "fixture", "status": st, "id": it["id"], "address": a}
            if st == "failed":
                r["reason"] = "fixture: source down"
            res.append(r)
        return summarize(res)


@pytest.fixture(autouse=True)
def offline_chain_usage(monkeypatch):
    from encreaze_app import noncustodial as NC
    fake = OfflineChainUsage()
    monkeypatch.setattr(NC, "make_checker", lambda: fake)
    return fake


@pytest.fixture(autouse=True)
def private_ops_dir(tmp_path, monkeypatch):
    """t227u: tests never write the real pause switch or monitor log (ops/): every test gets its own temp ops dir."""
    from encreaze_app import launch as LG
    monkeypatch.setattr(LG, "OPS_DIR", tmp_path / "ops-t227u")
    from encreaze_app import deploy_ghost as DG   # t239u: the readiness route reads the real ops/ ghost records; tests get their own empty dir
    _OrigDG = DG.DeployGhost

    class _TestDG(_OrigDG):                      # make_server builds its own DeployGhost(ops_dir); with no ops_dir it would read the real ops/
        def __init__(self, ops_dir=None, *a, **k):
            super().__init__(ops_dir or (tmp_path / "ops-deploy-t239u"), *a, **k)
    monkeypatch.setattr(DG, "DeployGhost", _TestDG)
    return tmp_path / "ops-t227u"
