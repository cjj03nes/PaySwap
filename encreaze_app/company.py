"""t240u: Owner-only Manage Company paper accounting for the owner & founder account.

Strictly PAPER-ONLY and local:
  * All paper balances start at $0.00 until explicit paper actions are recorded.
  * Never credits fabricated/invented balances.
  * No Visa ledger, no Visa payment processor, no bank/ACH/wire transfers, no debit card rails.
  * Every paper deposit, withdraw, transfer, and interest/dividend distribution writes to an
    append-only SHA-256 hash-chained ledger (<ledger_dir>/company/company-paper.jsonl).
  * Access is strictly gated to the authenticated owner & founder email (ENCREAZE_OWNER_EMAIL)."""
from __future__ import annotations

import hashlib
import json
import os
import threading
from datetime import datetime, timezone
from decimal import Decimal, localcontext
from pathlib import Path

from . import config as C
from .math_util import fmt_wide, parse_wide, wide_context
from . import paper_contracts as PC
from . import account_addresses as AA
from . import noncustodial as NC
from . import visa_adapter as VISA  # t265u: Visa adapter status (NOT_CONNECTED; no secret values)

# t265u: owner email + treasury addresses come from the environment (see config.owner_email / treasury_*_address).
# Module attributes OWNER_EMAIL / OWNER_USDC_ADDRESS / OWNER_BTC_ADDRESS are resolved dynamically (PEP 562).
def __getattr__(name: str):
    if name == "OWNER_EMAIL":
        return C.owner_email()
    if name == "OWNER_USDC_ADDRESS":
        return C.treasury_usdc_address()
    if name == "OWNER_BTC_ADDRESS":
        return C.treasury_btc_address()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

BUCKETS = (
    "encreaze_reserves",
    "principal_protection_reserves",
    "pbot_marketcap",
    "contract_allocations",
)

BUCKET_LABELS = {
    "encreaze_reserves": "encreazeReserves (Paper Portfolio & Reserves)",
    "principal_protection_reserves": "Principal Protection Reserves (Paper)",
    "pbot_marketcap": "$pBOT Paper Marketcap",
    "contract_allocations": "Contract Allocations (Paper)",
}


def is_owner_email(email: str | None) -> bool:
    return isinstance(email, str) and email.strip().lower() == C.owner_email()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")



# t288u: contract interest-allocation rules as instructed by the owner (source of truth for Manage Company + tests).
# Percentages only; recipient addresses are resolved at runtime (treasury env / owner account), never hardcoded.
CONTRACT_INTEREST_RULES = (
    {"id": "encreazeReserves", "contract": "encreazeReserves", "what": "encreazeReserves interest & dividends",
     "source": "contract encreazeReserves (t240u)",
     "shares": (
         {"recipient": "principal_protection_reserves", "label": "Principal Protection Reserves", "pct": "50", "asset": "USD"},
         {"recipient": "owner_usdc", "label": "Owner Solana $USDC address", "pct": "25", "asset": "USDC"},
         {"recipient": "owner_btc", "label": "Owner $BTC address", "pct": "25", "asset": "BTC"},
     )},
    {"id": "storage_interest", "contract": "principal protection storage model", "what": "Storage-model interest on protected lots",
     "source": "pbot-api POST /v1/protection/interest (asset_storage 25/25/50)",
     "shares": (
         {"recipient": "owner_sol", "label": "Owner Solana $SOL address", "pct": "25", "asset": "SOL"},
         {"recipient": "owner_usdc", "label": "Owner Solana $USDC address", "pct": "25", "asset": "USDC"},
         {"recipient": "principal_protection_reserves", "label": "Principal Protection Reserves", "pct": "50", "asset": "USD"},
     )},
    {"id": "reserve_interest", "contract": "principal protection reserves", "what": "Reserve interest", "source": "pbot-api POST /v1/reserves/interest (t186u)",
     "shares": (
         {"recipient": "owner_sol", "label": "Owner Solana $SOL address", "pct": "25", "asset": "SOL"},
         {"recipient": "owner_usdc", "label": "Owner Solana $USDC address", "pct": "25", "asset": "USDC"},
         {"recipient": "principal_protection_reserves", "label": "Principal Protection Reserves (stays in reserves)", "pct": "50", "asset": "USD"},
     )},
    {"id": "farm_interest", "contract": "protected DeFi Farm", "what": "Protected farm interest", "source": "pbot-optimizer protected Farm",
     "shares": (
         {"recipient": "farmer", "label": "Farmer (as $pBOT)", "pct": "30", "asset": "pBOT"},
         {"recipient": "owner_usdc", "label": "Owner Solana $USDC address", "pct": "30", "asset": "USDC"},
         {"recipient": "principal_protection_reserves", "label": "Principal Protection Reserves", "pct": "40", "asset": "USD"},
     )},
    {"id": "stake_interest", "contract": "protected DeFi Stake", "what": "Protected stake interest", "source": "pbot-optimizer protected Stake",
     "shares": (
         {"recipient": "staker", "label": "Staker (as $USDC)", "pct": "30", "asset": "USDC"},
         {"recipient": "owner_usdc", "label": "Owner Solana $USDC address", "pct": "30", "asset": "USDC"},
         {"recipient": "principal_protection_reserves", "label": "Principal Protection Reserves", "pct": "40", "asset": "USD"},
     )},
    {"id": "optimizer_winnings", "contract": "Prediction Market Optimizer", "what": "Optimizer winnings", "source": "pbot-api POST /v1/optimizer/allocate-winnings",
     "shares": (
         {"recipient": "owner_sol", "label": "Owner Solana $SOL address", "pct": "25", "asset": "SOL"},
         {"recipient": "pbot_holders", "label": "$pBOT holders (as $pBOT)", "pct": "50", "asset": "pBOT"},
         {"recipient": "owner_usdc", "label": "Solana $USDC address (trading desk share)", "pct": "25", "asset": "USDC"},
     )},
)

# t288u: destination chains accepted by the Manage Company "Address to" option, with the asset each chain settles in.
ADDRESS_CHAINS = {
    "bitcoin": "BTC", "solana": "SOL", "ethereum": "ETH", "base": "ETH", "arbitrum": "ETH", "polygon": "POL",
    "bnb": "BNB", "avalanche": "AVAX", "optimism": "ETH", "cronos": "CRO", "ethereum-classic": "ETC", "hyperliquid": "HYPE",
    "robinhood": "ETH", "stellar": "XLM", "pi": "PI", "xrpl": "XRP",
    "litecoin": "LTC", "dogecoin": "DOGE", "tron": "TRX", "bitcoin-cash": "BCH", "zcash": "ZEC",
}
_EVM_CHAINS = frozenset({"ethereum", "base", "arbitrum", "polygon", "bnb", "avalanche", "optimism", "cronos", "ethereum-classic", "hyperliquid", "robinhood"})


def _b58check_version_ok(addr: str, versions: tuple[bytes, ...], alphabet: str | None = None) -> bool:
    payload = AA.base58check_verify(addr, alphabet) if alphabet else AA.base58check_verify(addr)
    return bool(payload) and any(payload.startswith(v) for v in versions)


def _segwit_ok(addr: str, hrp: str) -> bool:
    low = addr.lower()
    if not low.startswith(hrp + "1") or not AA.bech32_verify(addr):
        return False
    data = low[len(hrp) + 1:-6]
    return len(data) >= 1 and data[0] == AA.BECH32_CHARSET[0] and len(addr) in range(14, 75)


def validate_destination_address(chain: str, address: str) -> bool:
    """t288u: format + checksum validation of a PUBLIC destination address for the selected chain. Never accepts key material."""
    a = str(address or "").strip()
    if not a or len(a) > 90 or any(ch.isspace() for ch in a):
        return False
    try:
        if chain == "bitcoin":
            if a.lower().startswith("bc1"):
                return _segwit_ok(a, "bc")
            if a.startswith("1"):
                return _b58check_version_ok(a, (b"\x00",))
            if a.startswith("3"):
                return _b58check_version_ok(a, (b"\x05",))
            return False
        if chain == "solana":
            return NC.solana_pub(a) is not None
        if chain in _EVM_CHAINS:
            if not NC.valid_address("evm", a):
                return False
            body = a[2:]
            if body == body.lower() or body == body.upper():
                return True
            return AA.eip55_checksum(body) == a
        if chain in ("stellar", "pi"):
            return AA.stellar_strkey_verify(a)
        if chain == "xrpl":
            return a.startswith("r") and _b58check_version_ok(a, (b"\x00",), AA.RIPPLE_ALPHABET)
        if chain == "litecoin":
            if a.lower().startswith("ltc1"):
                return _segwit_ok(a, "ltc")
            return a[:1] in ("L", "M") and _b58check_version_ok(a, (b"\x30", b"\x32", b"\x05"))
        if chain == "dogecoin":
            return a.startswith("D") and _b58check_version_ok(a, (b"\x1e",))
        if chain == "tron":
            return a.startswith("T") and _b58check_version_ok(a, (b"\x41",))
        if chain == "bitcoin-cash":
            if a.lower().startswith("bitcoincash:"):
                return False
            return a.startswith("1") and _b58check_version_ok(a, (b"\x00",))
        if chain == "zcash":
            return a.startswith("t1") and _b58check_version_ok(a, (b"\x1c\xb8",))
    except Exception:
        return False
    return False


def detect_chains(address: str) -> list[str]:
    return [c for c in ADDRESS_CHAINS if validate_destination_address(c, address)]


class CompanyError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class CompanyLedger:
    """Append-only SHA-256 hash-chained paper company ledger for the owner & founder account."""

    def __init__(self, ledger_root: Path | str | None = None):
        self.dir = Path(ledger_root or C.DEFAULT_LEDGER_DIR) / "company"
        self.dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.dir, 0o700)
        except OSError:
            pass
        self.path = self.dir / "company-paper.jsonl"
        self._lock = threading.Lock()
        # t288u: optional resolver(owner_email) -> {"account_id": str|None, "addresses": {"chains": {...}}|None}; wired by the server to the auth store.
        self.owner_resolver = None

    def _read_rows(self) -> list[dict]:
        if not self.path.exists():
            return []
        rows = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
        return rows

    def verify_chain(self) -> dict:
        rows = self._read_rows()
        prev = "0" * 64
        for idx, r in enumerate(rows):
            if r.get("prev_hash") != prev:
                return {"ok": False, "count": len(rows), "broken_at": idx}
            body = {k: v for k, v in r.items() if k != "hash"}
            h = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
            if h != r.get("hash"):
                return {"ok": False, "count": len(rows), "broken_at": idx}
            prev = h
        return {"ok": True, "count": len(rows), "tip": prev}

    def _append(self, entry: dict) -> dict:
        rows = self._read_rows()
        prev = rows[-1]["hash"] if rows else ("0" * 64)
        rec = {"seq": len(rows) + 1, "at": _now(), "mode": C.MODE, "owner": C.owner_email(), "prev_hash": prev, **entry}
        rec["hash"] = hashlib.sha256(json.dumps(rec, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, sort_keys=True) + "\n")
        return rec

    def _state(self) -> dict:
        rows = self._read_rows()
        balances = {b: Decimal(0) for b in BUCKETS}
        portfolio = {slot["slot"]: Decimal(0) for slot in PC.ENCREAZE_RESERVES_PORTFOLIO}
        allocations = {
            "principal_protection_reserves_usd": Decimal(0),
            "owner_usdc_allocation_usd": Decimal(0),
            "owner_btc_allocation_usd": Decimal(0),
            "owner_revenue_attributed_usd": Decimal(0),
        }
        with localcontext(wide_context()):
            for r in rows:
                kind = r.get("kind")
                amt = Decimal(str(r.get("amount_usd", "0")))
                if kind == "deposit":
                    b = r["bucket"]
                    balances[b] += amt
                    if b == "encreaze_reserves" and r.get("slot") in portfolio:
                        portfolio[r["slot"]] += amt
                    allocations["owner_revenue_attributed_usd"] += amt
                elif kind == "withdraw":
                    b = r["bucket"]
                    balances[b] -= amt
                    if b == "encreaze_reserves" and r.get("slot") in portfolio:
                        portfolio[r["slot"]] = max(Decimal(0), portfolio[r["slot"]] - amt)
                elif kind == "transfer":
                    balances[r["from_bucket"]] -= amt
                    if r["to_bucket"] in balances:
                        balances[r["to_bucket"]] += amt
                elif kind == "distribute_yield":
                    s_res = Decimal(str(r["to_reserves_usd"]))
                    s_usdc = Decimal(str(r["to_owner_usdc_usd"]))
                    s_btc = Decimal(str(r["to_owner_btc_usd"]))
                    balances["principal_protection_reserves"] += s_res
                    allocations["principal_protection_reserves_usd"] += s_res
                    allocations["owner_usdc_allocation_usd"] += s_usdc
                    allocations["owner_btc_allocation_usd"] += s_btc
                    allocations["owner_revenue_attributed_usd"] += (s_res + s_usdc + s_btc)
        return {"balances": balances, "portfolio": portfolio, "allocations": allocations, "rows": rows}

    def owner_connection(self) -> dict:
        """t288u: connect the contract owner shares to the configured owner account (ENCREAZE_OWNER_EMAIL) and its receiving addresses.
        Treasury addresses from ENCREAZE_TREASURY_* win; otherwise the owner account's own generated receiving address for that chain is used."""
        email = C.owner_email()
        info = None
        if callable(self.owner_resolver):
            try:
                info = self.owner_resolver(email)
            except Exception:
                info = None
        info = info if isinstance(info, dict) else {}
        chains = dict(((info.get("addresses") or {}).get("chains")) or {})
        registered = bool(info.get("account_id"))

        def pick(treasury: str, chain: str) -> dict:
            if treasury:
                return {"address": treasury, "source": "configured treasury address (ENCREAZE_TREASURY_*)", "chain": chain}
            if chains.get(chain):
                return {"address": chains[chain], "source": "owner account generated receiving address", "chain": chain}
            return {"address": "", "source": "not configured (owner account not registered and no treasury address set)", "chain": chain}

        dest = {
            "owner_sol": pick(C.treasury_sol_address(), "solana"),
            "owner_usdc": pick(C.treasury_usdc_address(), "solana"),
            "owner_btc": pick(C.treasury_btc_address(), "bitcoin"),
        }
        return {
            "owner_email": email,
            "owner_account_registered": registered,
            "owner_account_id": info.get("account_id") or None,
            "connected": registered,
            "owner_account_receiving_addresses": chains,
            "destinations": dest,
            "note": "Owner shares of every contract interest allocation are attributed to the owner account configured by ENCREAZE_OWNER_EMAIL. "
                    "Paper accounting only: nothing is signed, sent, or broadcast.",
        }

    def contract_interest_allocations(self) -> dict:
        conn = self.owner_connection()
        rules = []
        for r in CONTRACT_INTEREST_RULES:
            shares = []
            for sh in r["shares"]:
                d = dict(sh)
                if sh["recipient"] in conn["destinations"]:
                    d["address"] = conn["destinations"][sh["recipient"]]["address"]
                    d["address_source"] = conn["destinations"][sh["recipient"]]["source"]
                    d["connected_owner_account"] = conn["owner_email"]
                    d["connected_owner_account_id"] = conn["owner_account_id"]
                shares.append(d)
            rules.append({**{k: v for k, v in r.items() if k != "shares"}, "shares": shares,
                          "total_pct": str(sum(Decimal(x["pct"]) for x in r["shares"]))})
        return {"rules": rules, "owner_connection": conn}

    def transfer_address_options(self) -> list[dict]:
        conn = self.owner_connection()
        opts = []
        for key, label in (("owner_usdc", "Owner treasury Solana $USDC"), ("owner_btc", "Owner treasury $BTC"), ("owner_sol", "Owner treasury Solana $SOL")):
            d = conn["destinations"][key]
            if d["address"] and d["source"].startswith("configured"):
                opts.append({"label": label, "chain": d["chain"], "address": d["address"], "source": "treasury"})
        for chain, addr in sorted(conn["owner_account_receiving_addresses"].items()):
            if chain in ADDRESS_CHAINS and addr:
                opts.append({"label": f"Owner account {chain} receiving address", "chain": chain, "address": addr, "source": "owner_account"})
        seen, out = set(), []
        for o in opts:
            k = (o["chain"], o["address"])
            if k not in seen:
                seen.add(k)
                out.append(o)
        return out

    def overview(self) -> dict:
        with self._lock:
            st = self._state()
            chain = self.verify_chain()
        b = st["balances"]
        total = sum(b.values(), Decimal(0))
        _conn = self.owner_connection()
        return {
            "mode": C.MODE,
            "owner_and_founder": C.owner_email(),
            "revenue_attribution_email": C.owner_email(),
            "live_trading": False,
            "visa_and_banking_status": "NOT CONNECTED — Visa ledger, bank/ACH/wire transfers, and debit card rails are not connected and not simulated.",
            "visa_adapter": VISA.status(),
            "buckets": {
                k: {"id": k, "label": BUCKET_LABELS[k], "balance_usd": fmt_wide(b[k], 6)}
                for k in BUCKETS
            },
            "total_company_paper_usd": fmt_wide(total, 6),
            "encreaze_reserves_portfolio": [
                {**slot, "paper_balance_usd": fmt_wide(st["portfolio"][slot["slot"]], 6)}
                for slot in PC.ENCREAZE_RESERVES_PORTFOLIO
            ],
            "yield_distribution_rule": {
                "principal_protection_reserves_pct": "50",
                "owner_usdc_pct": "25",
                "owner_usdc_address": _conn["destinations"]["owner_usdc"]["address"],
                "owner_btc_pct": "25",
                "owner_btc_address": _conn["destinations"]["owner_btc"]["address"],
                "connected_owner_account": _conn["owner_email"],
            },
            "cumulative_allocations": {k: fmt_wide(v, 6) for k, v in st["allocations"].items()},
            "ledger": chain,
            "recent_entries": st["rows"][-20:],
            "contract_interest_allocations": self.contract_interest_allocations(),
            "transfer_address_options": self.transfer_address_options(),
            "transfer_address_chains": [{"chain": c, "asset": a} for c, a in ADDRESS_CHAINS.items()],
            "transfer_history": [r for r in st["rows"] if r.get("kind") == "transfer"][-20:],
        }

    def action(self, body: dict) -> dict:
        kind = str(body.get("action") or "").strip().lower()
        if kind not in ("deposit", "withdraw", "transfer"):
            raise CompanyError(400, "BAD_ACTION", "action must be deposit, withdraw, or transfer")
        try:
            amt = parse_wide(body.get("amount_usd"), "amount_usd", allow_zero=False, allow_negative=False)
        except ValueError as e:
            raise CompanyError(400, "BAD_AMOUNT", str(e)) from None
        note = str(body.get("note") or "")[:160]
        slot = body.get("slot")
        valid_slots = {s["slot"] for s in PC.ENCREAZE_RESERVES_PORTFOLIO}
        if slot is not None and slot != "" and slot not in valid_slots:
            raise CompanyError(400, "BAD_SLOT", f"slot must be one of {sorted(valid_slots)}")

        with self._lock:
            st = self._state()
            b = st["balances"]
            if kind in ("deposit", "withdraw"):
                bucket = str(body.get("bucket") or "").strip()
                if bucket not in BUCKETS:
                    raise CompanyError(400, "BAD_BUCKET", f"bucket must be one of {list(BUCKETS)}")
                if kind == "withdraw" and b[bucket] < amt:
                    raise CompanyError(422, "INSUFFICIENT_PAPER_BALANCE", f"insufficient paper balance in {bucket} (have {fmt_wide(b[bucket], 6)} USD)")
                rec = self._append({"kind": kind, "bucket": bucket, "slot": slot or None, "amount_usd": fmt_wide(amt, 8), "note": note})
            else:
                src = str(body.get("from_bucket") or "").strip()
                dst = str(body.get("to_bucket") or "").strip()
                address_to = str(body.get("address_to") or "").strip()
                chain = str(body.get("address_chain") or body.get("chain") or "").strip().lower()
                if src not in BUCKETS:
                    raise CompanyError(400, "BAD_BUCKET", f"from_bucket must be one of {list(BUCKETS)}")
                extra = {}
                if address_to:
                    # t288u: "Address to" destination. With to_bucket empty / "address", the paper amount leaves from_bucket to that onchain address.
                    if chain in ("", "auto"):
                        found = detect_chains(address_to)
                        if not found:
                            raise CompanyError(422, "BAD_ADDRESS_TO", "address_to is not a valid address for any supported chain")
                        chain = found[0]
                    if chain not in ADDRESS_CHAINS:
                        raise CompanyError(400, "BAD_CHAIN", f"address_chain must be one of {sorted(ADDRESS_CHAINS)}")
                    if not validate_destination_address(chain, address_to):
                        raise CompanyError(422, "BAD_ADDRESS_TO", f"address_to is not a valid {chain} address")
                    if dst in ("", "address", "external_address"):
                        dst = "external_address"
                    elif dst not in BUCKETS or dst == src:
                        raise CompanyError(400, "BAD_BUCKET", f"to_bucket must be empty (address only) or a distinct value in {list(BUCKETS)}")
                    extra = {"address_to": address_to, "address_chain": chain, "address_asset": ADDRESS_CHAINS[chain],
                             "destination_type": "onchain_address" if dst == "external_address" else "internal_bucket_and_address",
                             "sent": False, "signed": False, "broadcast": False}
                else:
                    if dst not in BUCKETS or dst == src:
                        raise CompanyError(400, "BAD_BUCKET", f"from_bucket and to_bucket must be distinct values in {list(BUCKETS)} (or give address_to)")
                    extra = {"address_to": None, "destination_type": "internal_bucket"}
                if b[src] < amt:
                    raise CompanyError(422, "INSUFFICIENT_PAPER_BALANCE", f"insufficient paper balance in {src} (have {fmt_wide(b[src], 6)} USD)")
                rec = self._append({"kind": "transfer", "from_bucket": src, "to_bucket": dst, "amount_usd": fmt_wide(amt, 8), "note": note, **extra})
        return {"recorded": True, "entry": rec, "overview": self.overview()}

    def distribute_yield(self, body: dict) -> dict:
        """Record paper interest/dividend distribution: 50% principal protection reserves, 25% USDC address, 25% BTC address."""
        try:
            amt = parse_wide(body.get("amount_usd"), "amount_usd", allow_zero=False, allow_negative=False)
        except ValueError as e:
            raise CompanyError(400, "BAD_AMOUNT", str(e)) from None
        note = str(body.get("note") or "encreazeReserves paper yield distribution")[:160]
        _c = self.owner_connection()
        with localcontext(wide_context()):
            to_res = amt * Decimal("0.50")
            to_usdc = amt * Decimal("0.25")
            to_btc = amt - to_res - to_usdc
        with self._lock:
            rec = self._append({
                "kind": "distribute_yield",
                "amount_usd": fmt_wide(amt, 8),
                "to_reserves_usd": fmt_wide(to_res, 8),
                "to_owner_usdc_usd": fmt_wide(to_usdc, 8),
                "to_owner_usdc_address": _c["destinations"]["owner_usdc"]["address"],
                "to_owner_btc_usd": fmt_wide(to_btc, 8),
                "to_owner_btc_address": _c["destinations"]["owner_btc"]["address"],
                "owner_account": _c["owner_email"],
                "owner_account_id": _c["owner_account_id"],
                "owner_account_connected": _c["connected"],
                "note": note,
            })
        return {"recorded": True, "entry": rec, "overview": self.overview()}

    def ledger(self, limit: int = 100) -> dict:
        with self._lock:
            rows = self._read_rows()
            chain = self.verify_chain()
        return {"mode": C.MODE, "owner": C.owner_email(), "chain": chain, "entries": rows[-max(1, min(limit, 500)):]}
