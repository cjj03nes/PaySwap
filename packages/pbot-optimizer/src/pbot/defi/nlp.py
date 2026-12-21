"""Natural-language swap prompts -> a structured, validated SwapIntent. Unknown tokens / ambiguous prompts are REFUSED, never guessed."""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from . import config as C


class ParseError(ValueError):
    pass


@dataclass
class SwapIntent:
    raw: str
    chain: str
    token_in: str
    token_out: str
    amount: Decimal                 # human units of token_in (exact-in)
    slippage_bps: int = 50

    def describe(self) -> str:
        return f"swap {self.amount.normalize():f} {self.token_in} -> {self.token_out} on {self.chain} (max slippage {self.slippage_bps / 100:g}%)"


_VERB = r"(?:swap|trade|convert|exchange|sell)"
_SEP = r"(?:to|for|into|->|→|=>)"
_AMT = r"([0-9][0-9,]*(?:\.[0-9]+)?|\.[0-9]+)"
_TOK = r"([A-Za-z][A-Za-z0-9.]{0,11})"
_MAIN = re.compile(rf"^\s*(?:please\s+|can you\s+|i want to\s+|i'd like to\s+)?{_VERB}\s+{_AMT}\s*{_TOK}\s+{_SEP}\s+{_TOK}\b(.*)$", re.I)
_BUY = re.compile(rf"^\s*(?:please\s+)?buy\s+{_TOK}\s+with\s+{_AMT}\s*{_TOK}\b(.*)$", re.I)     # buy JUP with 50 USDC  (spend-side amount)
_CHAIN = re.compile(r"\bon\s+(solana|sol|ethereum|eth|mainnet|base|arbitrum|arb)\b", re.I)
_SLIP_PCT = re.compile(r"(?:slippage\s*(?:of|at)?\s*|with\s+)([0-9.]+)\s*%(?:\s*slippage)?", re.I)
_SLIP_BPS = re.compile(r"([0-9]+)\s*bps", re.I)


def _chain_tokens(chain: str) -> dict:
    return {k: v for k, v in (C.SOLANA_TOKENS if chain == "solana" else C.EVM_TOKENS[chain]).items()}


def parse_swap(text: str) -> SwapIntent:
    t = text.strip()
    if re.search(r"\$\s*[0-9]", t):
        raise ParseError("USD-denominated amounts are not supported (they need a price to convert); say the amount in the input token, e.g. 'swap 1 SOL to USDC'")
    m = _MAIN.match(t)
    if m:
        amt, a, b, tail = m.group(1), m.group(2), m.group(3), m.group(4)
    else:
        m = _BUY.match(t)
        if not m:
            raise ParseError("could not parse; try: 'swap 1 SOL to USDC' or 'swap 50 USDC to JUP on Solana' or 'buy JUP with 50 USDC'")
        b, amt, a, tail = m.group(1), m.group(2), m.group(3), m.group(4)
    try:
        amount = Decimal(amt.replace(",", ""))
    except InvalidOperation:
        raise ParseError(f"bad amount {amt!r}")
    if amount <= 0:
        raise ParseError("amount must be positive")
    a, b = a.upper(), b.upper()
    if a == b:
        raise ParseError("input and output token are the same")
    chain = None
    cm = _CHAIN.search(tail)
    if cm:
        chain = C.CHAIN_ALIASES[cm.group(1).lower()]
    bps = 50
    sp = _SLIP_PCT.search(tail)
    sb = _SLIP_BPS.search(tail)
    if sb:
        bps = int(sb.group(1))
    elif sp:
        bps = int(round(float(sp.group(1)) * 100))
    if not 1 <= bps <= 500:
        raise ParseError("slippage must be between 0.01% and 5%")
    if chain is None:                       # infer from the tokens: only when unambiguous
        sol = a in C.SOLANA_TOKENS and b in C.SOLANA_TOKENS
        evm = [c for c in C.EVM_TOKENS if a in C.EVM_TOKENS[c] and b in C.EVM_TOKENS[c]]
        if sol and not evm:
            chain = "solana"
        elif sol and evm:
            chain = "solana" if {a, b} & {"SOL", "JUP", "MSOL", "JITOSOL", "BONK", "WIF"} else "ethereum"
        elif evm:
            chain = "ethereum" if "ethereum" in evm else evm[0]
        else:
            raise ParseError(f"cannot find {a} and {b} together on any supported chain; known: solana {sorted(C.SOLANA_TOKENS)}, "
                             f"ethereum {sorted(C.EVM_TOKENS['ethereum'])}")
    toks = _chain_tokens(chain)
    for x in (a, b):
        if x not in toks:
            raise ParseError(f"token {x} is not in the {chain} registry ({', '.join(sorted(toks))}); I never guess token addresses")
    return SwapIntent(text, chain, a, b, amount, bps)
