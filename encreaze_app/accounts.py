"""t205u: per-account apps. Every account (auth id, 16 hex chars) gets its OWN Encreaze over its OWN ledger directory
<ledger root>/accounts/<id>/ (wallet, token, defi, interop ledgers) and its own holder id, so one account can never read or change another account's
balance, holdings, activity, farm/stake positions or paper records. Connected wallets are stored per account in the accounts file (auth.py).
Live price feeds and the on-chain reader are shared (they are market data, not account data). A new account's directory is empty: its balance is $0.00
(t206u). Nothing is credited, seeded or copied from the legacy shared ledger (ledger/*.jsonl), which no account uses."""
from __future__ import annotations

import re
import threading
from pathlib import Path

from . import config as C
from .core import Encreaze
from .onchain import ChainReader
from .prices import PriceBook

ID_RE = re.compile(r"^[0-9a-f]{16}$")


class AccountApps:
    def __init__(self, root=None, market=None, prices=None, net=None, venue_prices=None, chain_reader=None, http=None, swap_fn=None, label=None):
        from pbot_api.market import ApiMarket
        from pbot.defi.net import Net
        self.root = Path(root or C.DEFAULT_LEDGER_DIR) / "accounts"
        self.root.mkdir(parents=True, exist_ok=True)
        import os
        os.chmod(self.root, 0o700)                      # t207u: account ledgers readable by the server user only
        os.chmod(self.root.parent, 0o700)             # t265u: the ledger root itself stays 0700 on fresh deployments
        self.market = market or ApiMarket()
        self.prices = prices or PriceBook(self.market)
        self.net = net or Net()
        self.venue_prices = venue_prices
        self.chain = chain_reader if chain_reader is not None else ChainReader()
        self.http, self.swap_fn, self.label = http, swap_fn, label
        self._apps: dict = {}
        self._lock = threading.Lock()

    def for_account(self, account_id: str) -> Encreaze:
        if not isinstance(account_id, str) or not ID_RE.match(account_id):
            raise ValueError("bad account id")
        with self._lock:
            a = self._apps.get(account_id)
            if a is None:
                d = self.root / account_id
                d.mkdir(mode=0o700, exist_ok=True)
                a = Encreaze(d, market=self.market, prices=self.prices, net=self.net, venue_prices=self.venue_prices or self.market.prices,
                             swap_fn=self.swap_fn, http=self.http, label=self.label, holder="acct-" + account_id, chain_reader=self.chain, account=account_id)
                self._apps[account_id] = a
            return a
