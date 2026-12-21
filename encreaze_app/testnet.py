"""t244u: real TESTNET engine for Stellar Testnet, Solana Devnet and Ethereum Sepolia.

TESTNET + PAPER ONLY. Mainnet is hard-blocked: every network name other than the three testnets is refused (MAINNET_BLOCKED), the RPC allow-list
holds testnet endpoints only, and the EVM chain id must be 11155111 (Sepolia) before anything is signed. Nothing here touches mainnet, real money,
Visa (NOT CONNECTED) or user keys. Transactions are signed only by the ephemeral TESTNET_ONLY_ZERO_VALUE desk keys (testnet_keys.py).

Every result (confirmed transaction, faucet failure, unfunded chain) is recorded in the SQLite database exactly as the chain / RPC reported it.
A transaction hash is only stored when a node returned it."""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal, InvalidOperation

from . import testnet_keys as TK
from .db import now_iso
from .noncustodial import b58decode, b58encode, keccak256

MODE = "PAPER+TESTNET"
UA = "ENCREAZE-testnet/1 (paper+testnet; local)"
TIMEOUT = 25

STELLAR_HORIZON = "https://horizon-testnet.stellar.org"
STELLAR_FRIENDBOT = "https://friendbot.stellar.org"
STELLAR_PASSPHRASE = "Test SDF Network ; September 2015"
SOLANA_DEVNET = "https://api.devnet.solana.com"
SEPOLIA_RPCS = ("https://ethereum-sepolia-rpc.publicnode.com", "https://sepolia.drpc.org", "https://1rpc.io/sepolia")
SEPOLIA_CHAIN_ID = 11155111

CHAINS = {
    "stellar": {"network": "testnet", "label": "Stellar Testnet", "asset": "XLM"},
    "solana": {"network": "devnet", "label": "Solana Devnet", "asset": "SOL"},
    "ethereum": {"network": "sepolia", "label": "Ethereum Sepolia", "asset": "ETH"},
}
CHAIN_ALIASES = {"stellar": "stellar", "stellar-testnet": "stellar", "xlm": "stellar", "solana": "solana", "solana-devnet": "solana", "devnet": "solana",
                 "sol": "solana", "ethereum": "ethereum", "sepolia": "ethereum", "ethereum-sepolia": "ethereum", "eth": "ethereum", "evm": "ethereum"}
TESTNET_NETWORK_NAMES = {"", "testnet", "devnet", "sepolia", "stellar-testnet", "solana-devnet", "ethereum-sepolia"}


class TestnetError(Exception):
    def __init__(self, status: int, code: str, message: str, extra: dict | None = None):
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra or {}


def guard_network(body_or_query) -> None:
    """Refuse mainnet (or any network that is not one of the three testnets) with 403 MAINNET_BLOCKED."""
    src = body_or_query or {}
    for key in ("network", "cluster", "env", "environment"):
        v = src.get(key)
        if isinstance(v, list):
            v = v[0] if v else None
        if v is None:
            continue
        if str(v).strip().lower() not in TESTNET_NETWORK_NAMES:
            raise TestnetError(403, "MAINNET_BLOCKED", f"{key}={str(v)[:30]!r} refused: ENCREAZE testnet operations run on Stellar Testnet, Solana Devnet and "
                               "Ethereum Sepolia only. Mainnet and real-money live trading are BLOCKED.")
    for key in ("mainnet", "live", "live_trading"):
        v = src.get(key)
        if isinstance(v, list):
            v = v[0] if v else None
        if v is not None and str(v).strip().lower() in ("1", "true", "yes", "on", "mainnet"):
            raise TestnetError(403, "MAINNET_BLOCKED", f"{key} refused: mainnet and real-money live trading are BLOCKED (TESTNET + PAPER only).")
    ch = src.get("chain")
    if isinstance(ch, list):
        ch = ch[0] if ch else None
    if ch is not None and "mainnet" in str(ch).lower():
        raise TestnetError(403, "MAINNET_BLOCKED", "mainnet chain refused: mainnet and real-money live trading are BLOCKED.")


def norm_chain(ch) -> str:
    c = CHAIN_ALIASES.get(str(ch or "").strip().lower())
    if not c:
        raise TestnetError(400, "BAD_CHAIN", "chain must be one of stellar (Stellar Testnet), solana (Solana Devnet), ethereum (Ethereum Sepolia)")
    return c


# ---- HTTP --------------------------------------------------------------------------------------------------------------------------------
def _http(url: str, method: str = "GET", payload=None, timeout: int = TIMEOUT) -> tuple[int, object, float]:
    data = None
    headers = {"User-Agent": UA, "Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            status = r.status
    except urllib.error.HTTPError as e:
        raw = e.read()
        status = e.code
    ms = (time.perf_counter() - t0) * 1000
    try:
        body = json.loads(raw.decode("utf-8", "replace")) if raw else None
    except ValueError:
        body = raw.decode("utf-8", "replace")[:500]
    return status, body, ms


def rpc(url: str, method: str, params=None, timeout: int = TIMEOUT) -> tuple[dict, float]:
    status, body, ms = _http(url, "POST", {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or []}, timeout)
    if not isinstance(body, dict):
        return {"error": {"code": status, "message": f"HTTP {status}: non-JSON response"}}, ms
    if status >= 400 and "error" not in body:
        body["error"] = {"code": status, "message": f"HTTP {status}"}
    if status == 429 and isinstance(body.get("error"), dict):
        body["error"]["http_status"] = 429
    return body, ms


def sepolia_rpc(method: str, params=None) -> tuple[dict, str, float]:
    last = ({"error": {"message": "no Sepolia RPC tried"}}, SEPOLIA_RPCS[0], 0.0)
    for url in SEPOLIA_RPCS:
        try:
            body, ms = rpc(url, method, params)
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = ({"error": {"message": f"{type(e).__name__}: {e}"[:200]}}, url, 0.0)
            continue
        if "result" in body:
            return body, url, ms
        last = (body, url, ms)
    return last


def _hx(n: int) -> str:
    return hex(int(n))


def _int(h) -> int:
    return int(h, 16) if isinstance(h, str) else int(h)


# ---- RLP (Ethereum) ----------------------------------------------------------------------------------------------------------------------
def _rlp_len(n: int, off: int) -> bytes:
    if n < 56:
        return bytes([off + n])
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([off + 55 + len(b)]) + b


def rlp(x) -> bytes:
    if isinstance(x, list):
        p = b"".join(rlp(i) for i in x)
        return _rlp_len(len(p), 0xC0) + p
    if isinstance(x, int):
        x = b"" if x == 0 else x.to_bytes((x.bit_length() + 7) // 8, "big")
    if isinstance(x, str):
        x = x.encode()
    if len(x) == 1 and x[0] < 0x80:
        return x
    return _rlp_len(len(x), 0x80) + x


def rlp_decode(b: bytes, i: int = 0):
    p = b[i]
    if p < 0x80:
        return b[i:i + 1], i + 1
    if p < 0xB8:
        n = p - 0x80
        return b[i + 1:i + 1 + n], i + 1 + n
    if p < 0xC0:
        ll = p - 0xB7
        n = int.from_bytes(b[i + 1:i + 1 + ll], "big")
        return b[i + 1 + ll:i + 1 + ll + n], i + 1 + ll + n
    if p < 0xF8:
        n, j = p - 0xC0, i + 1
    else:
        ll = p - 0xF7
        n = int.from_bytes(b[i + 1:i + 1 + ll], "big")
        j = i + 1 + ll
    out, end = [], j + n
    while j < end:
        it, j = rlp_decode(b, j)
        out.append(it)
    return out, end


# ---- Stellar XDR (minimal: native payment, v1 envelope) -----------------------------------------------------------------------------------
def _pad4(b: bytes) -> bytes:
    return b + b"\x00" * ((4 - len(b) % 4) % 4)


def stellar_payment_tx(source_pub: bytes, dest_pub: bytes, seq: int, stroops: int, fee: int, memo: str | None = None) -> bytes:
    tx = struct.pack(">i", 0) + source_pub                        # MuxedAccount: KEY_TYPE_ED25519 + key
    tx += struct.pack(">I", fee)
    tx += struct.pack(">q", seq)
    tx += struct.pack(">i", 0)                                    # Preconditions: PRECOND_NONE
    if memo:
        m = memo.encode()[:28]
        tx += struct.pack(">i", 1) + struct.pack(">I", len(m)) + _pad4(m)   # MEMO_TEXT
    else:
        tx += struct.pack(">i", 0)
    tx += struct.pack(">I", 1)                                    # 1 operation
    tx += struct.pack(">i", 0)                                    # op source: none
    tx += struct.pack(">i", 1)                                    # PAYMENT
    tx += struct.pack(">i", 0) + dest_pub                         # destination
    tx += struct.pack(">i", 0)                                    # ASSET_TYPE_NATIVE
    tx += struct.pack(">q", stroops)
    tx += struct.pack(">i", 0)                                    # ext
    return tx


def stellar_envelope(tx: bytes, signers: list) -> tuple[bytes, str]:
    tx_hash = hashlib.sha256(hashlib.sha256(STELLAR_PASSPHRASE.encode()).digest() + struct.pack(">i", 2) + tx).digest()
    env = struct.pack(">i", 2) + tx + struct.pack(">I", len(signers))
    for seed, pub in signers:
        env += pub[-4:] + struct.pack(">I", 64) + TK.ed25519_sign(seed, tx_hash)
    return env, tx_hash.hex()


# ---- engine ------------------------------------------------------------------------------------------------------------------------------
class TestnetEngine:
    def __init__(self, db, keys_path=None, ledger_root=None, accounts_file=None):
        self.db = db
        self.keys_path = keys_path
        self.ledger_root = ledger_root
        self.accounts_file = accounts_file
        self.lock = threading.RLock()            # guards only fast local state (the in-memory quote table)
        # t248u (audit M-1): one lock per testnet chain serialises that chain's desk nonce / sequence use. It is never the shared self.lock, so a
        # multi-second RPC submission / confirmation wait on one chain cannot stall quote or other-chain requests.
        self.chain_locks = {c: threading.RLock() for c in CHAINS}
        self._caller = threading.local()          # t248u (audit M-2): account_id of the caller whose faucet / trade is being recorded
        self._quotes: dict = {}

    # keys / addresses (public only leaves this class)
    def keys(self) -> dict:
        return TK.load_or_create_keys(self.keys_path)

    def addresses(self) -> dict:
        return TK.public_addresses(self.keys_path)

    # ---- nodes ----
    def probe_nodes(self) -> list:
        out = []
        # Stellar
        try:
            st, body, ms = _http(STELLAR_HORIZON + "/ledgers?order=desc&limit=1")
            rec = body["_embedded"]["records"][0] if st == 200 and isinstance(body, dict) else None
            if rec:
                out.append(self.db.upsert_node("stellar-testnet-horizon", "stellar", "testnet", STELLAR_HORIZON, "online", int(rec["sequence"]), round(ms, 1),
                                               "Public Global Stellar Network ; September 2015" and "testnet", None))
                out[-1]["latest_ledger_closed_at"] = rec.get("closed_at")
                out[-1]["latest_ledger_hash"] = rec.get("hash")
                out[-1]["protocol_version"] = rec.get("protocol_version")
            else:
                out.append(self.db.upsert_node("stellar-testnet-horizon", "stellar", "testnet", STELLAR_HORIZON, "error", None, round(ms, 1), "testnet", f"HTTP {st}"))
        except (urllib.error.URLError, TimeoutError, OSError, KeyError, ValueError) as e:
            out.append(self.db.upsert_node("stellar-testnet-horizon", "stellar", "testnet", STELLAR_HORIZON, "unreachable", None, None, "testnet", f"{type(e).__name__}: {e}"[:200]))
        # Solana
        try:
            h, ms1 = rpc(SOLANA_DEVNET, "getHealth")
            s, ms2 = rpc(SOLANA_DEVNET, "getSlot")
            v, _ = rpc(SOLANA_DEVNET, "getVersion")
            g, _ = rpc(SOLANA_DEVNET, "getGenesisHash")
            ok = "result" in s
            row = self.db.upsert_node("solana-devnet", "solana", "devnet", SOLANA_DEVNET, "online" if ok and h.get("result") == "ok" else ("degraded" if ok else "error"),
                                      int(s["result"]) if ok else None, round((ms1 + ms2) / 2, 1), (g.get("result") or "")[:12] or None,
                                      None if ok else json.dumps(s.get("error"))[:200])
            row["getHealth"] = h.get("result", h.get("error"))
            row["getSlot"] = s.get("result", s.get("error"))
            row["getVersion"] = v.get("result", v.get("error"))
            row["genesis_hash"] = g.get("result")
            out.append(row)
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            out.append(self.db.upsert_node("solana-devnet", "solana", "devnet", SOLANA_DEVNET, "unreachable", None, None, None, f"{type(e).__name__}: {e}"[:200]))
        # Sepolia
        try:
            cid, url, ms1 = sepolia_rpc("eth_chainId")
            bn, _, ms2 = sepolia_rpc("eth_blockNumber")
            gp, _, _ = sepolia_rpc("eth_gasPrice")
            ok = "result" in cid and "result" in bn
            chain_id = _int(cid["result"]) if "result" in cid else None
            status = "online" if ok and chain_id == SEPOLIA_CHAIN_ID else ("wrong_chain" if ok else "error")
            if not ok and "OSError" in json.dumps(cid.get("error") or {}) or (not ok and any(x in json.dumps(cid.get("error") or {}) for x in ("URLError", "TimeoutError", "ConnectionError"))):
                status = "unreachable"
            row = self.db.upsert_node("ethereum-sepolia", "ethereum", "sepolia", url, status, _int(bn["result"]) if "result" in bn else None, round((ms1 + ms2) / 2, 1),
                                      chain_id, None if status == "online" else json.dumps(cid.get("error") or bn.get("error"))[:200])
            row["eth_chainId"] = cid.get("result", cid.get("error"))
            row["eth_blockNumber"] = bn.get("result", bn.get("error"))
            row["eth_gasPrice_wei"] = _int(gp["result"]) if "result" in gp else gp.get("error")
            out.append(row)
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            out.append(self.db.upsert_node("ethereum-sepolia", "ethereum", "sepolia", SEPOLIA_RPCS[0], "unreachable", None, None, None, f"{type(e).__name__}: {e}"[:200]))
        return out

    # ---- balances ----
    def stellar_account(self, addr: str) -> dict:
        st, body, _ = _http(f"{STELLAR_HORIZON}/accounts/{addr}")
        if st == 404:
            return {"exists": False, "xlm": "0", "sequence": None}
        if st != 200 or not isinstance(body, dict):
            return {"exists": None, "error": f"HTTP {st}"}
        xlm = next((b["balance"] for b in body.get("balances", []) if b.get("asset_type") == "native"), None)
        return {"exists": True, "xlm": xlm, "sequence": body.get("sequence")}

    def solana_balance(self, addr: str) -> dict:
        b, _ = rpc(SOLANA_DEVNET, "getBalance", [addr, {"commitment": "confirmed"}])
        if "result" not in b:
            return {"lamports": None, "error": b.get("error")}
        lam = int(b["result"]["value"])
        return {"lamports": lam, "sol": str(Decimal(lam) / Decimal(10**9)), "slot": b["result"].get("context", {}).get("slot")}

    def sepolia_balance(self, addr: str) -> dict:
        b, url, _ = sepolia_rpc("eth_getBalance", [addr, "latest"])
        n, _, _ = sepolia_rpc("eth_getTransactionCount", [addr, "latest"])
        if "result" not in b:
            return {"wei": None, "error": b.get("error")}
        wei = _int(b["result"])
        return {"wei": wei, "eth": str(Decimal(wei) / Decimal(10**18)), "nonce": _int(n["result"]) if "result" in n else None, "rpc": url}

    def desk_accounts(self) -> dict:
        a = self.addresses()
        res = {}
        try:
            res["stellar"] = {"network": "Stellar Testnet", "source": a["stellar_source"], "source_balance": self.stellar_account(a["stellar_source"]),
                              "destination": a["stellar_destination"], "destination_balance": self.stellar_account(a["stellar_destination"])}
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            res["stellar"] = {"network": "Stellar Testnet", "source": a.get("stellar_source"), "error": f"{type(e).__name__}"}
        try:
            res["solana"] = {"network": "Solana Devnet", "desk": a["solana_desk"], "desk_balance": self.solana_balance(a["solana_desk"]),
                             "recipient": a["solana_recipient"]}
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            res["solana"] = {"network": "Solana Devnet", "desk": a.get("solana_desk"), "error": f"{type(e).__name__}"}
        try:
            res["ethereum"] = {"network": "Ethereum Sepolia", "desk": a["sepolia_desk"], "desk_balance": self.sepolia_balance(a["sepolia_desk"]),
                               "recipient": a["sepolia_recipient"]}
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            res["ethereum"] = {"network": "Ethereum Sepolia", "desk": a.get("sepolia_desk"), "error": f"{type(e).__name__}"}
        for v in res.values():
            v["key_label"] = TK.LABEL
            v["custody"] = "ephemeral testnet-only desk signer held by the local server (0600 file); user accounts stay noncustodial"
        return res

    def _register_desk_senders(self) -> dict:
        a = self.addresses()
        for chain, key in (("stellar", "stellar_source"), ("stellar", "stellar_destination"), ("solana", "solana_desk"), ("ethereum", "sepolia_desk")):
            self.db.upsert_sender(a[key], chain, account_id="testnet-desk", verified=False,
                                  metadata={"role": "ephemeral testnet desk " + key, "label": TK.LABEL}, touch=False)
        return a

    # ---- msg.sender backfill ----
    def backfill_senders(self) -> dict:
        """Idempotently index public addresses already on file: browser-registered noncustodial wallets (ownership-signature verified),
        connected public wallet addresses from users.json (address entry: not signature-verified), and the testnet desk addresses."""
        from pathlib import Path
        added = {"registered_verified": 0, "connected": 0}
        acct_dir = Path(self.accounts_file).parent if self.accounts_file else None
        if acct_dir is not None:
            pw = acct_dir / "public-wallets.json"
            if pw.exists():
                try:
                    d = json.loads(pw.read_text() or "{}")
                except ValueError:
                    d = {}
                for aid, w in (d.get("wallets") or {}).items():
                    proof = w.get("proof") or {}
                    for row in w.get("addresses") or []:
                        if row.get("role") != "chain":
                            continue
                        before = self.db.sender(row["address"])
                        self.db.upsert_sender(row["address"], row.get("chain") or row.get("kind"), account_id=aid, verified=bool(proof),
                                              metadata={"source": "noncustodial registry (public-wallets.json)", "proof_alg": proof.get("alg"),
                                                        "proof_verified_at": proof.get("verified_at"), "path": row.get("path")}, touch=False)
                        added["registered_verified"] += 0 if before else 1
            try:
                users = json.loads(Path(self.accounts_file).read_text() or "{}").get("users", {})
            except (ValueError, OSError):
                users = {}
            for u in users.values():
                aid = str(u.get("id") or "")
                wallets = u.get("wallets")
                if wallets is None and isinstance(u.get("wallets_zpe"), dict):
                    try:
                        from .encryption import AtRestCipher
                        wallets = AtRestCipher(acct_dir).decrypt_json(u["wallets_zpe"], aad="encreaze:wallets:" + aid)
                    except Exception:  # noqa: BLE001
                        wallets = {}
                for chain, w in (wallets or {}).items():
                    if isinstance(w, dict) and w.get("address"):
                        before = self.db.sender(w["address"])
                        self.db.upsert_sender(w["address"], chain, account_id=aid, verified=False,
                                              metadata={"source": "connected public address (users.json)", "method": w.get("method")}, touch=False)
                        added["connected"] += 0 if before else 1
        self._register_desk_senders()
        self.index_ledgers()
        return added

    def note_account_wallets(self, account_id: str, personal: dict | None, connected: dict | None) -> None:
        """Keep msg_senders current after a wallet registration / verification / connection (public addresses only)."""
        try:
            if personal:
                proof = personal.get("proof") or {}
                for c in personal.get("chain_addresses") or []:
                    self.db.upsert_sender(c["address"], c.get("chain"), account_id=account_id, verified=bool(proof),
                                          metadata={"source": "noncustodial registry", "proof_verified_at": proof.get("verified_at"), "path": c.get("path")})
            for chain, w in (connected or {}).items():
                if isinstance(w, dict) and w.get("address"):
                    self.db.upsert_sender(w["address"], chain, account_id=account_id, verified=False, metadata={"source": "connected public address"})
        except Exception:  # noqa: BLE001  (indexing must never break the wallet route)
            pass

    def index_ledgers(self) -> int:
        from pathlib import Path
        root = Path(self.ledger_root) if self.ledger_root else None
        if root is None or not root.exists():
            return 0
        n = 0
        for f in sorted(root.glob("*.jsonl")):
            n += self.db.index_ledger_file("local", f.name, f)
        acc = root / "accounts"
        if acc.exists():
            for d in sorted(p for p in acc.iterdir() if p.is_dir()):
                sender = self._solana_sender_for(d.name)
                for f in sorted(d.glob("*.jsonl")):
                    n += self.db.index_ledger_file(d.name, f.name, f, sender)
        comp = root / "company"
        if comp.exists():
            for f in sorted(comp.glob("*.jsonl")):
                n += self.db.index_ledger_file("company", f.name, f)
        return n

    def _solana_sender_for(self, account_id: str) -> str | None:
        rows = self.db.senders(account_id=account_id, chain="solana")
        return rows[0]["sender_address"] if rows else None

    # ---- faucet ----
    def _who(self) -> str:
        return getattr(self._caller, "account_id", None) or "testnet-desk"

    def _record(self, rec: dict) -> dict:
        rec = dict(rec)
        rec.setdefault("account_id", self._who())
        return self.db.record_tx(rec)

    def _chain_lock(self, chain: str):
        lk = self.chain_locks.get(chain)
        if lk is None:
            lk = self.chain_locks[chain] = threading.RLock()
        return lk

    def _attempt(self, chain, sender, recipient, asset, status, note, kind, receipt=None, tx_hash=None, explorer=None, fee=None, block=None, amount=None, quote_id=None):
        rec = {"tx_id": "tn-" + secrets.token_hex(6), "chain": chain, "network": CHAINS[chain]["network"], "msg_sender": sender, "recipient": recipient,
               "asset": asset, "amount": amount, "tx_hash": tx_hash, "explorer_url": explorer, "status": status, "fee_paid": fee, "block_or_slot": block,
               "quote_id": quote_id, "raw_receipt_json": receipt, "kind": kind, "note": note}
        return self._record(rec)

    def faucet(self, chain: str, account_id: str | None = None) -> dict:
        prev = getattr(self._caller, "account_id", None)
        self._caller.account_id = account_id or prev
        try:
            with self._chain_lock(chain):
                return self._faucet(chain)
        finally:
            self._caller.account_id = prev

    def _faucet(self, chain: str) -> dict:
        a = self._register_desk_senders()
        if chain == "stellar":
            results = []
            for key in ("stellar_source", "stellar_destination"):
                addr = a[key]
                acct = self.stellar_account(addr)
                if acct.get("exists"):
                    results.append({"address": addr, "status": "already_funded", "balance_xlm": acct.get("xlm")})
                    continue
                st, body, _ = _http(f"{STELLAR_FRIENDBOT}/?addr={urllib.parse.quote(addr)}", timeout=60)
                h = body.get("hash") if isinstance(body, dict) else None
                ok = st == 200 and h
                if ok:
                    self._record_stellar_hash(h, kind="friendbot_funding", note="Stellar Testnet Friendbot funding")
                else:
                    self._attempt("stellar", None, addr, "XLM", "faucet_failed", f"Friendbot HTTP {st}", "friendbot_funding", receipt=body)
                results.append({"address": addr, "status": "funded" if ok else "failed", "http_status": st, "tx_hash": h,
                                "explorer_url": f"https://stellar.expert/explorer/testnet/tx/{h}" if h else None,
                                "balance_after": self.stellar_account(addr)})
            return {"chain": "stellar", "network": "Stellar Testnet", "faucet": STELLAR_FRIENDBOT, "results": results}
        if chain == "solana":
            addr = a["solana_desk"]
            b, ms = rpc(SOLANA_DEVNET, "requestAirdrop", [addr, 10**9], timeout=40)
            if "result" in b:
                sig = b["result"]
                conf = self._wait_solana(sig)
                rec = self._record_solana_sig(sig, kind="devnet_airdrop", note="Solana Devnet requestAirdrop 1 SOL")
                return {"chain": "solana", "network": "Solana Devnet", "faucet": "requestAirdrop (api.devnet.solana.com)", "status": rec["status"],
                        "signature": sig, "confirmation": conf, "explorer_url": rec["explorer_url"], "balance_after": self.solana_balance(addr)}
            err = b.get("error")
            self._attempt("solana", None, addr, "SOL", "faucet_failed", "Solana Devnet requestAirdrop refused: " + json.dumps(err)[:300], "devnet_airdrop", receipt=b)
            return {"chain": "solana", "network": "Solana Devnet", "faucet": "requestAirdrop (api.devnet.solana.com)", "status": "faucet_failed",
                    "error": err, "balance": self.solana_balance(addr),
                    "note": "the Devnet faucet did not fund the desk address; nothing was faked. Use https://faucet.solana.com (web form) if it stays limited."}
        # sepolia
        addr = a["sepolia_desk"]
        bal = self.sepolia_balance(addr)
        return {"chain": "ethereum", "network": "Ethereum Sepolia", "status": "faucet_requires_human",
                "balance": bal, "desk": addr,
                "note": "Public Sepolia faucets (Google Cloud Web3 faucet, Alchemy, PoW faucet) require a CAPTCHA / sign-in / proof-of-work in a browser. "
                        "ENCREAZE does not bypass CAPTCHAs, so no automatic Sepolia funding is attempted. Fund the desk address by hand if a Sepolia transaction is wanted."}

    # ---- recording helpers that read the chain back ----
    def _record_stellar_hash(self, h: str, kind: str, note: str, quote_id: str | None = None, sender_hint: str | None = None) -> dict:
        tx, ops = None, None
        for _ in range(20):
            st, tx, _ms = _http(f"{STELLAR_HORIZON}/transactions/{h}")
            if st == 200:
                break
            time.sleep(1.5)
        st2, ops, _ = _http(f"{STELLAR_HORIZON}/transactions/{h}/operations")
        op = (ops.get("_embedded", {}).get("records") or [{}])[0] if isinstance(ops, dict) else {}
        existing = self.db.tx_by_hash("stellar", h)
        ok = isinstance(tx, dict) and tx.get("successful") is True
        sender = (tx or {}).get("source_account") if isinstance(tx, dict) else sender_hint
        rec = {"tx_id": existing["tx_id"] if existing else "tn-" + secrets.token_hex(6), "chain": "stellar", "network": "testnet", "msg_sender": sender,
               "recipient": op.get("to") or op.get("account") or op.get("funder"), "asset": "XLM",
               "amount": op.get("amount") or op.get("starting_balance"), "tx_hash": h, "explorer_url": f"https://stellar.expert/explorer/testnet/tx/{h}",
               "status": "confirmed" if ok else "failed", "fee_paid": (str(Decimal(tx["fee_charged"]) / Decimal(10**7)) + " XLM") if isinstance(tx, dict) and tx.get("fee_charged") else None,
               "block_or_slot": (tx or {}).get("ledger") if isinstance(tx, dict) else None, "quote_id": quote_id,
               "raw_receipt_json": {"transaction": {k: tx.get(k) for k in ("hash", "ledger", "created_at", "source_account", "fee_charged", "max_fee", "operation_count",
                                                                          "successful", "memo", "result_xdr")} if isinstance(tx, dict) else tx,
                                    "operation": {k: op.get(k) for k in ("type", "from", "to", "amount", "asset_type", "starting_balance", "funder", "account")}},
               "kind": kind, "note": note}
        if existing:
            rec["created_at"] = existing["created_at"]
        return self._record(rec)

    def _wait_solana(self, sig: str, tries: int = 30) -> dict:
        for _ in range(tries):
            b, _ = rpc(SOLANA_DEVNET, "getSignatureStatuses", [[sig], {"searchTransactionHistory": True}])
            v = ((b.get("result") or {}).get("value") or [None])[0] if "result" in b else None
            if v and v.get("confirmationStatus") in ("confirmed", "finalized"):
                return v
            time.sleep(2)
        return {"confirmationStatus": "timeout"}

    def _record_solana_sig(self, sig: str, kind: str, note: str, quote_id: str | None = None) -> dict:
        tx = None
        for _ in range(15):
            b, _ = rpc(SOLANA_DEVNET, "getTransaction", [sig, {"encoding": "json", "commitment": "confirmed", "maxSupportedTransactionVersion": 0}])
            tx = b.get("result")
            if tx:
                break
            time.sleep(2)
        keys = (((tx or {}).get("transaction") or {}).get("message") or {}).get("accountKeys") or []
        meta = (tx or {}).get("meta") or {}
        pre, post = meta.get("preBalances") or [], meta.get("postBalances") or []
        amount = None
        if len(post) > 1 and len(pre) > 1:
            amount = str(Decimal(post[1] - pre[1]) / Decimal(10**9))
        existing = self.db.tx_by_hash("solana", sig)
        ok = bool(tx) and meta.get("err") is None
        rec = {"tx_id": existing["tx_id"] if existing else "tn-" + secrets.token_hex(6), "chain": "solana", "network": "devnet",
               "msg_sender": keys[0] if keys else None, "recipient": keys[1] if len(keys) > 1 else None, "asset": "SOL", "amount": amount, "tx_hash": sig,
               "explorer_url": f"https://explorer.solana.com/tx/{sig}?cluster=devnet", "status": "confirmed" if ok else ("failed" if tx else "unconfirmed"),
               "fee_paid": (str(Decimal(meta["fee"]) / Decimal(10**9)) + " SOL") if meta.get("fee") is not None else None, "block_or_slot": (tx or {}).get("slot"),
               "quote_id": quote_id, "raw_receipt_json": {"slot": (tx or {}).get("slot"), "blockTime": (tx or {}).get("blockTime"), "meta": meta,
                                                          "signatures": ((tx or {}).get("transaction") or {}).get("signatures")},
               "kind": kind, "note": note}
        if existing:
            rec["created_at"] = existing["created_at"]
        return self._record(rec)

    # ---- quotes (testnet transfers; no swap venue is wired on these testnets) ----
    def quote(self, chain: str, amount: str) -> dict:
        qid = "tq-" + secrets.token_hex(6)
        q = {"quote_id": qid, "chain": chain, "amount": str(amount), "asset": CHAINS[chain]["asset"], "expires": time.time() + 300}
        with self.lock:
            self._quotes[qid] = q
        return {**q, "expires": None, "expires_in_s": 300, "kind": "testnet native transfer quote (amount in, amount out; no swap)"}

    # ---- trades / transfers ----
    def trade(self, body: dict, account_id: str | None = None) -> dict:
        guard_network(body)
        chain = norm_chain(body.get("chain"))
        action = str(body.get("action") or "transfer").lower()
        if action not in ("transfer", "payment", "swap"):
            raise TestnetError(400, "BAD_ACTION", "action must be transfer or swap")
        if action == "swap":
            qid = body.get("quote_id")
            shown = body.get("displayed_out")
            q = self._quotes.get(str(qid)) if qid else None
            if not q or q["chain"] != chain:
                raise TestnetError(409, "QUOTE_REQUIRED", "a swap needs the quote_id of a quote displayed to you (POST /api/testnet/quote)")
            if shown is None:
                raise TestnetError(409, "QUOTE_MISMATCH", "the displayed quote does not match the stored quote; nothing was sent")
            if str(shown) != q["amount"]:
                try:
                    shown_dec = Decimal(str(shown))
                    quote_dec = Decimal(q["amount"])
                except InvalidOperation:
                    raise TestnetError(400, "BAD_AMOUNT", "displayed_out must be a finite decimal") from None
                if not shown_dec.is_finite():
                    raise TestnetError(400, "BAD_AMOUNT", "displayed_out must be a finite decimal")
                if shown_dec != quote_dec:
                    raise TestnetError(409, "QUOTE_MISMATCH", "the displayed quote does not match the stored quote; nothing was sent")
            if time.time() > q["expires"]:
                raise TestnetError(409, "QUOTE_EXPIRED", "the displayed quote expired; request a new one")
        try:
            amount = Decimal(str(body.get("amount", "1")))
        except InvalidOperation:
            raise TestnetError(400, "BAD_AMOUNT", "amount must be a positive decimal") from None
        if not amount.is_finite() or amount <= 0:
            raise TestnetError(400, "BAD_AMOUNT", "amount must be a positive decimal")
        prev = getattr(self._caller, "account_id", None)
        self._caller.account_id = account_id or prev
        try:
            with self._chain_lock(chain):          # per-chain lock: self.lock is never held across RPC submission / confirmation polling
                if chain == "stellar":
                    return self._stellar_payment(amount, body.get("quote_id"))
                if chain == "solana":
                    return self._solana_transfer(amount, body.get("quote_id"))
                return self._sepolia_transfer(amount, body.get("quote_id"))
        finally:
            self._caller.account_id = prev

    def _stellar_payment(self, amount: Decimal, quote_id) -> dict:
        k = self.keys()
        a = self._register_desk_senders()
        src, dst = a["stellar_source"], a["stellar_destination"]
        acct = self.stellar_account(src)
        stroops = int((amount * Decimal(10**7)).to_integral_value())
        if not acct.get("exists") or Decimal(acct.get("xlm") or "0") < amount + Decimal("1"):
            rec = self._attempt("stellar", src, dst, "XLM", "unfunded", "Stellar Testnet source account is not funded", "payment", amount=str(amount))
            raise TestnetError(409, "TESTNET_UNFUNDED", "the Stellar Testnet desk account is not funded; request Friendbot funding first", {"record": rec})
        seq = int(acct["sequence"]) + 1
        tx = stellar_payment_tx(TK.stellar_decode(src), TK.stellar_decode(dst), seq, stroops, 100, memo="ENCREAZE t244u")
        env, tx_hash = stellar_envelope(tx, [(TK.seed_of(k, "stellar_source"), TK.stellar_decode(src))])
        data = urllib.parse.urlencode({"tx": base64.b64encode(env).decode()}).encode()
        req = urllib.request.Request(STELLAR_HORIZON + "/transactions", data=data, headers={"User-Agent": UA, "Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                body = json.loads(r.read())
                st = r.status
        except urllib.error.HTTPError as e:
            body = json.loads(e.read() or b"{}")
            st = e.code
        if st != 200 or not body.get("hash"):
            rec = self._attempt("stellar", src, dst, "XLM", "failed", f"Horizon submit HTTP {st}", "payment", receipt=body, amount=str(amount))
            raise TestnetError(502, "TESTNET_SUBMIT_FAILED", "Horizon did not accept the Stellar Testnet transaction", {"record": rec})
        h = body["hash"]
        nonce = self.db.bump_nonce(src)
        rec = self._record_stellar_hash(h, "payment", "Stellar Testnet XLM payment between two ephemeral testnet-only desk accounts", quote_id)
        return {"chain": "stellar", "network": "Stellar Testnet", "submitted_hash": h, "local_hash_matches": h == tx_hash, "msg_sender_nonce": nonce,
                "transaction": rec, "balances_after": {"source": self.stellar_account(src), "destination": self.stellar_account(dst)}}

    def _solana_transfer(self, amount: Decimal, quote_id) -> dict:
        from solders.hash import Hash
        from solders.keypair import Keypair
        from solders.message import Message
        from solders.pubkey import Pubkey
        from solders.system_program import TransferParams, transfer
        from solders.transaction import Transaction
        k = self.keys()
        a = self._register_desk_senders()
        kp = Keypair.from_seed(TK.seed_of(k, "solana_desk"))
        src, dst = a["solana_desk"], a["solana_recipient"]
        lamports = int((amount * Decimal(10**9)).to_integral_value())
        bal = self.solana_balance(src)
        bh, _ = rpc(SOLANA_DEVNET, "getLatestBlockhash", [{"commitment": "confirmed"}])
        blockhash = ((bh.get("result") or {}).get("value") or {}).get("blockhash")
        if not blockhash:
            raise TestnetError(502, "RPC_UNAVAILABLE", "Solana Devnet getLatestBlockhash failed", {"error": bh.get("error")})
        ix = transfer(TransferParams(from_pubkey=kp.pubkey(), to_pubkey=Pubkey.from_string(dst), lamports=lamports))
        tx = Transaction.new_signed_with_payer([ix], kp.pubkey(), [kp], Hash.from_string(blockhash))
        raw = base64.b64encode(bytes(tx)).decode()
        if (bal.get("lamports") or 0) < lamports + 5000:
            sim, _ = rpc(SOLANA_DEVNET, "simulateTransaction", [raw, {"encoding": "base64", "sigVerify": True, "commitment": "confirmed"}])
            sval = (sim.get("result") or {}).get("value") if "result" in sim else None
            rec = self._attempt("solana", src, dst, "SOL", "unfunded", "Solana Devnet desk balance is 0 / too low (faucet limited); transaction built, signed and "
                                "simulateTransaction run on Devnet RPC; nothing broadcast", "transfer_simulation", receipt={"simulateTransaction": sim, "blockhash": blockhash,
                                "signed_tx_bytes": len(bytes(tx)), "signature_verified_locally": tx.verify_with_results() == [True] if hasattr(tx, "verify_with_results") else None},
                                amount=str(amount), quote_id=quote_id)
            return {"chain": "solana", "network": "Solana Devnet", "status": "unfunded", "code": "TESTNET_UNFUNDED", "balance": bal,
                    "simulation": {"err": (sval or {}).get("err"), "unitsConsumed": (sval or {}).get("unitsConsumed"), "logs": (sval or {}).get("logs"),
                                   "rpc_error": sim.get("error")},
                    "record": rec, "note": "no transaction was broadcast and no hash is claimed"}
        sb, _ = rpc(SOLANA_DEVNET, "sendTransaction", [raw, {"encoding": "base64", "preflightCommitment": "confirmed"}])
        if "result" not in sb:
            rec = self._attempt("solana", src, dst, "SOL", "failed", "sendTransaction refused", "transfer", receipt=sb, amount=str(amount))
            raise TestnetError(502, "TESTNET_SUBMIT_FAILED", "Solana Devnet refused the transaction", {"record": rec, "error": sb.get("error")})
        sig = sb["result"]
        self._wait_solana(sig)
        nonce = self.db.bump_nonce(src)
        rec = self._record_solana_sig(sig, "transfer", "Solana Devnet SOL transfer between ephemeral testnet-only desk addresses", quote_id)
        return {"chain": "solana", "network": "Solana Devnet", "signature": sig, "msg_sender_nonce": nonce, "transaction": rec, "balance_after": self.solana_balance(src)}

    def build_eip1559(self, priv: bytes, chain_id: int, nonce: int, max_priority: int, max_fee: int, gas: int, to: str, value: int, data: bytes = b"") -> dict:
        if chain_id != SEPOLIA_CHAIN_ID:
            raise TestnetError(403, "MAINNET_BLOCKED", f"chain id {chain_id} is not Ethereum Sepolia (11155111); refused")
        fields = [chain_id, nonce, max_priority, max_fee, gas, bytes.fromhex(to[2:]), value, data, []]
        sighash = keccak256(b"\x02" + rlp(fields))
        r, s, y = TK.secp_sign_digest(priv, sighash)
        raw = b"\x02" + rlp(fields + [y, r, s])
        sender = TK.evm_address(TK.ecrecover(sighash, r, s, y))
        return {"raw": "0x" + raw.hex(), "tx_hash": "0x" + keccak256(raw).hex(), "recovered_msg_sender": sender, "y_parity": y}

    def sepolia_selfcheck(self) -> dict:
        """Read-only Sepolia checks for the desk address: balance, nonce, eth_estimateGas, eth_call, and a locally built + signed EIP-1559 tx whose
        signature is recovered to verify msg.sender. Nothing is broadcast."""
        k = self.keys()
        a = self._register_desk_senders()
        src, dst = a["sepolia_desk"], a["sepolia_recipient"]
        bal = self.sepolia_balance(src)
        cid, url, _ = sepolia_rpc("eth_chainId")
        chain_id = _int(cid["result"]) if "result" in cid else None
        est, _, _ = sepolia_rpc("eth_estimateGas", [{"from": src, "to": dst, "value": "0x1"}])
        est_note = "eth_estimateGas for a 1 wei transfer"
        if "result" not in est:
            est0, _, _ = sepolia_rpc("eth_estimateGas", [{"from": src, "to": dst, "value": "0x0"}])
            err = est.get("error") or {}
            est_note = ("eth_estimateGas for a 1 wei transfer returned an error (" + str(err.get("message") if isinstance(err, dict) else err)[:160] +
                        "); desk balance " + str(bal.get("wei")) + " wei; showing eth_estimateGas for a 0 wei transfer instead")
            est = est0 if "result" in est0 else est
        call, _, _ = sepolia_rpc("eth_call", [{"to": src, "data": "0x"}, "latest"])
        gp, _, _ = sepolia_rpc("eth_gasPrice")
        tip, _, _ = sepolia_rpc("eth_maxPriorityFeePerGas")
        gas = _int(est["result"]) if "result" in est else 21000
        base = _int(gp["result"]) if "result" in gp else 10**9
        prio = _int(tip["result"]) if "result" in tip else 10**9
        built = None
        if chain_id == SEPOLIA_CHAIN_ID:
            built = self.build_eip1559(TK.priv_of(k, "sepolia_desk"), chain_id, bal.get("nonce") or 0, prio, base + prio, gas, dst, 1)
        return {"chain": "ethereum", "network": "Ethereum Sepolia", "rpc": url, "eth_chainId": cid.get("result"), "chain_id_ok": chain_id == SEPOLIA_CHAIN_ID,
                "desk": src, "recipient": dst, "balance": bal,
                "eth_estimateGas": est.get("result", est.get("error")), "eth_estimateGas_note": est_note, "eth_call": call.get("result", call.get("error")),
                "eip1559_built": None if not built else {"type": "0x02", "raw_tx_bytes": (len(built["raw"]) - 2) // 2, "local_tx_hash": built["tx_hash"],
                                                         "recovered_msg_sender": built["recovered_msg_sender"], "msg_sender_matches_desk": built["recovered_msg_sender"].lower() == src.lower(),
                                                         "y_parity": built["y_parity"], "broadcast": False},
                "note": "read-only: the signed transaction is built locally and NOT broadcast" + (" (desk balance is 0: Sepolia faucets need CAPTCHA / sign-in)" if not bal.get("wei") else "")}

    def _sepolia_transfer(self, amount: Decimal, quote_id) -> dict:
        a = self._register_desk_senders()
        src, dst = a["sepolia_desk"], a["sepolia_recipient"]
        chk = self.sepolia_selfcheck()
        bal = chk["balance"]
        wei = int((amount * Decimal(10**18)).to_integral_value())
        if not bal.get("wei") or bal["wei"] < wei + 21000 * 10**9:
            rec = self._attempt("ethereum", src, dst, "ETH", "unfunded", "Ethereum Sepolia desk balance is 0 (Sepolia faucets require CAPTCHA / sign-in); EIP-1559 tx "
                                "built and signed locally, msg.sender recovered; nothing broadcast", "transfer_selfcheck",
                                receipt={k: chk[k] for k in ("eth_chainId", "eth_estimateGas", "eth_call", "eip1559_built", "balance")}, amount=str(amount), quote_id=quote_id)
            return {"chain": "ethereum", "network": "Ethereum Sepolia", "status": "unfunded", "code": "TESTNET_UNFUNDED", "balance": bal, "selfcheck": chk,
                    "record": rec, "note": "no transaction was broadcast and no hash is claimed"}
        k = self.keys()
        cid, _, _ = sepolia_rpc("eth_chainId")
        gp, _, _ = sepolia_rpc("eth_gasPrice")
        tip, _, _ = sepolia_rpc("eth_maxPriorityFeePerGas")
        base, prio = _int(gp["result"]), (_int(tip["result"]) if "result" in tip else 10**9)
        built = self.build_eip1559(TK.priv_of(k, "sepolia_desk"), _int(cid["result"]), bal.get("nonce") or 0, prio, 2 * base + prio, 21000, dst, wei)
        sb, _, _ = sepolia_rpc("eth_sendRawTransaction", [built["raw"]])
        if "result" not in sb:
            rec = self._attempt("ethereum", src, dst, "ETH", "failed", "eth_sendRawTransaction refused", "transfer", receipt=sb, amount=str(amount))
            raise TestnetError(502, "TESTNET_SUBMIT_FAILED", "Sepolia refused the transaction", {"record": rec, "error": sb.get("error")})
        h = sb["result"]
        rcpt = None
        for _ in range(40):
            rb, _, _ = sepolia_rpc("eth_getTransactionReceipt", [h])
            rcpt = rb.get("result")
            if rcpt:
                break
            time.sleep(3)
        nonce = self.db.bump_nonce(src)
        fee = None
        if rcpt:
            fee = str(Decimal(_int(rcpt["gasUsed"]) * _int(rcpt["effectiveGasPrice"])) / Decimal(10**18)) + " ETH"
        rec = self._record({"tx_id": "tn-" + secrets.token_hex(6), "chain": "ethereum", "network": "sepolia", "msg_sender": built["recovered_msg_sender"],
                                 "recipient": dst, "asset": "ETH", "amount": str(amount), "tx_hash": h, "explorer_url": f"https://sepolia.etherscan.io/tx/{h}",
                                 "status": "confirmed" if rcpt and rcpt.get("status") == "0x1" else ("failed" if rcpt else "unconfirmed"), "fee_paid": fee,
                                 "block_or_slot": _int(rcpt["blockNumber"]) if rcpt else None, "quote_id": quote_id, "raw_receipt_json": rcpt, "kind": "transfer",
                                 "note": "Ethereum Sepolia ETH transfer from the ephemeral testnet-only desk key"})
        return {"chain": "ethereum", "network": "Ethereum Sepolia", "tx_hash": h, "msg_sender_nonce": nonce, "transaction": rec}

    # ---- status ----
    def status(self, probe: bool = True) -> dict:
        nodes = self.probe_nodes() if probe else self.db.nodes()
        return {
            "mode": MODE,
            "paper_ledger_mode": "PAPER",
            "mainnet": "BLOCKED",
            "live_trading_real_money": "OFF",
            "visa": "NOT_CONNECTED",
            "networks": [v["label"] for v in CHAINS.values()],
            "nodes": nodes,
            "desk_accounts": self.desk_accounts(),
            "confirmed_transactions": self.db.confirmed_counts(),
            "db": {k: v for k, v in self.db.status().items() if k in ("engine", "journal_mode", "schema_version", "tables", "file")},
            "msg_senders": {"total": self.db.status()["tables"]["msg_senders"]},
            "keys": {"label": TK.LABEL, "file_mode": self._key_mode(), "exposed_by_api": False},
            "at": now_iso(),
        }

    def _key_mode(self):
        from pathlib import Path
        p = Path(self.keys_path or TK.KEYS_PATH)
        return oct(p.stat().st_mode & 0o777) if p.exists() else None
