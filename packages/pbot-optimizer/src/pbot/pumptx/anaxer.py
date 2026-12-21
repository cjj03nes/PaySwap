"""Adapter 5: Anaxer (https://anaxer.com, API https://api.anaxer.com) - a Solana DATA API (WebSocket streams + REST).

Verified facts: docs say every REST call needs an API key ("Authorization: Bearer" or "x-api-key"), obtained by creating an account in the Anaxer
console. Live check: GET /health is public (200), GET /v1/creations without a key -> 401 {"error":{"code":"unauthorized","message":"Missing API key"}}.
It has NO transaction builder or swap/quote endpoint. Token prices need a paid plan (free plan = creations + graduations streams only).
=> pumptx does not create accounts/keys, so this adapter STOPS with NeedsApiKey unless the user later exports ANAXER_API_KEY themselves.
"""
from __future__ import annotations

import os

from .base import Provider, check_mint
from .types import NeedsApiKey, ProviderError

BASE = "https://api.anaxer.com"


class Anaxer(Provider):
    name = "anaxer"
    url = BASE
    keyless = False
    can_info = True

    def health(self) -> dict:
        """Public liveness check (the only keyless endpoint)."""
        return self._json_or_error(self._get(f"{BASE}/health"), "health")

    def _key(self) -> str:
        k = os.environ.get("ANAXER_API_KEY")
        if not k:
            raise NeedsApiKey("anaxer: every REST endpoint needs an API key from an Anaxer account (GET /v1/... -> 401 'Missing API key'); "
                              "pumptx never creates accounts or keys. Anaxer also has no transaction builder or swap quote.")
        return k

    def price(self, mint: str) -> dict:
        check_mint(mint)
        r = self._get(f"{BASE}/v1/tokens/{mint}/price", headers={"Authorization": f"Bearer {self._key()}"})
        return self._json_or_error(r, "tokens/{mint}/price")

    def token_info(self, mint: str) -> dict:
        check_mint(mint)
        r = self._get(f"{BASE}/v1/tokens/{mint}", headers={"Authorization": f"Bearer {self._key()}"})
        return self._json_or_error(r, "tokens/{mint}")
