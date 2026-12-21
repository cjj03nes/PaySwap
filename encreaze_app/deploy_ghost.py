"""t238u: PAPER ghostSign + ghostTransfer for the deployment / launch-readiness path (owner, t238u: "Add ghostTransfer and ghostSign for deployment;
so there are minimal to no fees once everything is ready to launch").

What "deployment" means in this codebase (found by reading it; nothing here deploys anything):
  1. site_launch_candidate          ENCREAZE launch candidate: release manifest (release.py) + launch guards (launch.py). Off-chain: no network fee exists.
  2. pbot_mint                      $pBOT SPL token mint on Solana (pbot-token: "not launched, not deployed, no mint address"). Live cost = mint account rent + signatures.
  3. pbot_protection_program        contracts/pbot_principal_protection (Anchor, NOT deployed, SBF build not done) -> binary size unknown -> cost unavailable.
  4. contract_<name>                paper_contracts.CONTRACTS (cheesepizzacheesecake, ethereumLoss): paper models with no on-chain code -> cost unavailable.

ghost path (same meaning as the t222u / t236u paper ghostSign and ghostTransfer; NO real gas sponsorship, paymaster or account abstraction):
  * ghostSign: one off-chain APPROVAL RECORD per deployment step in ops/deploy-ghostsign-paper.jsonl. Its 'signature' is a SHA-256 digest of the record
    (a paper reference), NOT a private-key signature; no key material is read, asked for or stored.
  * ghostTransfer: one internal ledger record per fee leg in ops/deploy-ghosttransfer-paper.jsonl, left 'pending net batch (paper: never settled)'.
    The net view sums what ONE batch per chain would move. Nothing is built, signed or broadcast; no funds move.
  * Recorded (charged) deployment fee in paper mode = $0.00. The live network estimate is kept separate and labelled 'not charged' (or 'unavailable').
  * A plan is recorded once (plan_id = SHA-256 of the manifest hash + step ids): recording the same plan again returns the existing records (no double record).
  * deploy() does not exist. Launching $pBOT or any contract on-chain needs the owner's explicit yes at that time; every step reports deployed = False."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import threading
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from . import config as C
from . import paper_contracts as PC

MODE = "PAPER"
ZEROPOINT_LUCK_MODE = "score"
SOL_RPC = "https://api.mainnet-beta.solana.com"          # public, key-free (same node as onchain.py)
SOLANA_BASE_FEE_LAMPORTS = 5000                          # protocol base fee per signature (priority fees not estimated)
SPL_MINT_BYTES = 82                                      # classic SPL Token mint account size (spl-token Mint::LEN)
LAMPORTS = Decimal(10 ** 9)
FUNCTION = "deploy_readiness"
FUNCTION_LABEL = "Deployment readiness approval (paper record; nothing is deployed)"
SIGNATURE_KIND = "paper digest: SHA-256 of the approval record (not a cryptographic signature; no key material)"
GAS = {"paper_fee_charged_usd": "0.00", "sponsored": False, "paymaster": None, "account_abstraction": "not implemented",
       "why": "paper mode: nothing is built, signed or broadcast, so no deployment fee is paid or sponsored. The live estimate is shown for reference and not charged."}
LIVE_TTL_S = 60                                          # live rent / SOL price cache for the read-only plan
OWNER_YES = "launch needs the owner's explicit yes at that time (not given)"


def _steps() -> list:
    s = [
        {"id": "site_launch_candidate", "label": "ENCREAZE site launch candidate (release manifest + launch guards)", "chain": None, "kind": "offchain",
         "signatures_without_ghost": 0},
        {"id": "pbot_mint", "label": "$pBOT SPL token mint on Solana", "chain": "solana", "kind": "spl_mint", "account_bytes": SPL_MINT_BYTES,
         "signatures": 2, "signatures_without_ghost": 1},
        {"id": "pbot_protection_program", "label": "pbot_principal_protection Anchor program on Solana", "chain": "solana", "kind": "program",
         "binary_bytes": None, "signatures_without_ghost": 1},
    ]
    for name in PC.CONTRACTS:
        s.append({"id": "contract_" + name, "label": f"paper contract {name}", "chain": None, "kind": "paper_contract", "signatures_without_ghost": 1})
    return s


def _blockers(step: dict, manifest: dict) -> list:
    b = [OWNER_YES]
    if step["id"] == "site_launch_candidate":
        if not manifest.get("ok"):
            b.append("release manifest check is not ok (changed / added / missing files since the reviewed manifest)")
        b.append("LIVE trading is off (paper only)")
    elif step["id"] == "pbot_mint":
        b.append("18 decimals cannot be a Solana mint at a 100,000,000 supply (u64 raw amount; at most 11 decimals) - unresolved, see pbot-token README item 16")
    elif step["id"] == "pbot_protection_program":
        b.append("SBF build not done, so the program binary size (and its rent) is unknown")
    else:
        b.append("paper model only: no on-chain contract code exists")
    return b


def _rpc(method: str, params: list, timeout: int = 10):
    import urllib.request
    req = urllib.request.Request(SOL_RPC, data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": "encreaze-paper/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        d = json.loads(r.read().decode())
    if "error" in d:
        raise RuntimeError("rpc error")
    return d["result"]


def _q(x: Decimal, p: str = "0.000001") -> str:
    return format(x.quantize(Decimal(p)).normalize(), "f")


class DeployRefused(Exception):
    """A deployment ghost record was refused; nothing was written."""


class DeployGhost:
    """Deployment readiness plan + the paper ghost path. Stores operator-level records under ops/ (0600 files, 0700 directory)."""

    def __init__(self, ops_dir: Path | None = None, rpc=None, manifest_check=None):
        self.dir = Path(ops_dir or (C.ROOT / "ops"))
        self.rpc = rpc or _rpc
        self.manifest_check = manifest_check
        self._lock = threading.Lock()

    # ---- live costs (reference only, never charged) -----------------------------------------------------------------------------------
    def live_costs(self, price_of) -> dict:
        """Live Solana rent + SOL price, re-read at most every LIVE_TTL_S seconds (t238u audit F2: the web route must not turn every visit into public RPC calls)."""
        import time
        with self._lock:
            hit = getattr(self, "_lcache", None)
            if hit and time.monotonic() - hit[0] < LIVE_TTL_S:
                return hit[1]
        v = self._live_costs_now(price_of)
        with self._lock:
            self._lcache = (time.monotonic(), v)
        return v

    def _live_costs_now(self, price_of) -> dict:
        """Live Solana rent + SOL price. Anything a real source does not give is 'unavailable' (never filled in)."""
        at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        out = {"read_at_utc": at, "source_rpc": SOL_RPC.split("/")[2], "base_fee_lamports_per_signature": SOLANA_BASE_FEE_LAMPORTS}
        try:
            out["mint_rent_lamports"] = int(self.rpc("getMinimumBalanceForRentExemption", [SPL_MINT_BYTES]))
            r0, r1 = int(self.rpc("getMinimumBalanceForRentExemption", [0])), int(self.rpc("getMinimumBalanceForRentExemption", [1000]))
            out["rent_lamports_per_byte"] = str(Decimal(r1 - r0) / 1000)
            out["rent_status"] = "ok"
        except Exception as e:  # noqa: BLE001
            out["rent_status"] = "unavailable"
            out["rent_reason"] = f"live rent read failed ({type(e).__name__})"
        try:
            p = price_of("SOL")
            out["sol_usd"] = str(p["usd"]) if p.get("status") == "ok" else None
            out["sol_usd_source"] = p.get("source") if p.get("status") == "ok" else None
        except Exception as e:  # noqa: BLE001
            out["sol_usd"] = None
            out["sol_usd_reason"] = type(e).__name__
        if not out.get("sol_usd"):
            out["sol_usd_status"] = "unavailable"
        return out

    def _usd(self, lamports, live: dict):
        if lamports is None or not live.get("sol_usd"):
            return None
        return _q(Decimal(lamports) / LAMPORTS * Decimal(live["sol_usd"]))

    def _estimate(self, step: dict, live: dict) -> dict:
        """Live network estimate for one step WITHOUT the ghost path (not charged)."""
        base = SOLANA_BASE_FEE_LAMPORTS
        approvals = step["signatures_without_ghost"] * base if step["chain"] == "solana" else None
        if step["kind"] == "offchain":
            return {"status": "not_applicable", "network_lamports": 0, "usd": "0.00", "basis": "web server launch: no blockchain transaction, no network fee"}
        if step["kind"] == "spl_mint":
            if live.get("rent_status") != "ok":
                return {"status": "unavailable", "reason": live.get("rent_reason", "live rent unavailable")}
            lam = live["mint_rent_lamports"] + step["signatures"] * base
            return {"status": "ok", "network_lamports": lam, "rent_lamports": live["mint_rent_lamports"], "signature_lamports": step["signatures"] * base,
                    "approval_tx_lamports_without_ghost": approvals, "usd": self._usd(lam, live),
                    "basis": f"live getMinimumBalanceForRentExemption({SPL_MINT_BYTES}) + {step['signatures']} signatures x {base} lamports (payer + new mint account)"}
        if step["kind"] == "program":
            return {"status": "unavailable", "reason": "program binary not built (SBF build not done): its size, rent and write transactions are unknown",
                    "reference_rent_lamports_per_byte": live.get("rent_lamports_per_byte"), "approval_tx_lamports_without_ghost": approvals}
        return {"status": "unavailable", "reason": "paper contract: no on-chain code and no chain chosen, so no network cost can be read"}

    # ---- plan -------------------------------------------------------------------------------------------------------------------------
    def _manifest(self) -> dict:
        if self.manifest_check is not None:
            return self.manifest_check()
        import time
        hit = getattr(self, "_mcache", None)
        if hit and time.monotonic() - hit[0] < 60:          # hashing every reviewed file is CPU work: re-check at most once a minute
            return hit[1]
        self._mcache = (time.monotonic(), self._manifest_now())
        return self._mcache[1]

    def _manifest_now(self) -> dict:
        from . import release
        try:
            m = release.check()
            return {"ok": m["ok"], "manifest_sha256": m["manifest_sha256"], "changed": len(m["changed"]), "added": len(m["added"]), "missing": len(m["missing"])}
        except (OSError, ValueError) as e:
            return {"ok": False, "manifest_sha256": None, "reason": type(e).__name__}

    def plan(self, price_of) -> dict:
        """The deployment readiness plan: steps, blockers, live estimate without the ghost path, and the paper fee with it ($0.00). Records nothing."""
        live = self.live_costs(price_of)
        man = self._manifest()
        steps = []
        for st in _steps():
            est = self._estimate(st, live)
            steps.append({**{k: v for k, v in st.items() if k != "signatures_without_ghost"}, "deployed": False, "blockers": _blockers(st, man),
                          "network_estimate_without_ghost": est, "with_ghost": {"ghostSign": "off-chain approval record (SHA-256 digest, no key)",
                                                                                "ghostTransfer": "internal fee-leg record, pending net batch (paper: never settled)",
                                                                                "paper_fee_charged_usd": "0.00"}})
        known = [s["network_estimate_without_ghost"] for s in steps if s["network_estimate_without_ghost"].get("status") == "ok"]
        lam_without = sum(e["network_lamports"] + (e.get("approval_tx_lamports_without_ghost") or 0) for e in known)
        lam_with = sum(e["network_lamports"] for e in known)         # rent + the signatures the creating transaction itself needs; only the approval txs drop out
        unavailable = [s["id"] for s in steps if s["network_estimate_without_ghost"].get("status") == "unavailable"]
        pid = hashlib.sha256(json.dumps({"v": "t238u-deploy-ghost-v1", "manifest": man.get("manifest_sha256"), "steps": [s["id"] for s in steps]},
                                        sort_keys=True).encode()).hexdigest()[:32]
        return {"plan_id": pid, "mode": MODE, "deployed": False, "ready_to_launch": False, "manifest": man, "live": live, "steps": steps,
                "fees": {"paper_fee_charged_usd": "0.00", "sponsored": False, "paymaster": None, "account_abstraction": "not implemented",
                         "network_estimate_without_ghost": {"lamports": lam_without, "usd": self._usd(lam_without, live) if known else None,
                                                            "covers": [s["id"] for s in steps if s["network_estimate_without_ghost"].get("status") == "ok"],
                                                            "unavailable": unavailable, "charged": False},
                         "network_estimate_with_ghost_if_settled": {"lamports": lam_with, "usd": self._usd(lam_with, live) if known else None,
                                                                    "saved_lamports": lam_without - lam_with,
                                                                    "basis": "assumption: the per-step approvals stay off-chain (ghostSign), so their transactions drop out; the creating "
                                                                             "transactions still need their own signatures, and rent deposits cannot be removed by an off-chain record. "
                                                                             "Paper mode settles nothing.",
                                                                    "unavailable": unavailable, "charged": False}},
                "gas": GAS, "note": "plan only: nothing is recorded, deployed, built, signed or broadcast"}

    # ---- ghost records ----------------------------------------------------------------------------------------------------------------
    def _ledger(self, name: str):
        from pbot.ledger import Ledger
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        p = self.dir / name
        if not p.exists():
            fd = os.open(p, os.O_WRONLY | os.O_CREAT, 0o600)
            os.close(fd)
        return Ledger(p)

    def record(self, price_of, by: str = "operator") -> dict:
        """Write the paper ghostSign approvals + ghostTransfer fee-leg records for the current plan, once per plan_id (cross-process file lock)."""
        from . import launch as LG
        if LG.Breaker(self.dir).state().get("paused"):                 # t238u audit F1: fail closed while the operator pause switch is on
            raise DeployRefused("paper actions are paused (./encreaze resume first); nothing was recorded")
        plan = self.plan(price_of)
        self.dir.mkdir(parents=True, exist_ok=True)
        lockp = self.dir / "deploy-ghost.lock"
        if not lockp.exists():
            os.close(os.open(lockp, os.O_WRONLY | os.O_CREAT, 0o600))
        with self._lock, open(lockp, "a") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX)
            gs, gt = self._ledger("deploy-ghostsign-paper.jsonl"), self._ledger("deploy-ghosttransfer-paper.jsonl")
            prior = [r for r in gs.records() if r.get("plan_id") == plan["plan_id"] and r.get("event") == "GHOSTSIGN_APPROVAL"]
            if prior:
                return {"plan_id": plan["plan_id"], "already_recorded": True, "ghostsign_seqs": [r["seq"] for r in prior],
                        "paper_fee_charged_usd": "0.00", "deployed": False, "note": "this plan was already recorded; nothing new was written (no double record)"}
            sign_seqs, xfer_seqs = [], []
            for st in plan["steps"]:
                ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
                nonce = os.urandom(8).hex()
                rec = {"function": FUNCTION, "function_label": FUNCTION_LABEL, "step": st["id"], "chain": st["chain"], "plan_id": plan["plan_id"], "by": by}
                digest = hashlib.sha256(json.dumps({**rec, "nonce": nonce, "ts": ts}, sort_keys=True).encode()).hexdigest()
                r = gs.append("GHOSTSIGN_APPROVAL", **rec, nonce=nonce, approved_at=ts, signature="ghostsign-paper-v1:" + digest, signature_kind=SIGNATURE_KIND,
                              network_fee_usd="0.00", sponsored=False, moves_funds=False, sent=False, signed=False, deployed=False,
                              blockers=st["blockers"], relation="off-chain paper approval for a deployment step (nothing deployed)")
                sign_seqs.append(r["seq"])
                est = st["network_estimate_without_ghost"]
                if st["chain"] and est.get("status") == "ok":
                    x = gt.append("GHOST_TRANSFER", from_key="operator:deploy-fee-budget", to_key=f"network:{st['chain']}", units=str(est["network_lamports"]),
                                  unit="lamports", step=st["id"], plan_id=plan["plan_id"], ghostsign_seq=r["seq"],
                                  settlement="pending net batch (paper: never settled)", network_fee_usd="0.00", charged=False,
                                  built=False, signed=False, broadcast=False, moves_funds=False)
                    xfer_seqs.append(x["seq"])
            return {"plan_id": plan["plan_id"], "already_recorded": False, "ghostsign_seqs": sign_seqs, "ghosttransfer_seqs": xfer_seqs,
                    "paper_fee_charged_usd": "0.00", "deployed": False, "fees": plan["fees"], "live": plan["live"],
                    "chain_ok": {"ghostsign": gs.verify_chain(), "ghosttransfer": gt.verify_chain()}}

    def summary(self) -> dict:
        """Recorded deployment ghost records: counts, the net batch per chain, recorded fee total and hash-chain checks. Writes nothing."""
        out = {"mode": MODE, "deployed": False, "ghostsign": None, "ghosttransfer": None}
        from pbot.ledger import Ledger
        p1, p2 = self.dir / "deploy-ghostsign-paper.jsonl", self.dir / "deploy-ghosttransfer-paper.jsonl"
        if p1.exists():
            g = Ledger(p1)
            recs = [r for r in g.records() if r.get("event") == "GHOSTSIGN_APPROVAL"]
            out["ghostsign"] = {"records": len(recs), "plans": sorted({r["plan_id"] for r in recs}), "chain_ok": g.verify_chain(),
                                "recorded_fee_usd": _q(sum(Decimal(r.get("network_fee_usd", "0")) for r in recs), "0.01")}
        if p2.exists():
            g = Ledger(p2)
            recs = [r for r in g.records() if r.get("event") == "GHOST_TRANSFER"]
            net: dict = {}
            for r in recs:
                net[r["to_key"]] = net.get(r["to_key"], 0) + int(r["units"])
            out["ghosttransfer"] = {"records": len(recs), "chain_ok": g.verify_chain(), "batches_settled": 0,
                                    "net_batch_per_chain_lamports": net, "recorded_fee_usd": _q(sum(Decimal(r.get("network_fee_usd", "0")) for r in recs), "0.01"),
                                    "note": "one batch per chain would move these net amounts; paper mode settles nothing"}
        return out


DEPLOY = DeployGhost()
