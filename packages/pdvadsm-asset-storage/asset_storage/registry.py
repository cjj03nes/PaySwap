"""Token registry loader (data/token_registry.json): addresses copied from issuer docs, with citations."""
from __future__ import annotations

import json
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parents[1] / "data"
REGISTRY_PATH = DATA_DIR / "token_registry.json"

# The deck's tokens. Backing tokens are priced; views map holder view -> token.
BACKING_TOKENS = ("USYC", "USDY")
VIEW_TOKENS = {"account": "USDY", "wallet": "OUSG", "msg.sender": "USTRY"}


def load_registry(path=REGISTRY_PATH) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def token(symbol: str, reg: dict | None = None) -> dict:
    reg = reg or load_registry()
    try:
        return reg["tokens"][symbol]
    except KeyError:
        raise KeyError("token %r is not in the verified registry" % symbol)
