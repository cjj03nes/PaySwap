"""ENCREAZE core: one object that surfaces the existing paper ecosystem for the dashboard.

  * $pBOT buy / sell / swap, principal protection ($20 once per holder), protected-lot interest, optimizer deposit / use / status, reserves:
    the pbot-api Service (imported read-only) over the site's OWN token ledger (ledger/token-paper.jsonl). Rules are the existing ones, unchanged.
  * protected Farm / protected Stake: the pbot-optimizer DeFi venue (pbot.defi.protected.Venue, read-only import) over the site's OWN DeFi ledger
    (ledger/defi-paper.jsonl). Interest split 30/30/40 is the venue's rule, unchanged.
  * receive / send / wallet swaps: the site's paper wallet ledger (ledger/wallet-paper.jsonl).
  * USDDenomination: asset_storage.denomination (counting starts at 1).
Nothing is sent, signed, deployed or placed. LIVE trading does not exist in this package."""
from __future__ import annotations

import json
import os
import re
import threading
from decimal import Decimal, InvalidOperation
from pathlib import Path

from . import config as C
from .prices import PriceBook
from .interop import Interop, CHAIN_BY_ID, check_address, locations, looks_secret
from . import assets as AS
from .wallet import Wallet, WalletError, fmt

from pbot_api.engine import ApiToken  # noqa: E402
from pbot_api.server import routes as api_routes  # noqa: E402
from pbot_api.service import ApiError, Service  # noqa: E402
from pbot_token.engine import TokenError  # noqa: E402
from asset_storage.denomination import denominate  # noqa: E402
from pbot.defi.book import Book  # noqa: E402
from pbot.ledger import Ledger  # noqa: E402
from pbot.defi.net import Net, SourceError  # noqa: E402
from pbot.defi.protected import SHARE_ADDRESS_BPS, SHARE_FARMER_BPS, SHARE_RESERVES_BPS, Venue  # noqa: E402

ZERO = Decimal(0)
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
H = C.PARTNER["id"] + ":" + C.HOLDER        # legacy single-holder id (tests / CLI); per-account apps use their own holder id (t205u)


class SiteError(Exception):
    def __init__(self, status: int, code: str, message: str, extra: dict | None = None):
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra or {}


def dec(v, name: str) -> Decimal:
    if v is None or isinstance(v, bool):
        raise SiteError(400, "BAD_REQUEST", f"'{name}' is required (a number > 0)")
    try:
        d = Decimal(str(v).strip())
    except InvalidOperation:
        raise SiteError(400, "BAD_REQUEST", f"'{name}' must be a number") from None
    if not d.is_finite() or d <= 0:
        raise SiteError(400, "BAD_REQUEST", f"'{name}' must be a number > 0")
    if d.adjusted() > 24 or d.adjusted() < -24 or len(d.as_tuple().digits) > 60:   # t202u: bounds huge exponents (1e999999999 would expand to a GB string)
        raise SiteError(400, "BAD_REQUEST", f"'{name}' is out of range")
    return d


_SEED_WORD = re.compile(r"^[a-z]{3,8}$")


def free_text(v, limit: int, name: str) -> str:
    """t202u: optional note / memo text. Refused (never stored) if it looks like a seed phrase or a private key."""
    s = str(v or "")[:limit]
    words = s.split()
    why = None
    if len(words) in (12, 15, 18, 21, 24) and all(_SEED_WORD.match(w) for w in words):
        why = "looks like a seed / recovery phrase"
    for w in [s.strip()] + words:
        why = why or looks_secret(w)
    if why:
        raise SiteError(400, "SECRET_REFUSED", f"'{name}' refused and not stored: it {why}. Never enter a seed phrase or private key.")
    return s


def solana_address_ok(a: str) -> bool:
    if not isinstance(a, str) or not 32 <= len(a) <= 44 or any(ch not in B58 for ch in a):
        return False
    n = 0
    for ch in a:
        n = n * 58 + B58.index(ch)
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    raw = b"\x00" * (len(a) - len(a.lstrip("1"))) + raw
    return len(raw) == 32


def is_fiat(s: str) -> bool:
    return C.BY_SYMBOL.get(s, {}).get("group") == "fiat"


def categories_view(rows: list) -> list:
    """t239u: the [Categories] list on the supported assets: Cryptocurrencies, Stocks, Fiat, each with its assets."""
    out = []
    for c in C.CATEGORIES:
        members = [r for r in rows if r.get("asset_category") == c]
        out.append({"category": c, "count": len(members), "symbols": [r["symbol"] for r in members],
                    **({"base": C.FIAT.BASE, "base_rate_rule": C.FIAT.BASE_RATE_RULE, "source": "Frankfurter (https://frankfurter.dev)"} if c == "Fiat" else {})})
    return out


def norm_sym(s) -> str:
    if not isinstance(s, str) or not s.strip():
        raise SiteError(400, "BAD_REQUEST", "asset symbol is required")
    t = s.strip().lstrip("$").upper()
    if t not in C.BY_KEY:
        raise SiteError(400, "BAD_REQUEST", f"unsupported asset {s!r}; supported: {[a['symbol'] for a in C.SUPPORTED]}")
    return C.BY_KEY[t]



def validate_backing(asset: str | None, backing: str | None) -> str:
    """t240u: enforce the no-self-backing rule. Any backing asset in [$USYC, $USDY, $OUSG, $SUSD, $SUDS, $yUSDC]
    cannot back itself (e.g. pr_$USYC must use a backing other than USYC)."""
    if backing is not None and str(backing).strip():
        b = str(backing).strip().lstrip("$").upper()
        if C.is_self_backing(asset, b):
            raise SiteError(422, "SELF_BACKING_FORBIDDEN", "self-backing is forbidden: " + str(asset) + " cannot be backed by " + b + "; choose a different backing asset")
        return b
    return C.choose_non_self_backing(asset)

def _q2(x: Decimal) -> str:
    return fmt(Decimal(x).quantize(Decimal("0.00000001")))


class Encreaze:
    def __init__(self, ledger_dir=None, market=None, prices=None, net=None, venue_prices=None, swap_fn=None, label: str | None = None, interop=None, http=None,
                 holder: str | None = None, chain_reader=None, account: str | None = None):
        d = Path(ledger_dir or C.DEFAULT_LEDGER_DIR)
        d.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(d, 0o700)   # t265u: sensitive runtime directory stays 0700 on fresh deployments
        except OSError:
            pass
        self.dir, self.label = d, label
        self.holder = holder or C.HOLDER                    # t205u: one holder per account (each account also has its OWN ledger directory)
        self.H = C.PARTNER["id"] + ":" + self.holder
        self.account = account
        self.chain_addrs, self.asset_addrs = {}, {}   # t215u: chain addresses / asset addresses (public)
        self.personal = None          # t208u: this account's own personal wallet (public addresses only), set by the server per logged-in account
        self.chain = chain_reader                           # t205u: reads connected public wallets' real on-chain balances (None = not read)
        self.token = ApiToken(d / "token-paper.jsonl", market)
        if not self.token.state().defined:
            self.token.commit(self.token.plan_init())       # TOKEN_DEFINED ($5 start, 18 decimals, 100M max): same first-start rule as pbot-api serve
        self.svc = Service(self.token)
        self.P = dict(C.PARTNER)
        self.wallet = Wallet(d / "wallet-paper.jsonl")
        self.book = Book(d / "defi-paper.jsonl")
        self.venue = Venue(self.book, net or Net(), prices=venue_prices or self.token.market.prices, swap_fn=swap_fn)
        self.prices = prices or PriceBook(self.token.market)
        self.http = http                                    # optional fetch for Jupiter quotes (tests); default: live
        self.interop = interop or Interop(self.prices, ledger=Ledger(d / "interop-paper.jsonl"))
        if self.interop.ledger is None:
            self.interop.ledger = Ledger(d / "interop-paper.jsonl")
        self.lock = threading.RLock()

    # ---- helpers --------------------------------------------------------------------------------------------------------------------
    def _api(self, fn, *a, **k):
        try:
            return fn(*a, **k)
        except ApiError as e:
            raise SiteError(e.status, e.code, e.message, e.extra) from e
        except TokenError as e:
            raise SiteError(422, "REFUSED_OR_SOURCE_FAILURE", str(e)) from e

    def _venue(self, fn, *a, **k):
        try:
            return fn(*a, **k)
        except SourceError as e:
            raise SiteError(422, "SOURCE_FAILURE", f"{e.source}: {e.msg}") from e
        except (ValueError, KeyError) as e:
            raise SiteError(422, "REFUSED", str(e)) from e

    def _wallet(self, fn, *a, **k):
        try:
            return fn(*a, **k)
        except WalletError as e:
            raise SiteError(422, "INSUFFICIENT_BALANCE", str(e)) from e

    def _live(self, fn, *a, **k):
        from .live_actions import LiveActionError
        try:
            return fn(*a, **k)
        except LiveActionError as e:
            raise SiteError(e.status, e.code, e.message, e.extra) from e

    # ---- t233u: cross-chain (xStocks on every chain, USDC as the common denominator) ----------------------------------------------------
    @property
    def xchain(self):
        """This account's cross-chain paper actions (encreaze_app.xchain.XChain), created on first use."""
        if getattr(self, "_xchain", None) is None:
            from .xchain import XChain
            self._xchain = XChain(self)
        return self._xchain

    def _x(self, fn, *a, **k):
        """Run a cross-chain action; its refusals become plain SiteErrors (status, code, message)."""
        from .xchain import XError
        try:
            return fn(*a, **k)
        except XError as e:
            raise SiteError(e.status, e.code, e.message, e.extra) from e

    def xchain_swap(self, body: dict) -> dict:
        """Paper swap on any chain or across chains, always asset -> USDC -> asset at live prices."""
        return self._x(self.xchain.swap, body)

    def xchain_deposit(self, body: dict) -> dict:
        """Cross-chain deposit: any listed token is recorded as received on its chain and sold to USDC (paper)."""
        return self._x(self.xchain.deposit, body)

    def contract_deposit(self, body: dict) -> dict:
        """Contract deposit: any asset -> USDC -> protected farm / protected stake / $pBOT buy (paper)."""
        return self._x(self.xchain.contract_deposit, body)

    def xchain_positions(self) -> dict:
        """Positions held on a chain other than the asset's default chain, at live prices."""
        with self.lock:
            b = self.wallet.balances()
        return self._x(self.xchain.positions, b)

    def xchain_asset(self, sym) -> dict:
        """One asset or xStock: every chain it is on and its live price."""
        from .xchain import asset_view
        return self._x(asset_view, str(sym or ""), self.xchain)

    def pbot_price(self) -> dict:
        st = self.token.state()
        if not st.price_rule:
            return {"status": "SOURCE FAILED", "reason": "no $pBOT price rule in the site's token ledger"}
        return {"status": "ok", "usd": fmt(st.price_rule["price_usd"]), "source": "paper price rule: " + st.price_rule["label"] + " ($pBOT is not launched; not a market price)",
                "measured": False}

    def my_lots(self) -> list:
        return [l for l in self.token.state().open_lots() if l["holder"] == self.H]

    # ---- balances ---------------------------------------------------------------------------------------------------------------------
    def holdings(self, with_prices: bool = True, wallets: dict | None = None) -> dict:
        """t205u / t206u: this ACCOUNT's balance. A new account has empty ledgers and no wallets, so it starts at $0.00.
        It moves only with (1) deposits / withdrawals recorded in this account's own paper ledgers (receive, send, swaps, farm/stake), (2) the REAL on-chain
        balances of the public wallet addresses this account connected (read live from public chain APIs), and (3) live market prices (re-read every
        request, 60 s cache). No starting, demo or sample funds exist anywhere."""
        with self.lock:
            wb = self.wallet.balances()
            lots = self.my_lots()
            vst = self.venue.state()
        lot_units: dict = {}
        for l in lots:
            lot_units[l["asset"]] = lot_units.get(l["asset"], ZERO) + l["units"]
        chain_reads = self.chain.read_all(wallets) if (self.chain and wallets) else []
        oc_units: dict = {}
        oc_wrapped: dict = {}
        for rd in chain_reads:
            if rd["status"] != "ok":
                continue
            for h in rd["holdings"]:
                u = Decimal(h["units"])
                oc_units[h["symbol"]] = oc_units.get(h["symbol"], ZERO) + u
                if h.get("wrapped"):
                    oc_wrapped[h["symbol"]] = oc_wrapped.get(h["symbol"], ZERO) + u
        syms = [a["symbol"] for a in C.SUPPORTED]
        px = self.prices.spots([s for s in syms if s != C.PBOT]) if with_prices else {}
        px[C.PBOT] = self.pbot_price()
        rows, total, incomplete = [], ZERO, []
        assets_usd, lots_usd, onchain_usd = ZERO, ZERO, ZERO
        for a in C.SUPPORTED:
            s = a["symbol"]
            w, lu, oc = wb.get(s, ZERO), lot_units.get(s, ZERO), oc_units.get(s, ZERO)
            amt = w + lu + oc
            p = px.get(s) or {"status": "not loaded"}
            wrapped = oc_wrapped.get(s, ZERO)
            wp = p.get("solana_wrapped") or {}
            ok = p.get("status") == "ok"

            def val(units, is_wrapped=False):
                if is_wrapped and wp.get("status") == "ok":       # a wrapped token is valued at ITS OWN live price, not the native asset's
                    return units * Decimal(wp["usd"])
                return units * Decimal(p["usd"]) if ok else None
            if amt == 0:
                usd = ZERO if not a.get("category") else None
            else:
                parts = [val(w), val(lu), val(oc - wrapped), val(wrapped, True)]
                parts = [x for x, u in zip(parts, (w, lu, oc - wrapped, wrapped)) if u]
                if any(x is None for x in parts):
                    usd = None
                    incomplete.append({"symbol": s, "amount": fmt(amt), "reason": p.get("reason", "price not loaded")})
                else:
                    usd = sum(parts, ZERO)
            if usd is not None:
                total += usd
                assets_usd += (val(w) or ZERO) if w else ZERO
                lots_usd += (val(lu) or ZERO) if lu else ZERO
                onchain_usd += ((val(oc - wrapped) or ZERO) if oc - wrapped else ZERO) + ((val(wrapped, True) or ZERO) if wrapped else ZERO)
            rows.append({**{k: a.get(k) for k in ("symbol", "name", "kind", "mint", "decimals", "native_chain", "order", "group", "category", "mint_verified", "parent", "sub_order", "asset_category", "fiat", "currency_sign", "iso_numeric")},
                         "solana_wrapped": a.get("sol_wrapped"), "amount": fmt(amt), "wallet_units": fmt(w), "protected_lot_units": fmt(lu), "onchain_units": fmt(oc),
                         "balance_usd": None if usd is None else _q2(usd), "price": p})
        # t233u: positions on a chain other than the asset's default chain ('SYM@chain'), valued at live prices; unpriced ones are listed, not counted
        xc_rows, xc_usd = [], ZERO
        if any("@" in k and v for k, v in wb.items()):
            xp = self.xchain.positions(wb, px if with_prices else None) if with_prices else {"positions": [], "unpriced": []}
            xc_rows = xp["positions"]
            for r0 in xc_rows:
                if r0["usd"] is not None:
                    xc_usd += Decimal(r0["usd"])
            for m in xp["unpriced"]:
                incomplete.append({"symbol": m["key"], "amount": m["units"], "reason": m["reason"]})
        total += xc_usd
        farm_usd = ZERO
        positions = [p for p in vst["positions"].values() if p["status"] == "open"]
        for p in positions:
            farm_usd += p["principal_usdc"]
        total += farm_usd
        unavailable = [{"chain": rd["chain"], "address": rd["address"], "reason": rd["reason"]} for rd in chain_reads if rd["status"] != "ok"]
        return {"assets": rows, "total_usd": _q2(total), "denomination": denominate(total.quantize(Decimal("0.00000001"))).to_dict(),
                "breakdown": {"onchain_usd": _q2(onchain_usd), "wallet_usd": _q2(assets_usd), "token_engine_lots_usd": _q2(lots_usd), "farm_stake_principal_usd": _q2(farm_usd),
                              "cross_chain_positions_usd": _q2(xc_usd)},
                "cross_chain_positions": xc_rows,
                "onchain": [{"chain": rd["chain"], "address": rd["address"], "status": rd["status"], "at": rd["at"], "reason": rd.get("reason"),
                             "holdings": rd.get("holdings", [])} for rd in chain_reads],
                "onchain_unavailable": unavailable,
                "incomplete": incomplete, "complete": not incomplete and not unavailable, "account": self.account,
                "priced_at": max((q.get("at") or "" for q in px.values() if isinstance(q, dict)), default=None),
                "basis": "this account only: real on-chain balances of the public wallets this account connected (read live) + this account's own paper ledger "
                         "(deposits / withdrawals / swaps it recorded) + open $pBOT-engine lots + open protected farm/stake principal (USDC), all valued at live "
                         "prices. A new account starts at $0.00. Assets whose price failed and chains that could not be read are listed and NOT counted "
                         "(nothing is estimated)."}

    def set_personal(self, wallet: dict | None) -> None:
        """t228u: public addresses of this account's own BROWSER-created wallet (noncustodial.py). Never holds key material.
        {"status": "not_created"} = a logged-in account whose owner has not created a wallet yet: no receive address is shown (the owner's or the
        site's address is never shown in its place) until the owner creates one in their browser."""
        self.wallet_missing = bool(wallet and wallet.get("status") == "not_created")
        if self.wallet_missing:
            wallet = None
        self.personal = {k: wallet[k] for k in ("solana", "evm", "bitcoin") if wallet.get(k)} if wallet else None
        self.wallet.address = (self.personal or {}).get("solana") or (None if self.wallet_missing else C.RECEIVE_ADDRESS)
        # t215u: this account's own chain addresses and asset addresses (public, with derivation paths)
        self.chain_addrs = {c["chain"]: c for c in (wallet or {}).get("chain_addresses") or []}
        self.asset_addrs = {}
        for a in (wallet or {}).get("asset_addresses") or []:
            self.asset_addrs.setdefault(a["symbol"], []).append(a)

    def asset_route(self, sym: str) -> dict | None:
        """t215u: where this asset is received for THIS account: its own asset address on each chain it has one on, plus that chain's chain address.
        The primary route is the asset's native chain when derivable, else Solana (wrapped / SPL)."""
        rows = (getattr(self, "asset_addrs", None) or {}).get(sym)
        if not rows:
            return None
        routes = [{"chain": a["chain"], "chain_name": a["chain_name"], "asset_address": a["address"], "asset_path": a["path"],
                   "chain_address": (self.chain_addrs.get(a["chain"]) or {}).get("address"), "chain_path": (self.chain_addrs.get(a["chain"]) or {}).get("path"),
                   "note": a.get("note", ""), "onchain_check": a.get("onchain")} for a in rows]
        return {"primary": routes[0], "routes": routes,
                "rule": "send this asset ONLY to its asset address on the matching chain. Each chain has its own chain address and each asset its own asset "
                        "address (distinct derivation paths from the seed this account's owner created and keeps in their browser); no other account and no other chain shares them."}

    def sol_address(self) -> str | None:
        if getattr(self, "wallet_missing", False):
            return None
        return (self.personal or {}).get("solana") or C.RECEIVE_ADDRESS

    def own_address(self, chain: str | None) -> str | None:
        """This account's own generated address on a chain (Solana, the EVM chains, Bitcoin); None for chains it cannot derive (nothing invented)."""
        if not self.personal or not chain:
            return None
        if chain == AS.SOLANA:
            return self.personal.get("solana")
        fam = (CHAIN_BY_ID.get(chain) or {}).get("family")
        return self.personal.get("evm") if fam == "evm" else self.personal.get("bitcoin") if fam == "bitcoin" else None

    def receive_info(self, sym: str, wallets: dict | None = None) -> dict:
        """t215u: the base receive info, then (for an account with chain / asset addresses) the asset's OWN asset address becomes the receivable address
        and the chain address of that chain is shown beside it."""
        info = self._receive_info_base(sym, wallets)
        r = self.asset_route(info["symbol"]) if self.personal else None
        if r:
            p = r["primary"]
            info["main_wallet_address"] = info.get("address")
            info.update(address=p["asset_address"], network=p["chain_name"], asset_address=p["asset_address"], asset_path=p["asset_path"],
                        chain_address=p["chain_address"], chain_path=p["chain_path"], route=r, personal=True,
                        note=f"this account's own {info['symbol']} asset address on {p['chain_name']} ({p['note']}). Chain address for {p['chain_name']}: "
                             f"{p['chain_address']}. PAPER mode: deposits are recorded as paper entries; nothing is read or swept on-chain by ENCREAZE.")
        return info

    def _receive_info_base(self, sym: str, wallets: dict | None = None) -> dict:
        """Receive address per asset/chain. t208u: a logged-in account receives at ITS OWN personal addresses (Solana, EVM chains, Bitcoin) generated
        for it; without one (legacy single-app) the site's Solana address is used. No address is invented for any other chain.
        A logged-in user's connected wallet (public address) is shown for display on its chain."""
        s = norm_sym(sym)
        a = C.BY_SYMBOL[s]
        wallets = wallets or {}
        chain = a.get("native_chain")
        cw = (wallets.get(chain) or {}).get("address") if chain else None
        sol = self.sol_address()
        info = {"symbol": s, "native_chain": chain, "site_solana_address": sol, "personal": bool(self.personal)}
        if getattr(self, "wallet_missing", False):
            info.update(address=None, network=None, receivable_onchain=False, wallet_status="not_created",
                        note="Create your wallet in this browser first (Dashboard > Your wallet). ENCREAZE is noncustodial: you hold the keys, so this account "
                             "has no receive address until you create one. No other address is shown in its place.")
            return info
        if a.get("fiat"):   # t239u
            info.update(address=None, network=None, receivable_onchain=False,
                        note=f"{s} is a fiat currency (Fiat category): it has no blockchain, mint or wallet address, so it cannot be received on-chain. "
                             "Its price is the live Frankfurter base rate (USDDenomination / USD).")
            return info
        if a.get("category"):
            info.update(address=None, network=None, receivable_onchain=False,
                        note="Tokenized Stocks is a category: each tokenized stock is its own token (e.g. xStocks are SPL tokens on Solana, received at the Solana address); no single address applies")
        elif s == C.PBOT:
            info.update(address=sol, network="Solana", receivable_onchain=False,
                        note="$pBOT is not launched (no mint), so it cannot be received on-chain. In ENCREAZE it exists only as paper lots from buys/swaps.")
        elif chain == AS.SOLANA or a.get("mint"):
            sw = wallets.get(AS.SOLANA) or {}
            info.update(address=sol, network="Solana", receivable_onchain=a.get("mint_verified") is not False,
                        owner=("this account's own Solana address (created in the owner's browser; the owner holds the keys)" if self.personal
                               else "Christian Jones (owner's Solana address, pbot_token.config.OWNER_SOL_ADDRESS)"),
                        note=("native SOL is received directly at this address" if s == "SOL" else
                              f"SPL token: lands in this wallet's associated token account for mint {a.get('mint')}") +
                             (". WARNING: this mint was not found on Solana mainnet (unverified); do not send to it until it is confirmed" if a.get("mint_verified") is False else ""))
            if sw.get("address"):
                info["connected_wallet"] = {"chain": AS.SOLANA, "address": sw["address"], "note": "your connected Solana wallet (public address, display only)"}
        else:
            cname = CHAIN_BY_ID[chain]["name"] if chain in CHAIN_BY_ID else chain
            mine = self.own_address(chain)
            native = {"chain": chain, "address": mine or cw,
                      "note": (f"this account's own {cname} address (created in the owner's browser; the owner holds the keys)" if mine else
                               f"your connected {cname} wallet (public address)" if cw else f"no {cname} receive address on file (none is invented)")}
            if mine and cw:
                native["connected_wallet"] = cw
            info["native"] = native
            if mine:
                info.update(address=mine, network=cname, receivable_onchain=True, owner=f"this account's own personal {cname} address",
                            note=f"this account's own personal {cname} address (created in the owner's browser; the owner holds the keys). PAPER mode: "
                                 "deposits are recorded as paper entries; nothing is read or swept on-chain by ENCREAZE.")
                if a.get("sol_wrapped"):
                    info["solana_wrapped"] = {"address": sol, "mint": a["sol_wrapped"]["mint"], "note": f"the Solana-wrapped {a['sol_wrapped']['name']} is received at this account's personal Solana address"}
                info["locations"] = locations(s)
                return info
            if a.get("sol_wrapped"):
                w = a["sol_wrapped"]
                info.update(address=sol, network="Solana (wrapped " + s + " only)", receivable_onchain=True,
                            note=f"This Solana address receives ONLY the Solana-wrapped token {w['name']} (mint {w['mint']}). Native {s} on {cname} cannot be sent here: "
                                 + (f"use your connected {cname} wallet {cw}" if cw else f"no {cname} address is on file"))
            else:
                info.update(address=cw, network=cname if cw else None, receivable_onchain=bool(cw),
                            note=(f"your connected {cname} wallet (public address)" if cw else
                                  f"No receive address on file for {cname}. {s} has no verified Solana version{(' (' + a['sol_note'] + ')') if a.get('sol_note') else ''}, "
                                  "so the Solana address is not shown for it. Connect a wallet (public address) for this chain to display one."))
        info["locations"] = locations(s)
        return info

    # ---- wallet actions ---------------------------------------------------------------------------------------------------------------
    def record_receive(self, body: dict) -> dict:
        from . import live_actions as LA
        s = norm_sym(body.get("asset"))
        if is_fiat(s):
            raise SiteError(422, "NOT_RECEIVABLE", f"{s} is a fiat currency (Fiat category): it is listed and priced from Frankfurter, but it has no chain or wallet address, so it cannot be received")
        if s == C.PBOT:
            raise SiteError(422, "NOT_RECEIVABLE", "$pBOT has no mint: it cannot be received until the token is launched")
        units = dec(body.get("units"), "units") if body.get("units") not in (None, "") else None
        r = self.asset_route(s) if self.personal else None
        to = r["primary"]["asset_address"] if r else self.sol_address()
        chain = LA.chain_for_asset(s)
        if body.get("dry_run"):
            return {"recorded": False, "dry_run": True, "asset": s, "units": fmt(units) if units is not None else None,
                    "to_address": to, "chain": chain, "mode": C.MODE,
                    "next": "send the asset to this address, then confirm with the transaction signature or hash"}
        tx_hash = str(body.get("tx_hash") or body.get("signature") or body.get("hash") or "").strip()
        if not tx_hash and LA.is_mock() and units is not None:
            tx_hash = "mock-deposit-" + s + "-" + fmt(units)
        if not tx_hash:
            raise SiteError(400, "TX_HASH_REQUIRED", "paste the transaction signature or hash of the deposit; ENCREAZE credits only a confirmed on-chain transfer")
        if units is None:
            raise SiteError(400, "BAD_REQUEST", "'units' is required (a number > 0)")
        found = self._live(LA.lookup_deposit, chain=chain, address=to or "", tx_hash=tx_hash, asset=s)
        with self.lock:
            rec = self.wallet.receive(s, units, free_text(body.get("note"), 200, "note"), to_address=to,
                                      signature=found["signature"], explorer=found["explorer"], chain=chain)
            if LA.is_mock():
                LA.mock_credit(self.account or "local", s, units)
        return {"recorded": True, "event": rec["event"], "seq": rec["seq"], "asset": s, "units": fmt(units), "to_address": to,
                "onchain": True, "signature": found["signature"], "hash": found["hash"], "explorer": found["explorer"],
                "confirmed": True, "chain": chain, "mode": C.MODE}

    def send(self, body: dict) -> dict:
        s = norm_sym(body.get("asset"))
        if is_fiat(s):   # t239u: fiat is listed and priced, but has no chain or wallet, so it is not received or sent
            raise SiteError(422, "NOT_TRANSFERABLE", f"{s} is a fiat currency (Fiat category): it is listed and priced from Frankfurter, but it has no chain or wallet address, so it cannot be sent")
        if s == C.PBOT:
            raise SiteError(422, "NOT_TRANSFERABLE", "$pBOT exists only as paper lots in the token engine; the existing token rules have buy, sell and swap, not transfers")
        units = dec(body.get("units"), "units")
        to = str(body.get("to", "")).strip()
        a = C.BY_SYMBOL[s]
        if a.get("category"):
            raise SiteError(422, "CATEGORY", "Tokenized Stocks is a category, not a transferable asset")
        on_solana = a.get("native_chain") == AS.SOLANA or a.get("mint") or a.get("sol_wrapped")
        wrapped = a.get("sol_wrapped") if (a.get("native_chain") != AS.SOLANA and not a.get("mint")) else None
        if wrapped and not solana_address_ok(to):
            # t227u: the 15 wrapped-on-Solana assets: this send is for the Solana-wrapped token only. A native-chain address is refused with that reason;
            # no native-chain send is pretended.
            native_ok = bool(to) and check_address(a.get("native_chain"), to)[0]
            cname = (CHAIN_BY_ID.get(a.get("native_chain")) or {}).get("name") or a.get("native_chain")
            raise SiteError(400, "WRAPPED_ON_SOLANA_ONLY",
                            f"This send is for the Solana-wrapped {s} token ({wrapped['name']}, mint {wrapped['mint']}) on Solana, so the recipient must be a Solana address. "
                            + (f"That is a native {cname} address: " if native_ok else "")
                            + f"native {s} on {cname} is not sent from ENCREAZE. Nothing was recorded.",
                            {"wrapped_on_solana": True, "network": "Solana", "mint": wrapped["mint"], "native_chain": a.get("native_chain"), "native_address_given": native_ok})
        if on_solana:
            if not solana_address_ok(to):
                raise SiteError(400, "BAD_ADDRESS", "'to' must be a Solana address (base58, 32 bytes)")
        else:
            ok, why = check_address(a.get("native_chain"), to)
            if not ok:
                raise SiteError(400, "BAD_ADDRESS", f"'to' must be a {a.get('native_chain')} address ({why})")
        from . import live_actions as LA
        chain = "solana" if on_solana else LA.chain_for_asset(s)
        from_addr = LA.from_address_for(self, chain)
        memo = free_text(body.get("memo"), 120, "memo")
        with self.lock:
            self._wallet(self.wallet.require, s, units)
        fees = LA.fee_view(network_fee=None, network_fee_usd=None)
        confirm = LA.confirmation(action="send", asset=s, amount=fmt(units), destination=to, fees=fees, chain=chain, from_address=from_addr)
        preview = {"recorded": False, "dry_run": True, "asset": s, "units": fmt(units), "to_address": to, "sent": False, "mode": C.MODE,
                   "confirmation": confirm, "fees": fees, "chain": chain,
                   **({"network": "Solana", "token": f"Solana-wrapped {s} ({wrapped['name']}, mint {wrapped['mint']})"} if wrapped else {})}
        if body.get("dry_run"):
            if from_addr:
                built = self._live(LA.build_unsigned_transfer, chain=chain, asset=s, amount=fmt(units), from_address=from_addr, to_address=to, memo=memo)
                preview["simulation"] = built.get("simulation")
                preview["fees"] = LA.fee_view(network_fee=built.get("network_fee"), network_fee_usd=built.get("network_fee_usd"))
                preview["confirmation"]["fees"] = preview["fees"]
            return preview
        if body.get("intent_id") and body.get("signed_tx"):
            return self._submit_live(body, kind="send")
        if not from_addr and LA.is_mock():
            from_addr = self.sol_address() or "11111111111111111111111111111111"
        if not from_addr:
            raise SiteError(422, "WALLET_REQUIRED", "create or connect a wallet before sending; ENCREAZE never holds your keys")
        built = self._live(LA.build_unsigned_transfer, chain=chain, asset=s, amount=fmt(units), from_address=from_addr, to_address=to, memo=memo)
        intent = {
            "kind": "send", "account": self.account, "asset": s, "units": fmt(units), "to": to, "memo": memo, "chain": chain,
            "from_address": from_addr, "unsigned_tx_b64": built["unsigned_tx_b64"], "notional_usd": LA.notional_usd(self, s, units),
            "slippage_bps": 0,
        }
        iid = LA.store_intent(intent)
        awaiting = {"recorded": False, "status": "awaiting_signature", "intent_id": iid, "unsigned_tx_b64": built["unsigned_tx_b64"],
                    "unsigned_tx_encoding": built.get("unsigned_tx_encoding"), "tx_params": built.get("tx_params"),
                    "simulation": built.get("simulation"), "confirmation": LA.confirmation(
                        action="send", asset=s, amount=fmt(units), destination=to,
                        fees=LA.fee_view(network_fee=built.get("network_fee"), network_fee_usd=built.get("network_fee_usd")),
                        chain=chain, from_address=from_addr),
                    "expires_in_s": LA.INTENT_TTL_S, "mode": C.MODE, "sent": False, "signed": False}
        if LA.is_mock() and os.environ.get("ENCREAZE_TEST_WALLET") == "1":
            return self._submit_live({"intent_id": iid, "signed_tx": built["unsigned_tx_b64"]}, kind="send")
        return awaiting

    def swap(self, body: dict) -> dict:
        """source = 'wallet:SYM' or 'lot:<id>'. Wallet SOL/USDC -> pBOT is a $pBOT buy (token rules); a lot -> anything is the token engine's swap
        (principal protection settlement rules); wallet X -> Y (no pBOT) is a paper swap at a real Jupiter quote."""
        if body.get("from_chain") or body.get("to_chain") or body.get("from_asset"):     # t233u: chain-aware swap (same chain or cross-chain via USDC)
            return self.xchain_swap(body)
        src = str(body.get("source", "")).strip()
        to = norm_sym(body.get("to"))
        dry = bool(body.get("dry_run"))
        backing = body.get("backing") or None
        if backing:
            validate_backing(body.get("to") or body.get("source"), backing)
        if src.startswith("lot:"):
            raise SiteError(422, "TOKEN_NOT_LAUNCHED", "$pBOT is not launched, so protected lots cannot be swapped on-chain yet")
        if not src.startswith("wallet:"):
            raise SiteError(400, "BAD_REQUEST", "'source' must be 'wallet:<SYMBOL>' or 'lot:<lot id>'")
        s = norm_sym(src[7:])
        units = dec(body.get("units"), "units")
        if is_fiat(s) or is_fiat(to):   # t239u
            raise SiteError(422, "NOT_SWAPPABLE", "fiat currencies (Fiat category) are listed and priced from Frankfurter, but they are not wallet or swap assets")
        if s == to:
            raise SiteError(400, "BAD_REQUEST", "choose two different assets")
        if to == C.PBOT or s == C.PBOT:
            raise SiteError(422, "TOKEN_NOT_LAUNCHED", "$pBOT is not launched (no mint), so it cannot be bought or sold on-chain")
        from . import live_actions as LA
        if body.get("intent_id") and body.get("signed_tx"):
            return self._submit_live(body, kind="swap")
        with self.lock:
            self._wallet(self.wallet.require, s, units)
        if not dry and not body.get("quote_id") and not body.get("intent_id"):
            self._x(self.xchain._take, (), None)
        q = self._quote(s, to, units)
        if q.get("status") != "quoted":
            raise SiteError(422, "NOT_QUOTED", f"no real quote for {s} -> {to}: {q.get('reason')}; nothing sent", {"quote": q})
        out_units = Decimal(q["out_units"])
        params = ("swap-regular", s, to, fmt(units))
        from .xchain import regular_checks, QUOTE_TTL_S
        ck = regular_checks(self.xchain, s, to, q)
        chain = "solana"
        from_addr = LA.from_address_for(self, chain)
        slippage = int(body.get("slippage_bps") or LA.DEFAULT_SLIPPAGE_BPS)
        fees = self.xchain.fees(ck, False)
        if dry:
            return {"recorded": False, "dry_run": True, "in_asset": s, "in_units": fmt(units), "out_asset": to, "out_units": fmt(out_units), "quote": q, "mode": C.MODE,
                    "path": "live wallet swap at a real Jupiter quote", "route": ck["route"], "checks": ck, "fees": fees,
                    "quote_id": self.xchain._remember(params, q), "expires_in_s": QUOTE_TTL_S, "slippage_bps": slippage,
                    "confirmation": LA.confirmation(action="swap", asset=s, amount=fmt(units), destination=to, fees=fees if isinstance(fees, dict) else LA.fee_view(network_fee=None, network_fee_usd=None),
                                                    chain=chain, from_address=from_addr, extra={"out_asset": to, "out_units": fmt(out_units), "slippage_bps": slippage})}
        if body.get("quote_id"):
            shown = self._x(self.xchain._take, params, body.get("quote_id"))
            self._x(self.xchain._drift, shown, q, "out_units")
        if not from_addr and LA.is_mock():
            from_addr = self.sol_address() or "11111111111111111111111111111111"
        if not from_addr:
            raise SiteError(422, "WALLET_REQUIRED", "create or connect a wallet before swapping; ENCREAZE never holds your keys")
        built = self._live(LA.build_unsigned_swap, chain=chain, input_asset=s, output_asset=to, amount=fmt(units), from_address=from_addr, slippage_bps=slippage)
        intent = {"kind": "swap", "account": self.account, "asset": s, "input_asset": s, "output_asset": to, "units": fmt(units),
                  "out_units": fmt(out_units), "chain": chain, "from_address": from_addr, "unsigned_tx_b64": built["unsigned_tx_b64"],
                  "quote": q, "notional_usd": LA.notional_usd(self, s, units), "slippage_bps": slippage}
        iid = LA.store_intent(intent)
        awaiting = {"recorded": False, "status": "awaiting_signature", "intent_id": iid, "unsigned_tx_b64": built["unsigned_tx_b64"],
                    "simulation": built.get("simulation"), "quote": q, "in_asset": s, "in_units": fmt(units), "out_asset": to, "out_units": fmt(out_units),
                    "confirmation": LA.confirmation(action="swap", asset=s, amount=fmt(units), destination=from_addr or "",
                                                    fees=LA.fee_view(network_fee=built.get("network_fee"), network_fee_usd=built.get("network_fee_usd")),
                                                    chain=chain, from_address=from_addr, extra={"out_asset": to, "out_units": fmt(out_units), "slippage_bps": slippage}),
                    "expires_in_s": LA.INTENT_TTL_S, "mode": C.MODE, "sent": False}
        if LA.is_mock() and os.environ.get("ENCREAZE_TEST_WALLET") == "1":
            return self._submit_live({"intent_id": iid, "signed_tx": built["unsigned_tx_b64"]}, kind="swap")
        return awaiting

    def _submit_live(self, body: dict, kind: str) -> dict:
        from . import live_actions as LA
        intent = self._live(LA.take_intent, str(body.get("intent_id") or ""), self.account)
        if intent.get("kind") != kind:
            raise SiteError(409, "INTENT_MISMATCH", "this confirmation is for a different action")
        chain = intent["chain"]
        if not LA.is_mock():
            self._live(LA.require_armed, chain)
        broadcast = self._live(LA.broadcast_signed, chain=chain, signed_tx=str(body.get("signed_tx") or ""), intent=intent,
                               actor=self.account or "owner")
        with self.lock:
            if kind == "send":
                rec = self._wallet(self.wallet.send, intent["asset"], Decimal(intent["units"]), intent["to"], intent.get("memo") or "",
                                   signature=broadcast["signature"], explorer=broadcast["explorer"], chain=chain)
                if LA.is_mock():
                    LA.mock_debit(self.account or "local", intent["asset"], Decimal(intent["units"]))
                return {"recorded": True, "event": rec["event"], "seq": rec["seq"], "asset": intent["asset"], "units": intent["units"],
                        "to_address": intent["to"],                     "sent": True, "signed": True, "onchain": True, "signature": broadcast["signature"],
                        "hash": broadcast["hash"], "explorer": broadcast["explorer"], "confirmed": broadcast.get("confirmed"),
                        "confirmation": broadcast.get("confirmation"), "chain": chain, "mode": C.MODE,
                        "network": "Solana" if chain == "solana" else chain,
                        **({"token": f"Solana-wrapped {intent['asset']}", "wrapped_note": f"live send of the Solana-wrapped {intent['asset']} token on Solana"} if chain == "solana" and (C.BY_SYMBOL.get(intent["asset"]) or {}).get("sol_wrapped") else {})}
            rec = self._wallet(self.wallet.swap, intent["input_asset"], Decimal(intent["units"]), intent["output_asset"],
                               Decimal(intent["out_units"]), intent.get("quote") or {},
                               signature=broadcast["signature"], explorer=broadcast["explorer"], chain=chain)
            if LA.is_mock():
                LA.mock_debit(self.account or "local", intent["input_asset"], Decimal(intent["units"]))
                LA.mock_credit(self.account or "local", intent["output_asset"], Decimal(intent["out_units"]))
            return {"recorded": True, "event": rec["event"], "seq": rec["seq"], "in_asset": intent["input_asset"], "in_units": intent["units"],
                    "out_asset": intent["output_asset"], "out_units": intent["out_units"], "quote": intent.get("quote"),
                    "sent": True, "signed": True, "onchain": True, "signature": broadcast["signature"], "hash": broadcast["hash"],
                    "explorer": broadcast["explorer"], "confirmed": broadcast.get("confirmed"), "chain": chain, "mode": C.MODE,
                    "path": "live wallet swap signed in the browser wallet",
                    "fees": {"network_fee": "unavailable", "network_fee_usd": "unavailable", "sponsored": False, "paper_fee_charged_usd": "0.00"}}

    def _quote(self, s: str, to: str, units: Decimal) -> dict:
        """Real quote only: the existing Jupiter path for the token registry, else Jupiter by Solana mint (native or verified wrapped). Cross-chain: not quoted."""
        if s in C.TC.SOLANA_TOKENS and to in C.TC.SOLANA_TOKENS:
            try:
                return self.token.market.quote(s, to, units)
            except Exception as e:  # noqa: BLE001
                return {"status": "not quoted", "reason": f"live quote source failed ({type(e).__name__})"}   # t231u: no upstream text to the browser
        def mint(x):
            a = C.BY_SYMBOL[x]
            return (a.get("mint"), a.get("decimals")) if a.get("mint") else ((a["sol_wrapped"]["mint"], a["sol_wrapped"]["decimals"]) if a.get("sol_wrapped") else (None, None))
        (im, idec), (om, odec) = mint(s), mint(to)
        if not im or not om or idec is None or odec is None:
            return {"status": "not quoted", "reason": f"no Solana route between {s} and {to} (cross-chain swaps are routed by InstilledInteroperability as paper records; no bridge is connected)"}
        import urllib.parse
        from .prices import http_json
        raw = int(units * (Decimal(10) ** idec))
        url = C.TC.JUPITER_QUOTE + "?" + urllib.parse.urlencode({"inputMint": im, "outputMint": om, "amount": raw, "slippageBps": 50})
        try:
            d = (self.http or http_json)(url)
        except Exception as e:  # noqa: BLE001
            return {"status": "not quoted", "reason": f"Jupiter quote failed ({type(e).__name__})"}            # t231u: no upstream text to the browser
        if not d.get("outAmount"):
            return {"status": "not quoted", "reason": "Jupiter returned no route"}
        out = Decimal(d["outAmount"]) / (Decimal(10) ** odec)
        return {"status": "quoted", "source": "Jupiter quote API (lite-api.jup.ag/swap/v1/quote), live", "in": s, "out": to, "in_units": fmt(units), "out_units": fmt(out),
                "price_impact_pct": d.get("priceImpactPct"), "route": [r.get("swapInfo", {}).get("label") for r in d.get("routePlan", [])]}

    # ---- farm / stake (protected, pbot-optimizer DeFi venue) ------------------------------------------------------------------------
    def farm_positions(self) -> dict:
        with self.lock:
            st = self.venue.state()
        rows = []
        for p in st["positions"].values():
            r = {"id": p["id"], "product": p["product"], "status": p["status"], "approved": p["approved"], "opened": p["opened"], "deposit": f"{p['amount_in']} {p['asset_in']}",
                 "stored_as": p["stored_as"], "principal_usdc": fmt(p["principal_usdc"]), "backing_token": p["token"], "backing_units": fmt(p["units"]),
                 "baseline_price_usd": fmt(p["baseline"]), "interest_allocated_usd": fmt(p["interest_total_usd"])}
            if p["status"] == "open":
                q = self.prices.spot(p["token"])
                r["backing_price_now"] = q
                if q.get("status") == "ok":
                    r["backing_value_now_usd"] = _q2(p["units"] * Decimal(q["usd"]))
            rows.append(r)
        res = st["reserves"]
        return {"positions": rows, "farm_reserves": {"interest_in_usd": fmt(res["in_usd"]), "topups_paid_usd": fmt(res["topup_usd"]), "available_usd": fmt(res["available_usd"])},
                "split": {"farm": f"{SHARE_FARMER_BPS // 100}% farmer as $pBOT / {SHARE_ADDRESS_BPS // 100}% owner USDC address / {SHARE_RESERVES_BPS // 100}% principal protection reserves",
                          "stake": f"{SHARE_FARMER_BPS // 100}% staker as $USDC / {SHARE_ADDRESS_BPS // 100}% owner USDC address / {SHARE_RESERVES_BPS // 100}% principal protection reserves"},
                "stored_as": "pr_$USDC($USYC, USDDenomination) || pr_$USDC($USDY, USDDenomination)", "mode": C.MODE}

    def farm_deposit(self, kind: str, body: dict) -> dict:
        if kind not in ("farm", "stake"):
            raise SiteError(404, "NOT_FOUND", "kind must be farm or stake")
        s = norm_sym(body.get("asset"))
        if is_fiat(s):   # t239u
            raise SiteError(422, "NOT_ACCEPTED", f"{s} is a fiat currency (Fiat category): it cannot be deposited to the farm or stake")
        if s == C.PBOT:
            raise SiteError(422, "NOT_ACCEPTED", "$pBOT cannot be deposited: it is not launched (no mint, no swap route)")
        units = dec(body.get("units"), "units")
        backing = body.get("backing") or None
        with self.lock:
            self._wallet(self.wallet.require, s, units)
            plan = self._venue(self.venue.plan_deposit, kind, s, units, "solana", backing)
            f, d = plan["fields"], plan["decision"]
            out = {"product": kind, "asset_in": s, "amount_in": fmt(units), "usdc_principal": f["usdc_principal"], "stored_as": f["stored_as"], "denomination": f["denomination"],
                   "backing_token": f["backing_token"], "backing_units": f["backing_units"], "backing_price_usd": f["backing_price_usd"], "backing_price_source": f["backing_price_source"],
                   "backing_rule": f["backing_rule"], "swap": f["swap"], "guardrails": {"ok": d.ok, "needs_approval": d.needs_approval, "reasons": list(d.reasons)}, "mode": C.MODE}
            if not d.ok:
                raise SiteError(422, "GUARDRAILS_REFUSED", "; ".join(d.reasons), {"plan": out})
            if body.get("dry_run"):
                return {"recorded": False, "dry_run": True, **out, "live": False,
                        "reason": "protected farm / stake is not deployed on-chain; execution stays gated until the owner launches the program"}
            raise SiteError(422, "NOT_DEPLOYED", "protected farm / stake is not deployed on-chain. Preview is available; execution needs an explicit operator launch.")

    def farm_withdraw(self, body: dict) -> dict:
        pid = str(body.get("id", ""))
        with self.lock:
            plan = self._venue(self.venue.plan_withdraw, pid)
            view = {"id": pid, "product": plan["product"], "principal_usdc": fmt(plan["principal_usdc"]), "backing_value_usd": fmt(plan["backing_value_usd"]),
                    "reserve_topup_usd": fmt(plan["reserve_topup_usd"]), "shortfall_usd": fmt(plan["shortfall_usd"]), "returned_usdc": fmt(plan["returned_usdc"]),
                    "pending_interest_usd": fmt(plan["pending_interest"]["interest_usd"]), "mode": C.MODE}
            if body.get("dry_run"):
                return {"recorded": False, "dry_run": True, **view}
            raise SiteError(422, "NOT_DEPLOYED", "protected farm / stake is not deployed on-chain, so a withdrawal cannot settle")

    def farm_accrue(self, body: dict) -> dict:
        pid = str(body.get("id", ""))
        with self.lock:
            plan = self._venue(self.venue.plan_interest, pid)
            view = {"id": pid, "interest_usd": fmt(plan["interest_usd"]), "basis": plan["basis"], "source": plan["source"],
                    "allocation": json.loads(json.dumps(plan["allocation"], default=str)) if plan["allocation"] else None, "mode": C.MODE}
            if body.get("dry_run") or plan["interest_usd"] <= 0:
                return {"recorded": False, "dry_run": bool(body.get("dry_run")), **view, **({"note": "no measured growth since the last accrual: nothing to record"} if plan["interest_usd"] <= 0 else {})}
            rec = self._venue(self.venue.record_interest, plan)        # t231u: same
        return {"recorded": True, "seq": rec.get("seq"), **view}

    def farm_approve(self, body: dict) -> dict:
        pid = str(body.get("id", ""))
        with self.lock:
            rec = self._venue(self.book.approve, pid)
        return {"recorded": True, "seq": rec["seq"], "id": pid, "note": rec["note"]}

    # ---- principal protection / token / optimizer (pbot-api Service, site ledger) ----------------------------------------------------
    def token_info(self) -> dict:
        info = self._api(self.svc.token_info, self.P)
        info["your_lots"] = self._api(self.svc.token_holder, self.P, self.holder)["lots"]
        info["price"] = self.pbot_price()
        info["mode"] = C.MODE
        info["launched"] = False
        info["live_note"] = "$pBOT is not launched; buy/sell/swap stay unavailable until an explicit operator launch"
        return info

    def protection(self) -> dict:
        return self._api(self.svc.prot_status, self.P, self.holder)

    def backings(self) -> dict:
        return self._api(self.svc.prot_backings, self.P)

    def protection_enable(self, body: dict) -> dict:
        pay = str(body.get("pay_asset") or "USDC").upper().lstrip("$")
        if pay not in C.TC.PROTECTION_PAY_ASSETS:
            raise SiteError(400, "BAD_REQUEST", f"pay_asset must be one of {list(C.TC.PROTECTION_PAY_ASSETS)}")
        req = {"holder": self.holder, "pay_asset": pay}
        if body.get("backing"):
            validate_backing(pay, body["backing"])
            req["backing"] = body["backing"]
        with self.lock:
            pre = self._api(self.svc.prot_enable, self.P, {**req, "dry_run": True})
            self._wallet(self.wallet.require, pay, Decimal(pre["pay_amount"]))
            if body.get("dry_run"):
                return {**pre, "live": False, "reason": "principal protection program is not deployed; enabling it on-chain needs an explicit operator launch"}
            raise SiteError(422, "NOT_DEPLOYED", "principal protection is not deployed on-chain. The $20 fee cannot be collected until the program is launched.")

    def lot_interest(self, body: dict) -> dict:
        req = {"lot": str(body.get("lot", "")), "dry_run": bool(body.get("dry_run"))}
        with self.lock:
            return self._api(self.svc.prot_interest, self.P, req)

    def optimizer(self) -> dict:
        return self._api(self.svc.opt_status, self.P, self.holder)

    def optimizer_deposit(self, body: dict) -> dict:
        s = norm_sym(body.get("asset"))
        if is_fiat(s):   # t239u
            raise SiteError(422, "NOT_ACCEPTED", f"{s} is a fiat currency (Fiat category): it cannot be deposited to the optimizer")
        units = dec(body.get("units"), "units")
        with self.lock:
            self._wallet(self.wallet.require, s, units)
            req = {"holder": self.holder, "asset": s, "amount": str(units), "principal_protection": bool(body.get("principal_protection", True)), "dry_run": bool(body.get("dry_run"))}
            if body.get("dry_run"):
                res = self._api(self.svc.opt_deposit, self.P, {**req, "dry_run": True})
                return {**res, "live": False, "reason": "$pBOT is not launched"}
            raise SiteError(422, "TOKEN_NOT_LAUNCHED", "$pBOT is not launched, so optimizer deposits cannot settle on-chain")

    def optimizer_use(self, body: dict) -> dict:
        req = {"holder": self.holder, "purpose": body.get("purpose"), "allocations": body.get("allocations"), "dry_run": bool(body.get("dry_run"))}
        with self.lock:
            return self._api(self.svc.opt_use, self.P, req)

    def reserves(self) -> dict:
        r = self._api(self.svc.reserves, self.P)
        f = self.farm_positions()["farm_reserves"]
        return {"token_engine_reserves": r["reserves"], "farm_stake_reserves": f, "purposes": r["purposes"], "stored_as": r["stored_as"],
                "interest_rules": [
                    {"what": "storage-model interest on protected lots", "split": "25% owner's Solana $SOL address / 25% Solana $USDC address / 50% principal protection reserves",
                     "source": "pbot-api POST /v1/protection/interest (asset_storage split, unchanged)"},
                    {"what": "reserve interest", "split": "25% / 25% / 50% (the 50% stays in the reserves)", "source": "pbot-api POST /v1/reserves/interest (t186u)"},
                    {"what": "protected farm interest", "split": self.farm_positions()["split"]["farm"], "source": "pbot-optimizer protected Farm"},
                    {"what": "protected stake interest", "split": self.farm_positions()["split"]["stake"], "source": "pbot-optimizer protected Stake"},
                    {"what": "optimizer winnings", "split": "25% $SOL to the owner's Solana address / 50% to $pBOT holders as $pBOT / 25% $USDC to the trading desk",
                     "source": "pbot-api POST /v1/optimizer/allocate-winnings"}],
                "assist": ["covers a fall in a backing asset's price (protect-backing / loss settlement)", "additional swap liquidity (POST /v1/reserves/swap-liquidity, capped per partner credential)"],
                "addresses": {"owner_sol": C.RECEIVE_ADDRESS, "desk_usdc": C.DESK_USDC_ADDRESS}, "mode": C.MODE}

    # ---- asset detail ---------------------------------------------------------------------------------------------------------------
    def asset_detail(self, sym: str, wallets: dict | None = None) -> dict:
        s = norm_sym(sym)
        h = self.holdings(wallets=wallets)
        row = next(r for r in h["assets"] if r["symbol"] == s)
        a = C.BY_SYMBOL[s]
        if s == C.PBOT:
            pts = []
            for e in self.token.ledger.records():
                if e.get("event") == "TOKEN_DEFINED":
                    pts.append([e["ts"], e["starting_price_usd"]])
                elif e.get("event") == "PRICE_RULE_SET":
                    pts.append([e["ts"], e["price_usd"]])
            graph = {"status": "ok", "kind": "paper price rule history (site token ledger)", "points_iso": pts,
                     "source": "site token ledger: TOKEN_DEFINED / PRICE_RULE_SET events ($pBOT is not launched: no market price history)"}
            extra = {"max_supply": "100,000,000", "decimals": C.TC.DECIMALS, "start_price_usd": fmt(C.TC.STARTING_PRICE_USD), "launched": False,
                     "circulating_site_ledger": self.token.summary()["circulating_pbot"]}
        elif a.get("category"):
            graph = {"status": "category", "reason": "Tokenized Stocks is a category: no single price history. Each stock below is its own supported asset."}
            extra = {"what": "a category the owner named (t198u), not one ticker", "individual_stocks": len(C.STOCK_SYMBOLS),
                     "selection": "live-verified (t205u): Jupiter verified xStocks + Jupiter quote + Kraken xUSD market"}
        else:
            graph = self.prices.history(s)
            extra = {k: a[k] for k in ("native_chain", "mint", "decimals", "ethereum", "price_source_note", "verification", "resolution", "sol_note") if a.get(k) is not None}
            if a.get("cg"):
                extra["coingecko_id"] = a["cg"]
            if a.get("sol_wrapped"):
                extra["solana_wrapped"] = f"{a['sol_wrapped']['name']} · mint {a['sol_wrapped']['mint']} · {a['sol_wrapped']['decimals']} decimals"
        stats = {}
        if graph.get("status") == "ok" and graph.get("points"):
            vals = [Decimal(p[1]) for p in graph["points"]]
            stats = {"first": fmt(vals[0]), "last": fmt(vals[-1]), "high": fmt(max(vals)), "low": fmt(min(vals)),
                     "change_pct": fmt(((vals[-1] - vals[0]) / vals[0] * 100).quantize(Decimal("0.01"))) if vals[0] else None, "points": len(vals)}
        events = []
        for e in self.wallet.records():
            if s in (e.get("asset"), e.get("in_asset"), e.get("out_asset")):
                events.append({k: e.get(k) for k in ("seq", "ts", "event", "asset", "units", "in_asset", "in_units", "out_asset", "out_units", "to_address", "reason")})
        lots = [{"lot": l["id"], "units": fmt(l["units"]), "principal_usd": fmt(l["principal_usd"]), "backing": l["backing"]["token"] if l["backing"] else None, "origin": l["origin"]}
                for l in self.my_lots() if l["asset"] == s]
        extra["asset_category"] = a.get("asset_category")   # t239u: Cryptocurrencies / Stocks / Fiat
        if a.get("fiat"):
            extra.update(base_rate_rule=C.FIAT.BASE_RATE_RULE, currency_sign=a.get("currency_sign"), iso_numeric=a.get("iso_numeric"),
                         principal_protection="default: quotable with the existing principal protection rules at the live base rate (POST /api/interop/protection-quote)",
                         luck_score="score only (never blocks)")
        out = {"asset": row, "graph": graph, "graph_stats": stats, "stats": extra, "receive": self.receive_info(s, wallets), "wallet_events": events[-25:], "protected_lots": lots,
               "principal_protection": {"enabled_by_default": True, "default_backing": C.choose_non_self_backing(s), "self_backing_forbidden": True},
               "luck_mode": "score", "encryption_at_rest": "AES-256-GCM", "mode": C.MODE}
        if a.get("category"):
            out["stocks"] = [{"sub_order": r["sub_order"], "symbol": r["symbol"], "name": r["name"], "mint": r["mint"], "amount": r["amount"], "balance_usd": r["balance_usd"],
                              "price": {k: r["price"].get(k) for k in ("status", "usd", "source", "reason")}} for r in h["assets"] if r.get("parent") == C.STOCKS]
        return out

    # ---- InstilledInteroperability (paper) ---------------------------------------------------------------------------------------------
    def interop_route(self, body: dict, user_wallets: dict | None = None) -> dict:
        with self.lock:
            try:
                own = {c["id"]: self.own_address(c["id"]) for c in CHAIN_BY_ID.values()} if self.personal else None
                return self.interop.route(body, user_wallets, own={k: v for k, v in (own or {}).items() if v})
            except KeyError as e:
                raise SiteError(400, "BAD_REQUEST", str(e).strip("'\"")) from e
            except ValueError as e:
                raise SiteError(400, "BAD_REQUEST", str(e)) from e
            except RuntimeError as e:
                raise SiteError(422, "SOURCE_FAILURE", str(e)) from e

    def interop_protection(self, body: dict) -> dict:
        asset = body.get("asset")
        chosen_backing = validate_backing(asset, body.get("backing"))
        try:
            q = self.interop.protection_quote(asset, body.get("units"))
            if isinstance(q, dict):
                q["backing_asset"] = chosen_backing
                q["self_backing_forbidden"] = True
                q["principal_protection"] = True
                q["luck_mode"] = "score"
                q["encryption_at_rest"] = "AES-256-GCM"
                if asset:
                    sym = norm_sym(asset)
                    q["stored_as"] = "pr_$" + sym + "($" + chosen_backing + ", USDDenomination)"
            return q
        except KeyError as e:
            raise SiteError(400, "BAD_REQUEST", str(e).strip("'\"")) from e
        except (ValueError, ArithmeticError) as e:
            raise SiteError(400, "BAD_REQUEST", "units must be a number > 0") from e

    # ---- overview / ecosystem ---------------------------------------------------------------------------------------------------------
    def overview(self, wallets: dict | None = None) -> dict:
        h = self.holdings(wallets=wallets)
        return {"site": C.SITE, "headline": C.HEADLINE, "llc": C.LLC, "mode": C.MODE, "label": self.label, "holder": self.holder, "account": self.account,
                "receive_address": self.sol_address(), "personal_wallet": self.personal,
                "balance": {"total_usd": h["total_usd"], "denomination": h["denomination"], "breakdown": h["breakdown"], "incomplete": h["incomplete"], "complete": h["complete"],
                            "basis": h["basis"], "onchain": h["onchain"], "onchain_unavailable": h["onchain_unavailable"], "priced_at": h["priced_at"]},
                "assets": h["assets"], "categories": categories_view(h["assets"]), "lots": [{"lot": l["id"], "asset": l["asset"], "units": fmt(l["units"])} for l in self.my_lots()],
                "wallet_assets": C.WALLET_ASSETS, "pay_assets": list(C.TC.PAY_ASSETS), "backings": list(C.AC.BACKINGS), "venues": {k: v for k, v in C.AC.VENUES.items()},
                "purposes": list(C.AC.PURPOSES), "backing_assets": list(C.BACKING_ASSETS), "self_backing_forbidden": True,
                "principal_protection_default": True, "luck_mode": "score", "encryption_at_rest": "AES-256-GCM",
                "owner_email": C.OWNER_EMAIL, "ledgers": self.verify()}

    def verify(self) -> dict:
        return {"wallet": {"file": self.wallet.ledger.path.name, "records": len(self.wallet.records()), "chain_ok": self.wallet.ledger.verify_chain()},
                "token": {"file": self.token.ledger.path.name, "records": len(self.token.ledger.records()), "chain_ok": self.token.ledger.verify_chain()},
                "defi": {"file": self.book.ledger.path.name, "records": len(self.book.events()), "chain_ok": self.book.ledger.verify_chain()},
                "interop": {"file": self.interop.ledger.path.name, "records": len(self.interop.ledger.records()), "chain_ok": self.interop.ledger.verify_chain()}}

    def activity(self, limit: int = 30) -> list:
        rows = []
        for name, recs in (("wallet", self.wallet.records()), ("token", self.token.ledger.records()), ("defi", self.book.events()), ("interop", self.interop.records())):
            for e in recs:
                summ = {k: e.get(k) for k in ("asset", "units", "in_asset", "in_units", "out_asset", "out_units", "to_address", "pay_asset", "pay_amount", "lot", "from_lot", "to_lot",
                                              "to_asset", "product", "usdc_principal", "fee_usd", "target", "reason", "chain", "decision", "usdc_out") if e.get(k) not in (None, "")}
                rows.append({"ledger": name, "seq": e.get("seq"), "ts": e.get("ts"), "event": e.get("event"), "summary": summ})
        rows.sort(key=lambda r: r["ts"] or "", reverse=True)
        return rows[:limit]

    def endpoints(self) -> list:
        return [{"method": m, "path": p, "scope": sc or "none"} for m, p, sc, _, _ in api_routes(self.svc)]


def existing_ledgers() -> list:
    """Read-only look at the existing projects' paper ledgers (record count + hash-chain check). Never writes or creates a file."""
    import hashlib
    out = []
    for name, path, kind in C.EXISTING_LEDGERS:
        row = {"name": name, "file": path.name}
        if not path.exists():
            row.update(records=0, chain_ok=True, note="no file yet (empty)")
        elif kind == "pbot":
            prev, ok, n = "GENESIS", True, 0
            for line in path.read_text().splitlines():
                if not line.strip():
                    continue
                n += 1
                if json.loads(line).get("prev") != prev:
                    ok = False
                prev = hashlib.sha256(line.encode()).hexdigest()
            row.update(records=n, chain_ok=ok)
        else:
            from asset_storage.ledger import Ledger as SL
            v = SL(path).verify()
            row.update(records=v.get("events", v.get("count")), chain_ok=bool(v.get("ok")), detail=v)
        out.append(row)
    return out
