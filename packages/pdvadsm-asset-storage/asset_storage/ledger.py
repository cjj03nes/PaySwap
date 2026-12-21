"""Append-only, hash-chained ledger of storage records (JSON Lines).

Each line: {"seq", "ts", "type", "data", "prev_hash", "hash"} where hash = sha256 over the canonical
JSON of every other field. The file is only ever opened in append mode by this module; verify()
recomputes the chain, so edits, deletions and reordering are detectable (tamper-EVIDENT, not
tamper-proof: someone with file access could rewrite the whole file). Current state is derived by
replaying events (see model.replay), never stored separately.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

GENESIS = "0" * 64


class LedgerError(Exception):
    pass


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _hash(body: dict) -> str:
    return hashlib.sha256(canonical(body).encode()).hexdigest()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Ledger:
    def __init__(self, path):
        self.path = Path(path)

    def read(self) -> list[dict]:
        if not self.path.exists():
            return []
        out = []
        with open(self.path, "r", encoding="utf-8") as f:
            for n, line in enumerate(f, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError as e:
                    raise LedgerError("line %d is not valid JSON: %s" % (n, e))
        return out

    def append_many(self, events: Iterable[tuple[str, dict]], ts: Optional[str] = None) -> list[dict]:
        """Append events atomically w.r.t. other writers (exclusive file lock)."""
        events = list(events)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                f.seek(0)
                prev, seq = GENESIS, 0
                for line in f:
                    line = line.strip()
                    if line:
                        rec = json.loads(line)
                        prev, seq = rec["hash"], rec["seq"]
                written = []
                for typ, data in events:
                    seq += 1
                    body = {"seq": seq, "ts": ts or now_iso(), "type": typ, "data": data, "prev_hash": prev}
                    body["hash"] = _hash(body)
                    f.write(canonical(body) + "\n")
                    prev = body["hash"]
                    written.append(body)
                f.flush()
                os.fsync(f.fileno())
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
        return written

    def append(self, typ: str, data: dict, ts: Optional[str] = None) -> dict:
        return self.append_many([(typ, data)], ts)[0]

    def verify(self) -> dict:
        return self.verify_events(self.read())

    @staticmethod
    def verify_events(events: list) -> dict:
        prev, expected_seq = GENESIS, 1
        for rec in events:
            if rec.get("seq") != expected_seq:
                raise LedgerError("sequence break at seq %r (expected %d)" % (rec.get("seq"), expected_seq))
            if rec.get("prev_hash") != prev:
                raise LedgerError("prev_hash mismatch at seq %d" % rec["seq"])
            body = {k: v for k, v in rec.items() if k != "hash"}
            if _hash(body) != rec.get("hash"):
                raise LedgerError("hash mismatch at seq %d (record was altered)" % rec["seq"])
            prev, expected_seq = rec["hash"], expected_seq + 1
        return {"ok": True, "events": len(events), "head": prev}
