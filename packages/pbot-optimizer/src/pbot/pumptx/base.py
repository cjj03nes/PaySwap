"""Provider interface + shared plumbing. PAPER ONLY: no method here signs, sends or broadcasts."""
from __future__ import annotations

import base64
from pathlib import Path

import httpx

from .curve import load_curve, quote_curve
from .solana import (ATA_PROGRAM, COMPUTE_BUDGET_PROGRAM, PUMP_AMM_PROGRAM, PUMP_PROGRAM, SYSTEM_PROGRAM, TOKEN_2022_PROGRAM,
                     TOKEN_PROGRAM, ReadOnlyRpc, ata_address, parse_tx, valid_pubkey)
from .types import PAPER_PAYER, BuildResult, ProviderError, ProviderUnavailable, Quote, SimResult, Unsupported

KNOWN_PROGRAMS = {SYSTEM_PROGRAM, TOKEN_PROGRAM, TOKEN_2022_PROGRAM, ATA_PROGRAM, COMPUTE_BUDGET_PROGRAM, PUMP_PROGRAM, PUMP_AMM_PROGRAM}
UA = "pbot-optimizer-paper/0.3 (pumptx, read-only research; never signs)"


def check_mint(mint: str) -> str:
    if not valid_pubkey(mint):
        raise ProviderError(f"not a valid Solana address: {mint!r}")
    return mint


def check_payer(payer: str) -> str:
    if not valid_pubkey(payer):
        raise ProviderError(f"payer must be a PUBLIC Solana address, got {payer!r}")
    return payer


class Provider:
    name = "base"
    url = ""
    keyless = True
    can_quote = can_build = can_info = False

    def __init__(self, client: httpx.Client | None = None, rpc: ReadOnlyRpc | None = None, timeout: float = 30.0):
        self._http = client or httpx.Client(timeout=timeout, headers={"User-Agent": UA})
        self.rpc = rpc or ReadOnlyRpc(client=None if client is None else client)

    # -- interface ---------------------------------------------------------------------------------------------------
    def quote(self, mint: str, side: str, amount: float) -> Quote:
        raise Unsupported(f"{self.name}: no quote capability")

    def build_unsigned_tx(self, mint: str, side: str, amount: float, payer: str = PAPER_PAYER, slippage_pct: float = 10.0,
                          priority_fee_sol: float = 0.00005, pool: str = "pump", out_dir: Path | None = None) -> BuildResult:
        raise Unsupported(f"{self.name}: no transaction builder")

    def token_info(self, mint: str) -> dict:
        raise Unsupported(f"{self.name}: no token-info endpoint")

    def price(self, mint: str) -> dict:
        raise Unsupported(f"{self.name}: no price endpoint")

    def simulate(self, tx_base64: str, payer: str = PAPER_PAYER, mint: str | None = None) -> SimResult:
        return simulate_tx(self.rpc, tx_base64, payer, mint)

    # -- helpers -----------------------------------------------------------------------------------------------------
    def _curve_quote(self, mint: str, side: str, amount: float, provider_fee_bps: float, method: str, notes: list[str]) -> Quote:
        check_mint(mint)
        curve, addr = load_curve(self.rpc, mint)
        return quote_curve(self.name, mint, side, amount, curve, provider_fee_bps, method=method, notes=notes + [f"bonding curve {addr}"])

    def _finish_build(self, raw: bytes, mint: str, side: str, payer: str, request: dict, out_dir: Path | None,
                      notes: list[str] | None = None) -> BuildResult:
        try:
            tx = parse_tx(raw)
        except Exception as e:                                           # noqa: BLE001
            raise ProviderError(f"{self.name}: response is not a serialized transaction ({len(raw)} bytes): {e!r}; head={raw[:120]!r}") from e
        if not tx.signatures_all_zero:
            raise ProviderError(f"{self.name}: transaction unexpectedly arrived pre-signed; refusing")
        extra = sorted({i.program for i in tx.instructions} - KNOWN_PROGRAMS)
        res = BuildResult(self.name, mint, side, payer, base64.b64encode(raw).decode(), tx.summary(), request, extra, None, list(notes or []))
        if extra:
            res.notes.append("tx routes through program(s) outside the pump/system/token set: " + ", ".join(extra) +
                             " (provider wrapper; the commission is taken inside it, not as a visible transfer)")
        if out_dir is not None:
            out_dir.mkdir(parents=True, exist_ok=True)
            p = out_dir / f"{self.name}_{side}_{mint[:8]}_payer-{payer[:6]}.tx.b64"
            p.write_text(res.tx_base64)
            res.saved_to = str(p)
        return res

    def _json_or_error(self, r: httpx.Response, what: str):
        if r.status_code != 200:
            raise ProviderError(f"{self.name} {what}: HTTP {r.status_code}: {r.text[:300]}")
        try:
            return r.json()
        except ValueError as e:
            raise ProviderError(f"{self.name} {what}: non-JSON body: {r.text[:200]!r}") from e

    def _get(self, url: str, **kw) -> httpx.Response:
        try:
            return self._http.get(url, **kw)
        except httpx.HTTPError as e:
            raise ProviderUnavailable(f"{self.name}: GET {url} failed: {e!r}") from e

    def _post(self, url: str, **kw) -> httpx.Response:
        low = url.lower()
        if "lightning" in low or "api-key" in low or "apikey" in low:      # hard guard: server-side-wallet / keyed endpoints are forbidden
            raise PermissionError(f"refusing {url}: Lightning/keyed endpoints create or use provider-hosted wallets (paper-only rule)")
        try:
            return self._http.post(url, **kw)
        except httpx.HTTPError as e:
            raise ProviderUnavailable(f"{self.name}: POST {url} failed: {e!r}") from e


def simulate_tx(rpc: ReadOnlyRpc, tx_base64: str, payer: str, mint: str | None) -> SimResult:
    """simulateTransaction with sigVerify=false + replaceRecentBlockhash=true. Read-only. Returns the payer's lamports and
    (if mint given) the payer's ATA so the real token output can be read off the simulation."""
    check_payer(payer)
    addrs = [payer]
    ata = None
    notes: list[str] = []
    pre = None
    if mint:
        owner_prog = rpc.account_data(mint)
        tp = owner_prog[1] if owner_prog else TOKEN_PROGRAM
        ata = ata_address(payer, mint, tp)
        addrs.append(ata)
    pre = rpc.call("getBalance", [payer, {"commitment": "confirmed"}])["value"]
    v = rpc.simulate(tx_base64, addrs)
    logs = v.get("logs") or []
    tokens_out = sol_delta = None
    accs = v.get("accounts") or []
    if v.get("err") is None and accs:
        if accs[0]:
            sol_delta = accs[0]["lamports"] - pre
        if len(accs) > 1 and accs[1]:
            raw = base64.b64decode(accs[1]["data"][0])
            if len(raw) >= 72:
                tokens_out = int.from_bytes(raw[64:72], "little")
    if pre is not None and pre < 10_000_000 and v.get("err") is not None:
        notes.append(f"payer holds only {pre / 1e9:.6f} SOL, so a failure here may just be insufficient funds")
    return SimResult(v.get("err") is None, v.get("err"), v.get("unitsConsumed"), logs[-8:], payer, tokens_out, sol_delta, notes)
