"""t227u: SHA-256 manifest of the reviewed launch-candidate files (ENCREAZE + the Prediction Market Optimizer API code it serves). The folders are not git
repos, so this manifest is the frozen identity of the reviewed version. It hashes code, web, tests, docs and the dependency lock only: never accounts, secrets,
ledgers, ops logs or backups."""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
_ENCREAZE_PATS = [
    "encreaze", "README.md", "pytest.ini", "requirements.lock.txt", "encreaze_app/*.py", "migrations/postgres/*.sql",
    "web/*.html", "web/static/*.*", "web/static/logos/*", "netlify.toml", "deploy/*", "deploy/.env.production.example",
    "tests/*.py", "tests/recorded/*",
]
_PBOT_API_PATS = ["pbot-api", "README.md", "pytest.ini", "pbot_api/*.py", "tests/*.py"]

BASE = REPO.parent if (REPO.name == "encreaze" and (REPO.parent / "pbot-api").is_dir()) else REPO
DEFAULT = REPO / "release" / "MANIFEST-t227u.sha256"
INCLUDE = [
    ("encreaze", _ENCREAZE_PATS),
    ("pbot-api", _PBOT_API_PATS),
]


def _active_include() -> list[tuple[str, list[str]]]:
    if (BASE / "encreaze").is_dir():
        return INCLUDE
    return [
        (".", _ENCREAZE_PATS),
        ("packages/pbot-api", _PBOT_API_PATS),
    ]


def files() -> list:
    """Every reviewed file the manifest covers (sorted)."""
    out = set()
    for proj, pats in _active_include():
        root = BASE if proj == "." else (BASE / proj)
        for pat in pats:
            out.update(p for p in root.glob(pat) if p.is_file())
    return sorted(out)


def digest(p: Path) -> str:
    """SHA-256 of one file, read in chunks."""
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def write(path=None) -> dict:
    """Write the manifest (sha256  relative-path per line) and return its own SHA-256."""
    path = Path(path or DEFAULT)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"{digest(p)}  {p.relative_to(BASE)}" for p in files()]
    body = "\n".join(lines) + "\n"
    path.write_text(body)
    return {"written": str(path), "files": len(lines), "manifest_sha256": hashlib.sha256(body.encode()).hexdigest(),
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


def check(path=None) -> dict:
    """Compare the files now with the manifest: changed, missing and added files; ok only when all three are empty."""
    path = Path(path or DEFAULT)
    want = {}
    for line in path.read_text().splitlines():
        if line.strip():
            h, rel = line.split("  ", 1)
            want[rel] = h
    have = {str(p.relative_to(BASE)): digest(p) for p in files()}
    changed = sorted(k for k in want if k in have and have[k] != want[k])
    missing = sorted(k for k in want if k not in have)
    added = sorted(k for k in have if k not in want)
    return {"ok": not (changed or missing or added), "files": len(want), "changed": changed, "missing": missing, "added": added,
            "manifest_sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
