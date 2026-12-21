"""Minimal, dependency-free Solana helpers for the PAPER-ONLY pumptx package.

NOTHING here can sign or send. The RPC client only allows a read-only whitelist of methods (see READ_ONLY_METHODS);
any send/airdrop/other method raises before any network call. No keypair is ever loaded.
"""
from __future__ import annotations

import base64
import hashlib
import struct
from dataclasses import dataclass, field

import httpx

B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
SYSTEM_PROGRAM = "11111111111111111111111111111111"
TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
ATA_PROGRAM = "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"
COMPUTE_BUDGET_PROGRAM = "ComputeBudget111111111111111111111111111111"
PUMP_PROGRAM = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
PUMP_AMM_PROGRAM = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
WSOL_MINT = "So11111111111111111111111111111111111111112"
LAMPORTS = 1_000_000_000
TOKEN_DECIMALS = 6   # every pump.fun coin is minted with 6 decimals (coin info also reports base_decimals)

PUBLIC_RPC = "https://api.mainnet-beta.solana.com"
READ_ONLY_METHODS = frozenset({"getAccountInfo", "getMultipleAccounts", "getBalance", "simulateTransaction", "getLatestBlockhash",
                               "getTokenAccountBalance", "getSlot", "getHealth",
                               "getRecentPrioritizationFees", "getMinimumBalanceForRentExemption",
                               "getSignaturesForAddress", "getTransaction"})


def b58encode(b: bytes) -> str:
    n = int.from_bytes(b, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = B58[r] + out
    return "1" * (len(b) - len(b.lstrip(b"\0"))) + out


def b58decode(s: str) -> bytes:
    n = 0
    for ch in s:
        i = B58.find(ch)
        if i < 0:
            raise ValueError(f"invalid base58 character {ch!r}")
        n = n * 58 + i
    body = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    return b"\0" * (len(s) - len(s.lstrip("1"))) + body


def valid_pubkey(s: str) -> bool:
    try:
        return len(b58decode(s)) == 32
    except ValueError:
        return False


# ---- ed25519 on-curve test (needed for PDA derivation) -------------------------------------------------------------
_P = 2**255 - 19
_D = (-121665 * pow(121666, _P - 2, _P)) % _P


def is_on_curve(pub: bytes) -> bool:
    y = int.from_bytes(pub, "little") & ((1 << 255) - 1)
    if y >= _P:
        return False
    u = (y * y - 1) % _P
    v = (_D * y * y + 1) % _P
    x2 = (u * pow(v, _P - 2, _P)) % _P
    if x2 == 0:
        return True
    return pow(x2, (_P - 1) // 2, _P) == 1     # x2 is a quadratic residue <=> a valid x exists


def find_pda(seeds: list[bytes], program_id: str) -> tuple[str, int]:
    pid = b58decode(program_id)
    for bump in range(255, -1, -1):
        h = hashlib.sha256(b"".join(seeds) + bytes([bump]) + pid + b"ProgramDerivedAddress").digest()
        if not is_on_curve(h):
            return b58encode(h), bump
    raise ValueError("no PDA found")


def bonding_curve_address(mint: str) -> str:
    return find_pda([b"bonding-curve", b58decode(mint)], PUMP_PROGRAM)[0]


def ata_address(owner: str, mint: str, token_program: str = TOKEN_PROGRAM) -> str:
    return find_pda([b58decode(owner), b58decode(token_program), b58decode(mint)], ATA_PROGRAM)[0]


# ---- bonding curve account ------------------------------------------------------------------------------------------
@dataclass
class BondingCurve:
    virtual_token_reserves: int
    virtual_sol_reserves: int
    real_token_reserves: int
    real_sol_reserves: int
    token_total_supply: int
    complete: bool
    creator: str | None = None
    quote_mint: str | None = None      # None = SOL pair; else the SPL mint the coin is priced in (V2 custom-pair coins)


def parse_bonding_curve(data: bytes) -> BondingCurve:
    """Pump bonding-curve account: 8-byte anchor discriminator, five u64 LE, bool complete, creator pubkey (newer accounts)."""
    if len(data) < 49:
        raise ValueError(f"bonding curve account too short ({len(data)} bytes)")
    vt, vs, rt, rs, sup = struct.unpack_from("<5Q", data, 8)
    creator = b58encode(data[49:81]) if len(data) >= 81 else None
    # Newer accounts (206 bytes) carry the pair's quote mint at offset 83 (all zeros = SOL). Offset found empirically against pump.fun's
    # coin info (quote_mint field) on 2026-12-14: SOL coin -> zeros, coin with quote_mint A7bdiY... -> that mint at 83..115.
    quote = None
    if len(data) >= 115 and any(data[83:115]):
        quote = b58encode(data[83:115])
    return BondingCurve(vt, vs, rt, rs, sup, bool(data[48]), creator, quote)


# ---- transaction parsing (read-only inspection of an UNSIGNED tx) --------------------------------------------------
def _shortvec(b: bytes, i: int) -> tuple[int, int]:
    val = shift = 0
    while True:
        c = b[i]
        i += 1
        val |= (c & 0x7F) << shift
        if not c & 0x80:
            return val, i
        shift += 7


@dataclass
class Instruction:
    program: str
    accounts: list[str]
    data: bytes
    kind: str = ""
    detail: dict = field(default_factory=dict)


@dataclass
class ParsedTx:
    version: str
    num_signatures: int
    signatures_all_zero: bool
    fee_payer: str
    account_keys: list[str]
    lookup_tables: int
    instructions: list[Instruction]
    size: int

    def summary(self) -> dict:
        return {"version": self.version, "signatures_required": self.num_signatures, "unsigned": self.signatures_all_zero,
                "fee_payer": self.fee_payer, "size_bytes": self.size, "address_lookup_tables": self.lookup_tables,
                "instructions": [{"program": i.program, "kind": i.kind, **i.detail} for i in self.instructions]}


def parse_tx(raw: bytes) -> ParsedTx:
    n, i = _shortvec(raw, 0)
    sigs = [raw[i + 64 * k:i + 64 * (k + 1)] for k in range(n)]
    i += 64 * n
    version = "legacy"
    if raw[i] & 0x80:
        version = str(raw[i] & 0x7F)
        i += 1
    nsig, nro_s, nro_u = raw[i], raw[i + 1], raw[i + 2]
    i += 3
    nk, i = _shortvec(raw, i)
    keys = [b58encode(raw[i + 32 * k:i + 32 * (k + 1)]) for k in range(nk)]
    i += 32 * nk + 32                       # skip recent blockhash
    ni, i = _shortvec(raw, i)
    ixs = []
    for _ in range(ni):
        pidx = raw[i]
        i += 1
        na, i = _shortvec(raw, i)
        accs = [keys[raw[i + k]] if raw[i + k] < len(keys) else f"alt#{raw[i + k]}" for k in range(na)]
        i += na
        nd, i = _shortvec(raw, i)
        data = raw[i:i + nd]
        i += nd
        ixs.append(_label(Instruction(keys[pidx], accs, data)))
    luts = 0
    if version != "legacy":
        luts, i = _shortvec(raw, i)
    return ParsedTx(version, nsig, all(not any(s) for s in sigs), keys[0] if keys else "", keys, luts, ixs, len(raw))


def _label(ix: Instruction) -> Instruction:
    d = ix.data
    if ix.program == COMPUTE_BUDGET_PROGRAM and d:
        if d[0] == 2 and len(d) >= 5:
            ix.kind, ix.detail = "set_compute_unit_limit", {"units": struct.unpack_from("<I", d, 1)[0]}
        elif d[0] == 3 and len(d) >= 9:
            ix.kind, ix.detail = "set_compute_unit_price", {"micro_lamports": struct.unpack_from("<Q", d, 1)[0]}
        else:
            ix.kind = f"compute_budget_{d[0]}"
    elif ix.program == SYSTEM_PROGRAM and len(d) >= 12 and struct.unpack_from("<I", d, 0)[0] == 2:
        ix.kind = "system_transfer"
        ix.detail = {"from": ix.accounts[0], "to": ix.accounts[1], "lamports": struct.unpack_from("<Q", d, 4)[0]}
    elif ix.program == ATA_PROGRAM:
        ix.kind = "create_ata" + ("_idempotent" if d[:1] == b"\x01" else "")
    elif ix.program == PUMP_PROGRAM and len(d) >= 8:
        ix.kind = {bytes([102, 6, 61, 18, 1, 218, 235, 234]): "pump_buy", bytes([51, 230, 133, 164, 1, 127, 131, 173]): "pump_sell",
                   bytes([56, 252, 116, 8, 158, 223, 205, 95]): "pump_buy_exact_sol_in"}.get(bytes(d[:8]), "pump_ix_" + d[:8].hex())
        if ix.kind in ("pump_buy", "pump_sell") and len(d) >= 24:
            a, b = struct.unpack_from("<2Q", d, 8)
            ix.detail = {"amount": a, "max_sol_cost" if ix.kind == "pump_buy" else "min_sol_output": b}
    elif ix.program == PUMP_AMM_PROGRAM:
        ix.kind = "pump_amm_ix_" + d[:8].hex()
    else:
        ix.kind = "other"
    return ix


def observed_system_fees(tx: ParsedTx) -> list[dict]:
    """Top-level SystemProgram transfers out of the fee payer = provider commission / tips visible in the tx."""
    return [i.detail for i in tx.instructions if i.kind == "system_transfer" and i.detail.get("from") == tx.fee_payer]


# ---- read-only RPC ------------------------------------------------------------------------------------------------
class RpcError(RuntimeError):
    pass


class ReadOnlyRpc:
    def __init__(self, url: str = PUBLIC_RPC, client: httpx.Client | None = None, timeout: float = 30.0):
        self.url = url
        self._c = client or httpx.Client(timeout=timeout)
        self.calls = 0

    def call(self, method: str, params: list):
        if method not in READ_ONLY_METHODS:
            raise PermissionError(f"RPC method {method!r} is not allowed: pumptx is paper-only and read-only (never sends transactions)")
        self.calls += 1
        r = self._c.post(self.url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        r.raise_for_status()
        j = r.json()
        if "error" in j:
            raise RpcError(f"{method}: {j['error']}")
        return j["result"]

    def account_data(self, address: str) -> tuple[bytes, str] | None:
        """(data, owner) or None if the account does not exist."""
        v = self.call("getAccountInfo", [address, {"encoding": "base64", "commitment": "confirmed"}])["value"]
        if v is None:
            return None
        return base64.b64decode(v["data"][0]), v["owner"]

    def simulate(self, tx_b64: str, return_accounts: list[str] | None = None) -> dict:
        cfg = {"encoding": "base64", "sigVerify": False, "replaceRecentBlockhash": True, "commitment": "confirmed"}
        if return_accounts:
            cfg["accounts"] = {"encoding": "base64", "addresses": return_accounts}
        return self.call("simulateTransaction", [tx_b64, cfg])["value"]
