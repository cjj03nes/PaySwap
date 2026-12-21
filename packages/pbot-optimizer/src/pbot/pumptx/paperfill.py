"""Real-fee PAPER fills for the pump.fun paper trader, priced from the live on-chain bonding curve via the pumptx router.

PAPER ONLY: reads accounts over RPC, may build an UNSIGNED tx and simulate it (read-only) to measure compute units. Never signs or sends.

Every number below comes from a real source, and any failure raises FillUnavailable (the caller skips the trade and logs the source):
  * curve reserves          : bonding-curve account (RPC getAccountInfo), read at fill time
  * pump.fun fee            : pump fee-program FeeConfig account 8Wf5TiAheLUqBrKXeYg2JtAFFMWtKdG2BSFgqUcPVwTt (lp/protocol/creator bps),
                              cross-checked against the fee program's return data in a real trade (see test-runs/pumptx/fee-audit.txt)
  * provider fee            : the provider's published rate (PumpDev 0.25%, PumpPortal 0.5%, pump.fun itself 0%), verified by simulation
  * base fee                : 5000 lamports per signature (1 signature)
  * priority fee            : median of getRecentPrioritizationFees for the pump program (micro-lamports/CU) x compute units consumed by a
                              real simulation of an unsigned provider build
  * ATA rent (first buy)    : getMinimumBalanceForRentExemption(size), size from the mint's token program; only if the payer has no ATA
  * volume-accumulator rent : user_volume_accumulator PDA rent, only if that account does not exist yet (seen in simulation: 682,375 lamports)
"""
from __future__ import annotations

import base64
import os
import statistics
import struct
from dataclasses import dataclass, field

from .curve import load_curve, quote_curve, spot_price_sol
from .router import make_providers
from .solana import (LAMPORTS, PUMP_PROGRAM, TOKEN_DECIMALS, TOKEN_PROGRAM, ReadOnlyRpc, ata_address, b58decode, find_pda,
                     parse_bonding_curve, bonding_curve_address)
from .types import PAPER_PAYER, ProviderError

FEE_CONFIG = "8Wf5TiAheLUqBrKXeYg2JtAFFMWtKdG2BSFgqUcPVwTt"
BASE_FEE_LAMPORTS = 5000
SIM_PAYER = "5tzFkiKscXHK5ZXCGbXZxdw7gTjjD1mBwuoFbhUvuAi9"   # public, well-funded system account: used ONLY as the payer of an unsigned tx that is simulated
PROVIDER_FEE_BPS = {"pumpfun": 0.0, "pumpdev": 25.0, "pumpportal": 50.0}
UVA_SIZE = 137


class FillUnavailable(RuntimeError):
    """A real source failed or the coin cannot be priced on the SOL bonding curve. Carries the failing source."""

    def __init__(self, source: str, why: str):
        super().__init__(f"{source}: {why}")
        self.source, self.why = source, why


def default_provider() -> str:
    return os.environ.get("PBOT_PUMP_PROVIDER", "pumpdev")


@dataclass
class FeeSchedule:
    lp_bps: int
    protocol_bps: int
    creator_bps: int
    source: str = f"pump fee-program FeeConfig {FEE_CONFIG}"

    @property
    def total_bps(self) -> int:
        return self.lp_bps + self.protocol_bps + self.creator_bps


class RealFillEngine:
    def __init__(self, provider: str | None = None, rpc: ReadOnlyRpc | None = None, payer: str = PAPER_PAYER):
        self.provider_name = provider or default_provider()
        if self.provider_name not in PROVIDER_FEE_BPS:
            raise ValueError(f"provider {self.provider_name!r} cannot quote; choose from {sorted(PROVIDER_FEE_BPS)}")
        self.rpc = rpc or ReadOnlyRpc()
        self.payer = payer                       # public address only; decides whether ATA / volume-accumulator rent applies
        self.providers = make_providers(rpc=self.rpc)
        self._fees: FeeSchedule | None = None
        self._cu: dict[str, int] = {}
        self._prio: tuple[float, int] | None = None
        self._rent: dict[int, int] = {}

    # ---- real sources -------------------------------------------------------------------------------------------
    def fee_schedule(self) -> FeeSchedule:
        if self._fees is None:
            try:
                got = self.rpc.account_data(FEE_CONFIG)
                if got is None:
                    raise FillUnavailable("pump FeeConfig account", "account not found")
                d = got[0]
                i = 8 + 1 + 32
                lp, pr, cr = struct.unpack_from("<3Q", d, i)
                n, = struct.unpack_from("<I", d, i + 24)
            except FillUnavailable:
                raise
            except Exception as e:                                                   # noqa: BLE001
                raise FillUnavailable("pump FeeConfig account (RPC)", repr(e)) from e
            if not (0 <= lp + pr + cr <= 1000):
                raise FillUnavailable("pump FeeConfig account", f"implausible fee bps {(lp, pr, cr)}")
            self._fees = FeeSchedule(lp, pr, cr)
            self._fees_tiers = n
        return self._fees

    def priority_median_micro(self) -> tuple[float, int]:
        """(median micro-lamports per CU, samples) from getRecentPrioritizationFees for the pump program."""
        if self._prio is None:
            try:
                rows = self.rpc.call("getRecentPrioritizationFees", [[PUMP_PROGRAM]])
                vals = [r["prioritizationFee"] for r in rows]
                if not vals:
                    raise FillUnavailable("getRecentPrioritizationFees", "empty result")
            except FillUnavailable:
                raise
            except Exception as e:                                                   # noqa: BLE001
                raise FillUnavailable("getRecentPrioritizationFees (RPC)", repr(e)) from e
            self._prio = (float(statistics.median(vals)), len(vals))
        return self._prio

    def rent(self, size: int) -> int:
        if size not in self._rent:
            try:
                self._rent[size] = int(self.rpc.call("getMinimumBalanceForRentExemption", [size]))
            except Exception as e:                                                   # noqa: BLE001
                raise FillUnavailable("getMinimumBalanceForRentExemption (RPC)", repr(e)) from e
        return self._rent[size]

    def compute_units(self, mint: str, side: str) -> tuple[int, str]:
        """CU for the priority fee (cached per side for the session).
        buy : compute units consumed by a real simulation of an unsigned provider buy.
        sell: a sell cannot be simulated from a wallet that holds none of the token, so use the compute units consumed by the most recent
              successful REAL sell of this mint on its bonding curve (getSignaturesForAddress + getTransaction, read-only)."""
        if side in self._cu:
            return self._cu[side], "cached from earlier measurement this session"
        if side == "sell":
            cu, src = self._real_sell_cu(mint)
            self._cu[side] = cu
            return cu, src
        p = self.providers.get(self.provider_name)
        if p is None or not p.can_build:
            p = self.providers["pumpdev"]
        try:
            b = p.build_unsigned_tx(mint, "buy", 0.01, payer=SIM_PAYER)
            v = self.rpc.simulate(b.tx_base64)
        except Exception as e:                                                       # noqa: BLE001
            raise FillUnavailable(f"{p.name} unsigned build/simulate (for compute units)", repr(e)) from e
        cu = v.get("unitsConsumed")
        if not cu or v.get("err") is not None:
            raise FillUnavailable(f"{p.name} simulateTransaction", f"buy simulation did not succeed cleanly (err={v.get('err')}, unitsConsumed={cu})")
        self._cu[side] = int(cu)
        return int(cu), f"simulate of unsigned {p.name} buy tx"

    def _real_sell_cu(self, mint: str) -> tuple[int, str]:
        curve = bonding_curve_address(mint)
        try:
            sigs = self.rpc.call("getSignaturesForAddress", [curve, {"limit": 25}])
        except Exception as e:                                                       # noqa: BLE001
            raise FillUnavailable("getSignaturesForAddress (RPC)", repr(e)) from e
        checked = 0
        for s in sigs:
            if s.get("err") is not None:
                continue
            try:
                tx = self.rpc.call("getTransaction", [s["signature"], {"encoding": "json", "maxSupportedTransactionVersion": 1, "commitment": "confirmed"}])
            except Exception as e:                                                   # noqa: BLE001
                raise FillUnavailable("getTransaction (RPC)", repr(e)) from e
            if not tx:
                continue
            checked += 1
            logs = tx["meta"].get("logMessages") or []
            if any("Instruction: Sell" in l for l in logs) and tx["meta"].get("computeUnitsConsumed"):
                return int(tx["meta"]["computeUnitsConsumed"]), f"computeUnitsConsumed of real sell tx {s['signature']}"
            if checked >= 12:
                break
        raise FillUnavailable("recent real sell transactions", f"no successful sell found in the last {len(sigs)} curve transactions of {mint}")

    def curve(self, mint: str):
        try:
            return load_curve(self.rpc, mint)
        except ProviderError as e:
            raise FillUnavailable("bonding-curve account (RPC)", str(e)) from e
        except Exception as e:                                                       # noqa: BLE001
            raise FillUnavailable("bonding-curve account (RPC)", repr(e)) from e

    def curve_state(self, mint: str) -> dict:
        c, addr = self.curve(mint)
        return {"curve": addr, "spot_price_sol": spot_price_sol(c)}

    def _exists(self, addr: str, what: str) -> bool:
        try:
            return self.rpc.account_data(addr) is not None
        except Exception as e:                                                       # noqa: BLE001
            raise FillUnavailable(f"{what} (RPC getAccountInfo)", repr(e)) from e

    def _network(self, mint: str, side: str) -> dict:
        cu, cu_src = self.compute_units(mint, side)
        med, n = self.priority_median_micro()
        prio = int(med * cu / 1_000_000 + 0.5)
        return {"compute_units": cu, "compute_units_source": cu_src, "priority_median_micro_lamports_per_cu": med, "priority_samples": n,
                "base_fee_lamports": BASE_FEE_LAMPORTS, "priority_fee_lamports": prio}

    # ---- fills ---------------------------------------------------------------------------------------------------
    def buy(self, mint: str, sol_in: float) -> dict:
        c, addr = self.curve(mint)
        fs = self.fee_schedule()
        q = quote_curve(self.provider_name, mint, "buy", sol_in, c, PROVIDER_FEE_BPS[self.provider_name], fee_bps=fs.total_bps)
        net = self._network(mint, "buy")
        try:
            tp = (self.rpc.account_data(mint) or (None, TOKEN_PROGRAM))[1]
        except Exception as e:                                                       # noqa: BLE001
            raise FillUnavailable("mint account (RPC)", repr(e)) from e
        ata = ata_address(self.payer, mint, tp)
        ata_rent = 0 if self._exists(ata, "payer token account") else self.rent(170 if tp != TOKEN_PROGRAM else 165)
        uva, _ = find_pda([b"user_volume_accumulator", b58decode(self.payer)], PUMP_PROGRAM)
        uva_rent = 0 if self._exists(uva, "user volume accumulator") else self.rent(UVA_SIZE)
        gross = round(sol_in * LAMPORTS)
        curve_fee = round(q.curve_fee_sol * LAMPORTS)
        prov_fee = round(q.provider_fee_sol * LAMPORTS)
        total = gross + curve_fee + prov_fee + net["base_fee_lamports"] + net["priority_fee_lamports"] + ata_rent + uva_rent
        tokens = q.expected_out
        return {"side": "buy", "mint": mint, "provider": self.provider_name, "curve": addr, "gross_sol": gross / LAMPORTS,
                "pump_fee_sol": curve_fee / LAMPORTS, "pump_fee_bps": fs.total_bps, "pump_fee_split_bps": {"lp": fs.lp_bps, "protocol": fs.protocol_bps, "creator": fs.creator_bps},
                "pump_fee_source": fs.source, "provider_fee_sol": prov_fee / LAMPORTS, "provider_fee_bps": PROVIDER_FEE_BPS[self.provider_name],
                "price_impact_pct": q.price_impact_pct, "base_fee_sol": net["base_fee_lamports"] / LAMPORTS,
                "priority_fee_sol": net["priority_fee_lamports"] / LAMPORTS, "ata_rent_sol": ata_rent / LAMPORTS, "uva_rent_sol": uva_rent / LAMPORTS,
                "total_cost_sol": total / LAMPORTS, "tokens": tokens, "spot_price_sol": q.spot_price_sol,
                "effective_price_sol": (total / LAMPORTS) / tokens if tokens else None, **net}

    def sell(self, mint: str, tokens: float) -> dict:
        c, addr = self.curve(mint)
        fs = self.fee_schedule()
        q = quote_curve(self.provider_name, mint, "sell", tokens, c, PROVIDER_FEE_BPS[self.provider_name], fee_bps=fs.total_bps)
        net = self._network(mint, "sell")
        gross = c.virtual_sol_reserves * (tokens * 10**TOKEN_DECIMALS) / (c.virtual_token_reserves + tokens * 10**TOKEN_DECIMALS)
        curve_fee = round(q.curve_fee_sol * LAMPORTS)
        prov_fee = round(q.provider_fee_sol * LAMPORTS)
        proceeds = round(gross) - curve_fee - prov_fee - net["base_fee_lamports"] - net["priority_fee_lamports"]
        return {"side": "sell", "mint": mint, "provider": self.provider_name, "curve": addr, "tokens": tokens, "gross_sol": round(gross) / LAMPORTS,
                "pump_fee_sol": curve_fee / LAMPORTS, "pump_fee_bps": fs.total_bps, "pump_fee_source": fs.source,
                "provider_fee_sol": prov_fee / LAMPORTS, "provider_fee_bps": PROVIDER_FEE_BPS[self.provider_name],
                "price_impact_pct": q.price_impact_pct, "base_fee_sol": net["base_fee_lamports"] / LAMPORTS,
                "priority_fee_sol": net["priority_fee_lamports"] / LAMPORTS, "net_proceeds_sol": proceeds / LAMPORTS,
                "spot_price_sol": q.spot_price_sol, "effective_price_sol": (proceeds / LAMPORTS) / tokens if tokens else None, **net}
