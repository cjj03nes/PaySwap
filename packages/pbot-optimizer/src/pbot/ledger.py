"""Append-only JSONL ledger with a SHA-256 hash chain (each record stores the hash of the previous line)."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path


class Ledger:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch(exist_ok=True)

    def records(self) -> list[dict]:
        return [json.loads(l) for l in self.path.read_text().splitlines() if l.strip()]

    def _last_hash(self) -> str:
        lines = [l for l in self.path.read_text().splitlines() if l.strip()]
        return hashlib.sha256(lines[-1].encode()).hexdigest() if lines else "GENESIS"

    def append(self, event: str, **fields) -> dict:
        rec = {"seq": len(self.records()) + 1, "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "event": event, "mode": "PAPER", "prev": self._last_hash(), **fields}
        with self.path.open("a") as f:     # 'a' only: nothing in this package rewrites or truncates the file
            f.write(json.dumps(rec, default=str, sort_keys=True) + "\n")
        return rec

    def verify_chain(self) -> bool:
        prev = "GENESIS"
        for l in self.path.read_text().splitlines():
            if not l.strip():
                continue
            if json.loads(l)["prev"] != prev:
                return False
            prev = hashlib.sha256(l.encode()).hexdigest()
        return True
