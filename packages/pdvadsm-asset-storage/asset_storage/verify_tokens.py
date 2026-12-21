"""Live, read-only cross-check of the registry against public chains (no keys, no transactions).

EVM: eth_call symbol()/name()/decimals()/totalSupply() via public RPC endpoints.
Solana: getAccountInfo (jsonParsed) on the mint: owner program, decimals, supply, mint/freeze authority.
Stellar: Horizon /assets for code+issuer and the issuer account's home_domain.
Chains not listed in CHECKED are recorded as 'not_checked' (never as verified).
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from urllib.parse import urlencode

from .keccak import selector
from .prices import http_json
from .registry import DATA_DIR, load_registry

EVM_RPC = {
    "ethereum": "https://ethereum-rpc.publicnode.com",
    "bsc": "https://bsc-rpc.publicnode.com",
    "polygon": "https://polygon-bor-rpc.publicnode.com",
    "base": "https://base-rpc.publicnode.com",
    "arbitrum": "https://arbitrum-one-rpc.publicnode.com",
    "mantle": "https://mantle-rpc.publicnode.com",
}
SOLANA_RPC = "https://api.mainnet-beta.solana.com"
HORIZON = "https://horizon.stellar.org"


def _s(hexres: str) -> str:
    b = bytes.fromhex(hexres[2:])
    if len(b) == 32:
        return b.rstrip(b"\x00").decode("utf-8", "replace")
    n = int.from_bytes(b[32:64], "big")
    return b[64:64 + n].decode("utf-8", "replace")


def check_evm(fetch, chain, addr):
    url = EVM_RPC[chain]
    def call(sig):
        r = fetch(url, {"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": [{"to": addr, "data": selector(sig)}, "latest"]})
        if "result" not in r or r["result"] in (None, "0x"):
            raise ValueError(str(r.get("error") or "empty (not a token contract?)"))
        return r["result"]
    out = {"symbol": _s(call("symbol()")), "name": _s(call("name()")), "decimals": int(call("decimals()"), 16)}
    out["totalSupply_raw"] = str(int(call("totalSupply()"), 16))
    return out


def check_solana(fetch, mint):
    r = fetch(SOLANA_RPC, {"jsonrpc": "2.0", "id": 1, "method": "getAccountInfo", "params": [mint, {"encoding": "jsonParsed"}]})
    v = (r.get("result") or {}).get("value")
    if not v:
        raise ValueError("account not found")
    p = v["data"]["parsed"]
    if p.get("type") != "mint":
        raise ValueError("account is not an SPL mint: %s" % p.get("type"))
    i = p["info"]
    return {"program_owner": v["owner"], "decimals": i["decimals"], "supply_raw": i["supply"], "mintAuthority": i.get("mintAuthority"),
            "freezeAuthority": i.get("freezeAuthority"), "extensions": [e.get("extension") for e in i.get("extensions", [])]}


def check_stellar(fetch, code_issuer):
    code, issuer = code_issuer.split("-", 1)
    a = fetch(HORIZON + "/assets?" + urlencode({"asset_code": code, "asset_issuer": issuer}))
    recs = a["_embedded"]["records"]
    if not recs:
        raise ValueError("no such asset on Horizon")
    acc = fetch(HORIZON + "/accounts/" + issuer)
    return {"home_domain": acc.get("home_domain"), "issuer_flags": acc.get("flags"), "amount": recs[0]["balances"]["authorized"] if "balances" in recs[0] else recs[0].get("amount"),
            "num_accounts": recs[0].get("accounts", {}).get("authorized") if isinstance(recs[0].get("accounts"), dict) else recs[0].get("num_accounts")}


def run(fetch=http_json) -> dict:
    reg = load_registry()
    result = {"checked_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"), "tokens": {}}
    for sym, t in reg["tokens"].items():
        entry = result["tokens"][sym] = {}
        for chain, c in t["chains"].items():
            addr = c["address"]
            try:
                if chain in EVM_RPC:
                    info = check_evm(fetch, chain, addr)
                    info["symbol_matches"] = info["symbol"].upper() == sym.upper()
                    info["status"] = "verified_onchain" if info["symbol_matches"] else "SYMBOL_MISMATCH"
                elif chain == "solana":
                    info = check_solana(fetch, addr)
                    info["status"] = "verified_onchain_mint"
                elif chain == "stellar":
                    info = check_stellar(fetch, addr)
                    info["status"] = "verified_onchain_asset"
                else:
                    info = {"status": "not_checked", "why": "no public read endpoint wired for this chain in this build; address is from issuer docs only"}
            except Exception as e:
                info = {"status": "check_failed", "error": "%s: %s" % (type(e).__name__, e)}
            info["address"] = addr
            entry[chain] = info
    return result


def main(out_path=None):
    res = run()
    p = out_path or (DATA_DIR / "verification_latest.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump(res, f, indent=1)
    return res
