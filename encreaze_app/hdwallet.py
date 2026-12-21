"""t215u: per-account chain addresses and asset addresses ("customizations for each chain").

t228u NONCUSTODIAL: every account's ONE random 64-byte HD seed is created in the owner's browser (crypto.getRandomValues in web/static/ncwallet.js) and
stays there (the owner keeps an encrypted backup file). The server only publishes the public paths below (specs()) and stores the public addresses.
From it, each chain gets its OWN chain address and each supported asset gets its OWN asset address on each chain where ENCREAZE can derive a valid address,
each at a distinct, public derivation path:
  * secp256k1 chains: BIP32 / BIP44 private derivation. EVM chains do NOT share an address: each EVM chain is its own BIP44 account index under coin 60
    (Ethereum 0', BNB Chain 1', Cronos 2', Arbitrum One 3', Robinhood Chain 4'). Bitcoin: coin 0, P2PKH.
  * ed25519 chains: SLIP-0010 (hardened only). Solana coin 501 (Phantom/Solflare layout m/44'/501'/i'/0'), Stellar coin 148 (SEP-0005), Pi Network
    coin 314159 (Pi uses the Stellar G... strkey format).
  * chain address = index 0 on that chain; asset address = index <asset order> (1..72) on that chain, so no two paths coincide.
Only PUBLIC paths and addresses are stored outside the ciphertext. Nothing here signs or sends (PAPER mode)."""
from __future__ import annotations

from . import assets as AS
from . import config as C

# (chain id, display name, key kind, chain-address path, asset-address path template)
CHAIN_ROWS = (
    (AS.SOLANA, "Solana", "solana", "m/44'/501'/0'/0'", "m/44'/501'/{i}'/0'"),
    (AS.BITCOIN, "Bitcoin", "bitcoin", "m/44'/0'/0'/0/0", "m/44'/0'/0'/0/{i}"),
    (AS.ETHEREUM, "Ethereum", "evm", "m/44'/60'/0'/0/0", "m/44'/60'/0'/0/{i}"),
    (AS.BNB, "BNB Chain", "evm", "m/44'/60'/1'/0/0", "m/44'/60'/1'/0/{i}"),
    (AS.CRONOS, "Cronos", "evm", "m/44'/60'/2'/0/0", "m/44'/60'/2'/0/{i}"),
    (AS.ARBITRUM, "Arbitrum One", "evm", "m/44'/60'/3'/0/0", "m/44'/60'/3'/0/{i}"),
    (AS.ROBINHOOD, "Robinhood Chain", "evm", "m/44'/60'/4'/0/0", "m/44'/60'/4'/0/{i}"),
    (AS.STELLAR, "Stellar", "stellar", "m/44'/148'/0'", "m/44'/148'/{i}'"),
    (AS.PI, "Pi Network", "stellar", "m/44'/314159'/0'", "m/44'/314159'/{i}'"),
)
CHAIN = {r[0]: {"chain": r[0], "name": r[1], "kind": r[2], "path": r[3], "asset_path": r[4]} for r in CHAIN_ROWS}
DERIVABLE = tuple(CHAIN)

SKIPPED_CHAINS = {
    AS.TON: "TON: an address is the hash of a wallet smart-contract's initial state (code + data cells, wallet version), not of a key alone; ENCREAZE has no "
            "verified TON wallet-contract implementation, so no TON address is generated (none is invented)",
    "chainlink-cre": "Chainlink CRE is an oracle / routing layer, not a chain with its own address format; its workflows run against EVM chains",
}
SKIPPED_ASSET_CHAINS = {
    AS.TON: "TON (no verified TON wallet-contract derivation here)", AS.MONERO: "Monero (not a chain ENCREAZE lists; Monero uses its own view/spend key format)",
    AS.TRON: "Tron (not a chain ENCREAZE lists)", AS.HYPERLIQUID: "Hyperliquid (not a chain ENCREAZE lists)",
    AS.BCH: "Bitcoin Cash (not a chain ENCREAZE lists)", AS.ETC: "Ethereum Classic (not a chain ENCREAZE lists)", AS.ZCASH: "Zcash (not a chain ENCREAZE lists)",
}


def asset_chains(a: dict) -> list:
    """Chains on which this asset gets its own asset address: its native chain (when derivable), Solana when it has an SPL mint or a verified
    Solana-wrapped mint, and every derivable chain in the verified USDC registry for USDC."""
    if a.get("category"):
        return []
    nc = a.get("native_chain")
    if a["symbol"] == "USDC":
        return [c for c in AS.USDC_CHAINS if c in CHAIN]
    out = []
    if nc in CHAIN:
        out.append(nc)
    if (a.get("mint") or a.get("sol_wrapped") or nc == AS.SOLANA or a["symbol"] == C.PBOT) and AS.SOLANA not in out:
        out.append(AS.SOLANA)
    if a.get("ethereum") and AS.ETHEREUM not in out:
        out.append(AS.ETHEREUM)
    return out


def asset_note(a: dict, chain: str) -> str:
    s, nc = a["symbol"], a.get("native_chain")
    if s == C.PBOT:
        return "$pBOT is not launched (no mint): this address cannot receive it on-chain yet"
    if chain == AS.SOLANA:
        if a.get("mint"):
            return f"SPL token, mint {a['mint']} (lands in this address's associated token account)" + (" — WARNING: mint unverified on mainnet" if a.get("mint_verified") is False else "")
        if a.get("sol_wrapped"):
            w = a["sol_wrapped"]
            return f"ONLY the Solana-wrapped {w['name']} (mint {w['mint']}); native {s} cannot be sent to a Solana address"
        return f"native {s}" if s == "SOL" else "Solana"
    if chain == AS.STELLAR and s == "USDC":
        return "Circle USDC on Stellar (needs a USDC trustline; the account must first be activated with the XLM minimum balance)"
    if chain in (AS.STELLAR, AS.PI):
        return f"native {s} (a new {CHAIN[chain]['name']} account must first be activated with the minimum balance)"
    if s == "USDC":
        return f"USDC on {CHAIN[chain]['name']}, contract {AS.USDC_CHAINS[chain]['address']}"
    if chain == AS.ETHEREUM and a.get("ethereum") and nc != AS.ETHEREUM:
        return f"ERC-20 on Ethereum, contract {a['ethereum']}"
    if chain == nc:
        return f"native {s} on {CHAIN[chain]['name']}" if s in ("BTC", "ETH", "BNB", "CRO", "XLM", "PI") else f"{s} on {CHAIN[chain]['name']} (its native chain)"
    return CHAIN[chain]["name"]


def specs() -> list:
    """Every chain address and asset address an account gets: [{id, kind, path, role, chain, symbol?}]. Public data only."""
    out = [{"id": "chain:" + c, "kind": r["kind"], "path": r["path"], "role": "chain", "chain": c} for c, r in CHAIN.items()]
    for a in C.SUPPORTED:
        if a.get("group") == "backing-extra":
            continue
        for c in asset_chains(a):
            out.append({"id": f"asset:{a['symbol']}@{c}", "kind": CHAIN[c]["kind"], "path": CHAIN[c]["asset_path"].format(i=int(a["order"])),
                        "role": "asset", "chain": c, "symbol": a["symbol"]})
    return out


def skipped_assets() -> list:
    out = []
    for a in C.SUPPORTED:
        if a.get("category"):
            continue
        nc = a.get("native_chain")
        if nc and nc not in CHAIN and nc != "multi-chain":
            out.append({"symbol": a["symbol"], "native_chain": nc, "reason": "no native asset address: " + SKIPPED_ASSET_CHAINS.get(nc, nc + " is not derivable here"),
                        "has_solana_wrapped_asset_address": AS.SOLANA in asset_chains(a)})
    return out
