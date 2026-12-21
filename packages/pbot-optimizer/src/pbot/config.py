"""Configuration. Mode is hard-locked to PAPER: constructing a Config with any other mode raises."""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, fields, replace
from decimal import Decimal
from pathlib import Path

from .errors import PaperOnlyError

MODE = "PAPER"  # module-level constant; nothing in this package reads a different value

# The owner's Solana address (from ENCREAZE_TREASURY_SOL_ADDRESS; empty when unset). Used only as a label for amounts computed in split.py.
OWNER_SOLANA_ADDRESS = __import__("os").environ.get("ENCREAZE_TREASURY_SOL_ADDRESS", "").strip()


@dataclass(frozen=True)
class Config:
    mode: str = MODE
    # --- selection: the bot's OWN estimated win probability (p_model), not the market price ---
    min_p_model: Decimal | None = None           # minimum p_model (Wilson LB). DISABLED by default (None) since Christian's "remove the 98% rule" (t175u,
                                                 # Dec 14 2026). Set e.g. 0.98 to restore the floor. Opening needs positive EV after fees instead.
    min_edge: Decimal = Decimal("0")             # required p_model - ask - fee_per_contract > min_edge. 0 = strictly positive EV after fees (t175u).
                                                 # (was 0.005 before t175u)
    luck_ref_p_model: Decimal = Decimal("0.98")  # informational only: the zeropointLuck 'probability' and 'consistency' factors still score against 0.98
    lb_z: Decimal = Decimal("0.67")              # Wilson z for the lower bound. Christian chose 0.67 (PAPER) on Dec 14; 1.96 = 95% two-sided
    min_n_eff: int = 100                         # min distinct events behind a calibration cell
    calibration_path: str = "data/calibration.json"
    max_days_to_resolution: float = 5.0          # max time to CLOSE (Christian wants short bets); markets closing later are skipped
    allow_cross_horizon_fallback: bool = False   # False: never use the price-only cell (L1), which pools ALL horizons incl. 5-30d
    min_hours_to_resolution: float = 1.0
    # liquidity knobs: STARTING VALUES chosen by me, not derived from data. Tune after paper results.
    min_ask_size: Decimal = Decimal("25")        # contracts available at the ask
    min_volume_24h: Decimal = Decimal("50")      # contracts traded in 24h
    min_open_interest: Decimal = Decimal("100")  # contracts
    # --- paper bankroll & risk ---
    paper_bankroll: Decimal = Decimal("1000")
    bet_fraction: Decimal = Decimal("0.01")      # 1-2% of bankroll per bet (validated)
    max_open_exposure: Decimal = Decimal("0.25")
    max_category_exposure: Decimal = Decimal("0.10")
    # --- zeropointLuck: 12 factors + 5 findWayToSuccess factors = 17 (see zeropoint_luck.py). COMPUTED, never hard-coded, never a promise of a win.
    #     zeropoint_luck_mode = "score" (default, Christian t174u Dec 14 2026): the score is computed, printed and logged but NEVER blocks a bet;
    #                           opening decisions use the pre-gate selection rule only.
    #                         = "gate": a bet opens only when zeropointLuck is exactly 100% (17/17) AND all the older rules hold. ---
    zeropoint_luck_mode: str = "score"
    zeropoint_gate: bool = True                  # legacy switch kept for compatibility; blocking happens only when mode == "gate" AND this is True
    luck_budget: Decimal = Decimal("0.05")       # variance budget: worst-case loss of a position + correlated open positions <= 5% of bankroll (STARTING VALUE chosen by me)
    luck_min_oos_n: int = 30                     # min hold-out observations in a cell for the 'consistency' factor (STARTING VALUE chosen by me)
    luck_max_quote_age_s: int = 600              # a quote older than this is stale for the 'odds' factor (STARTING VALUE chosen by me)
    drawdown_stop: Decimal = Decimal("0.05")     # stop opening when bankroll < peak * (1 - this)
    one_position_per_event: bool = True
    # --- split (net realized profit) ---
    split_sol: Decimal = Decimal("0.25")
    split_pbot: Decimal = Decimal("0.50")
    split_desk_usdc: Decimal = Decimal("0.25")
    owner_solana_address: str = OWNER_SOLANA_ADDRESS
    desk_wallet: str | None = __import__("os").environ.get("ENCREAZE_TREASURY_USDC_ADDRESS", "").strip() or None  # 25% USDC share (from ENCREAZE_TREASURY_USDC_ADDRESS)
    # --- pBOT funding model (pump.fun: only the creator fee is capturable) ---
    creator_fee_sol_per_buy: Decimal | None = None   # flat SOL fee per buy; UNSET until Christian gives it
    creator_fee_rate_of_buy: Decimal | None = None   # or fraction of each buy; UNSET
    # TODO(custom-sale): if pBOT is later sold through a custom sale program, buy proceeds could fund bets
    #   directly. NOT modelled; needs legal review first.
    # --- display only ---
    pbot_total_supply: Decimal | None = None     # unset until pBOT exists
    # --- plumbing ---
    kalshi_base_url: str = "https://api.elections.kalshi.com/trade-api/v2"
    ledger_path: str = "ledger/paper-ledger.jsonl"

    def __post_init__(self) -> None:
        if self.mode != MODE:
            raise PaperOnlyError(f"mode={self.mode!r} refused: this build is hard-locked to PAPER (no LIVE path exists)")
        if self.min_p_model is not None and not (Decimal("0") <= self.min_p_model < Decimal("1")):
            raise ValueError("min_p_model must be None (disabled) or in [0, 1)")
        if self.min_edge < 0:
            raise ValueError("min_edge must be >= 0")
        if not (Decimal("0") < self.bet_fraction <= Decimal("0.02")):
            raise ValueError("bet_fraction must be in (0, 0.02]: per-bet cap is 1-2% of bankroll")
        if self.split_sol + self.split_pbot + self.split_desk_usdc != Decimal("1"):
            raise ValueError("split percentages must sum to 1")
        if self.zeropoint_luck_mode not in ("score", "gate"):
            raise ValueError('zeropoint_luck_mode must be "score" or "gate"')
        if self.paper_bankroll <= 0:
            raise ValueError("paper_bankroll must be > 0")


def luck_blocks(cfg) -> bool:
    """True only in gate mode: then a score below 17/17 blocks the open. In score mode zeropointLuck never blocks."""
    return cfg.zeropoint_luck_mode == "gate" and cfg.zeropoint_gate


def p_floor_ok(cfg, p_model) -> bool:
    """The (optional) minimum-p_model floor. Disabled when cfg.min_p_model is None."""
    return cfg.min_p_model is None or p_model >= cfg.min_p_model


def rule_text(cfg) -> str:
    floor = "disabled" if cfg.min_p_model is None else f">= {cfg.min_p_model}"
    return (f"p_model (Wilson lower bound, z={cfg.lb_z}) floor {floor}; positive EV after fees: p_model - ask - fee > {cfg.min_edge}; "
            f"<= {cfg.max_days_to_resolution:g}d to close")


_DEC_FIELDS = {f.name for f in fields(Config) if "Decimal" in str(f.type)}


def load_config(path: str | Path | None = None, **overrides) -> Config:
    """Load defaults, overlay an optional TOML file, then keyword overrides. Always re-validated."""
    data: dict = {}
    if path and Path(path).exists():
        data = tomllib.loads(Path(path).read_text())
    data.update({k: v for k, v in overrides.items() if v is not None})
    for k in list(data):
        if k == "min_p_model" and isinstance(data[k], str) and data[k].lower() in ("none", "off", "disabled"):
            data[k] = None
            continue
        if k in _DEC_FIELDS and data[k] is not None:
            data[k] = Decimal(str(data[k]))
    return replace(Config(), **data)
