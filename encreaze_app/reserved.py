"""t228u: public address helpers (owner / desk / project registry addresses). Formerly part of vault.py, which generated and encrypted wallet keys on
the server; that server-side generation was removed at t228u (ENCREAZE is noncustodial: wallets are created in the owner's browser)."""
from __future__ import annotations

import re

from . import config as C

# t265u: owner / desk addresses come from ENCREAZE_TREASURY_SOL_ADDRESS / ENCREAZE_TREASURY_USDC_ADDRESS ("" when unset).
def __getattr__(name: str):
    if name == "OWNER_ADDRESS":
        return C.treasury_sol_address()
    if name == "DESK_ADDRESS":
        return C.treasury_usdc_address()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def norm(addr: str) -> str:
    """EVM addresses compare case-insensitively (EIP-55 is only a checksum); base58 addresses are case-sensitive."""
    a = str(addr or "").strip()
    return a.lower() if a.lower().startswith("0x") else a


def reserved_addresses() -> set:
    """Owner / desk / project addresses that can never be registered as an account wallet."""
    out = {norm(a) for a in (C.treasury_sol_address(), C.treasury_usdc_address(), C.RECEIVE_ADDRESS, C.DESK_USDC_ADDRESS) if a}
    try:
        out.update(norm(v) for v in (C.TC.__dict__ or {}).values() if isinstance(v, str) and (re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{32,44}", v) or re.fullmatch(r"0x[0-9a-fA-F]{40}", v)))
    except Exception:  # noqa: BLE001
        pass
    return out


def project_addresses() -> set:
    """Every public address already stored in this project's registries (supported-asset mints / contracts, chain and USDC registries)."""
    from . import assets as AS
    from . import interop as I
    pat_sol, pat_evm = re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,44}"), re.compile(r"0x[0-9a-fA-F]{40}")
    out = set()

    def walk(x, depth=0):
        if depth > 6:
            return
        if isinstance(x, str):
            for part in re.split(r"[:\s]", x):
                if pat_evm.fullmatch(part) or (pat_sol.fullmatch(part) and I.solana_ok(part)):
                    out.add(norm(part))
        elif isinstance(x, dict):
            for v in x.values():
                walk(v, depth + 1)
        elif isinstance(x, (list, tuple, set)):
            for v in x:
                walk(v, depth + 1)
    walk(C.SUPPORTED)
    walk(I.CHAINS)
    walk({k: v for k, v in vars(AS).items() if k.isupper()})
    walk({k: v for k, v in vars(C.TC).items() if k.isupper()})
    return out
