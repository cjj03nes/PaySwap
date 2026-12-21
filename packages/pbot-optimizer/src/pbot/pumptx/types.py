"""Common data types and errors for the pumptx adapters (PAPER ONLY: nothing here signs or sends)."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field

# Public address used ONLY as the "payer"/publicKey on build calls. It is the user's pump.fun wallet (public). No key is loaded.
PAPER_PAYER = "6hf5fFqZBuu26RYy2R7NAhdoG19oovZGYRRaXieMp83N"


class ProviderError(RuntimeError):
    """A provider call failed (HTTP error, bad payload...). Reported as-is, never papered over."""


class ProviderUnavailable(ProviderError):
    """The provider cannot be used right now (unreachable / dead endpoint)."""


class NeedsApiKey(ProviderError):
    """The provider requires an account/API key. pumptx never creates keys or accounts, so it stops here."""


class Unsupported(ProviderError):
    """The provider does not offer this capability (e.g. no quote endpoint, no transaction builder)."""


class NotSolPair(ProviderError):
    """The coin is priced in another SPL token (custom pair), so SOL-denominated curve math would be wrong."""


class NotOnCurve(ProviderError):
    """The coin has graduated (bonding curve complete) or has no curve, so curve math does not apply."""


@dataclass
class Quote:
    provider: str
    mint: str
    side: str                      # buy | sell
    amount_in: float               # SOL for buy, UI tokens for sell
    in_unit: str
    expected_out: float            # buy: tokens received; sell: SOL after ALL fees
    out_unit: str
    curve_fee_sol: float           # pump.fun bonding-curve fee (protocol + creator)
    provider_fee_sol: float        # extra commission charged by the provider (documented rate)
    total_fee_sol: float
    spot_price_sol: float          # SOL per token before the trade
    effective_price_sol: float     # SOL per token actually paid/received (all fees included)
    price_impact_pct: float        # curve slippage only (fees excluded)
    method: str
    notes: list[str] = field(default_factory=list)
    net_sol: float = 0.0           # buy: total SOL paid (amount + all fees); sell: SOL received after all fees

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class BuildResult:
    provider: str
    mint: str
    side: str
    payer: str
    tx_base64: str
    summary: dict                  # ParsedTx.summary()
    request: dict                  # the exact request body sent (no secrets exist in it)
    third_party_programs: list[str] = field(default_factory=list)
    saved_to: str | None = None
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        d = asdict(self)
        return d


@dataclass
class SimResult:
    ok: bool
    err: object | None
    units_consumed: int | None
    logs_tail: list[str]
    payer: str
    tokens_out_raw: int | None = None          # token-account delta of the payer's ATA, when the sim returned it
    sol_delta_lamports: int | None = None      # payer lamports after - before (negative = spent, includes network fees)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)
