"""Venue registry. Kalshi is the only working venue. Stake and PrizePicks are NOT integrable (see reasons)."""
from __future__ import annotations

from typing import Protocol


class VenueAdapter(Protocol):
    name: str
    def list_candidates(self): ...
    def paper_fill(self, candidate): ...


NOT_INTEGRABLE = {
    "stake.us": "No official public betting API found; Terms prohibit bots/automated play; Arizona is an excluded state; "
                "new US registrations closed Dec 11, 2026 (https://help.stake.us/en/articles/8570633-restricted-states-on-the-platform, "
                "https://stake.us/policies/terms).",
    "stake.com": "US is a prohibited jurisdiction for real-money play; no official public betting API found.",
    "prizepicks": "No public API/developer portal (SmartStake, AgentBets research); ToS 8.2 flags unauthorized scripts/automated means "
                  "(https://www.prizepicks.com/help-center/terms-of-service). Player Picks is a fantasy contest, not a priced market.",
}
WORKING = {"kalshi": "public market data (no auth) + paper executor"}
