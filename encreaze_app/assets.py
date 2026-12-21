"""ENCREAZE supported assets (owner request t198u, in his order) + the existing ecosystem/backing assets after them.

Every identifier below came from a live source on 2026-12-15 (recorded responses: research/*.out, research/*-raw.json, research/solana-mints-verification.json):
  * cg      = CoinGecko coin id (resolved through DefiLlama coins.llama.fi 'coingecko:<id>' current prices, which returned the expected symbol)
  * sol     = Solana mint. For Solana-native assets it is THE token; for assets native to another chain it is a Jupiter-VERIFIED wrapped/bridged SPL token
              (name from the Jupiter token list). Where Jupiter listed no verified match, or several verified tokens shared the name (ambiguous), no mint is set.
  * mints the owner gave (ALLHAIL, PE, TEEF, mg, GBZS, GUAPI, byWHO) were checked with Solana RPC getAccountInfo + Jupiter token search + DexScreener.
Nothing here is a price or a balance. No address on another chain is invented: only token contract addresses read back on-chain are listed (USDC_CHAINS)."""
from __future__ import annotations

# chain ids used across the site (InstilledInteroperability)
SOLANA, BITCOIN, ETHEREUM, BNB, CRONOS, PI, STELLAR, ARBITRUM, ROBINHOOD, TON, TRON, MONERO, ZCASH, BCH, ETC, HYPERLIQUID = (
    "solana", "bitcoin", "ethereum", "bnb", "cronos", "pi", "stellar", "arbitrum", "robinhood", "ton", "tron", "monero", "zcash", "bitcoin-cash", "ethereum-classic", "hyperliquid")

def _w(mint, name, dec):           # Jupiter-verified wrapped / bridged SPL token
    return {"sol": mint, "sol_kind": "wrapped", "sol_name": name, "decimals": dec}

def _n(mint, name, dec):           # Solana-native token
    return {"sol": mint, "sol_kind": "native", "sol_name": name, "decimals": dec}

# owner-given mints: verification results (Solana RPC getAccountInfo jsonParsed + Jupiter tokens v2 search + DexScreener tokens v1), 2026-12-15
GIVEN_MINTS = {
    "ALLHAIL": {"mint": "FZa5SU5piBXKsjiwfpMemsjM1ipekXrVwjnYJtxjpump", "verified": True, "onchain_name": "RetroActive", "onchain_symbol": "ALLHAIL", "decimals": 6,
                "program": "Token-2022", "mint_authority": None, "sources": "Solana RPC account exists (Token-2022 mint, 6 decimals); Jupiter: RetroActive / ALLHAIL; DexScreener: pump.fun pair"},
    "PE": {"mint": "2mUVzjZkV1hhubR47tuFGyQp44ucSttX29C3WJRTpump", "verified": True, "onchain_name": "Proper English", "onchain_symbol": "$PE", "decimals": 6,
           "program": "Token-2022", "mint_authority": None, "sources": "Solana RPC account exists (Token-2022 mint, 6 decimals); Jupiter: Proper English / $PE"},
    "TEEF": {"mint": "9BjKy1WNsi8ddk8XmYQH493gZJd5X3NFA845Gw6cpump", "verified": True, "onchain_name": "nasty teeth", "onchain_symbol": "TEEF", "decimals": 6,
             "program": "Token-2022", "mint_authority": None, "sources": "Solana RPC account exists (Token-2022 mint, 6 decimals); Jupiter: nasty teeth / TEEF"},
    "mg": {"mint": "7d3saiQ1yWw3Sf2vbuafHePsSVLZrJFKQz4Tp94Ppump", "verified": True, "onchain_name": "monkey girl", "onchain_symbol": "mg", "decimals": 6,
           "program": "Token-2022", "mint_authority": None, "sources": "Solana RPC account exists (Token-2022 mint, 6 decimals); Jupiter: monkey girl / mg"},
    "GBZS": {"mint": "C5cGHzFBVpVtdER8ap5hbQUtsURBC5MEzVqvzAEZn3T2", "verified": True, "onchain_name": "GrokBotZeropointShield", "onchain_symbol": "GBZS", "decimals": 6,
             "program": "Token-2022", "mint_authority": None, "sources": "Solana RPC account exists (Token-2022 mint, 6 decimals); Jupiter: GrokBotZeropointShield / GBZS"},
    "GUAPI": {"mint": "2P7zv6dNzC5axCmvhkvfgubcfmBto2JdvftDCkBmpump", "verified": False, "onchain_name": None, "onchain_symbol": None, "decimals": None,
              "sources": "UNVERIFIED: Solana RPC getAccountInfo returned null (no account at this address on mainnet); Jupiter and DexScreener returned nothing; pump.fun API 404"},
    "byWHO": {"mint": "CPVtH4PhzpeBzbbYUhuLjR8C4LY1rHb1NThikiCqpump", "verified": False, "onchain_name": None, "onchain_symbol": None, "decimals": None,
              "sources": "UNVERIFIED: Solana RPC getAccountInfo returned null (no account at this address on mainnet); Jupiter and DexScreener returned nothing; pump.fun API 404"},
}

def _given(sym):
    g = GIVEN_MINTS[sym]
    return {"sol": g["mint"], "sol_kind": "native", "sol_name": g["onchain_name"], "decimals": g["decimals"], "mint_verified": g["verified"], "verification": g["sources"]}

# (symbol, display name, native chain, coingecko id or None, extra)
OWNER_42 = [
    ("BTC", "Bitcoin", BITCOIN, "bitcoin", _w("3NZ9JMVBmGAqocybic2c7LQCJScmgsAZ6vQqTDzcqmJh", "Wrapped BTC (Portal)", 8)),
    ("ETH", "Ethereum", ETHEREUM, "ethereum", _w("7vfCXTUXx5WJV5JADk17DUJ4ksgau7utNKj4b963voxs", "Ether (Portal)", 8)),
    ("SOL", "Solana", SOLANA, "solana", None),
    ("BNB", "BNB", BNB, "binancecoin", _w("9gP2kCy3wA1ctvYWQk75guqXuHfrEomqydHLtcTCqiLa", "Binance Coin (Portal)", 8)),
    ("LINK", "Chainlink", ETHEREUM, "chainlink", _w("LinkhB3afbBKb2EQQu7s7umdZceV3wcvAUJhQAfQ23L", "Chainlink Token", 9)),
    ("XLM", "Stellar Lumens", STELLAR, "stellar", {}),
    ("pBOT", None, SOLANA, None, None),
    ("ALLHAIL", "RetroActive ($ALLHAIL)", SOLANA, None, _given("ALLHAIL")),
    ("PE", "Proper English ($PE)", SOLANA, None, _given("PE")),
    ("PUMP", "Pump (pump.fun)", SOLANA, "pump-fun", _n("pumpCmXqMfrsAkQ5r49WcJnRayYRqmXz6ae8H7H9Dfn", "Pump", 6)),
    ("TEEF", "nasty teeth ($TEEF)", SOLANA, None, _given("TEEF")),
    ("mg", "monkey girl ($mg)", SOLANA, None, _given("mg")),
    ("GBZS", "GrokBotZeropointShield ($GBZS)", SOLANA, None, _given("GBZS")),
    ("GUAPI", "$GUAPI (mint unverified)", SOLANA, None, _given("GUAPI")),
    ("USDC", None, SOLANA, "usd-coin", None),
    ("USDT", None, SOLANA, "tether", None),
    ("byWHO", "$byWHO (mint unverified)", SOLANA, None, _given("byWHO")),
    ("CRO", "Cronos", CRONOS, "crypto-com-chain", {}),
    ("PI", "Pi Network", PI, "pi-network", {}),
    ("ONDO", "Ondo", ETHEREUM, "ondo-finance", _w("ondohH8Vssxiqcy5u6Efi4AYN17KZrzQtv2a91dnrgW", "Ondo", 8)),
    ("TOKENIZED-STOCKS", "Tokenized Stocks", None, None, {"category": True}),
    ("JUP", None, SOLANA, "jupiter-exchange-solana", None),
    ("UNI", "Uniswap", ETHEREUM, "uniswap", _w("uniHfuPhEQSrtpzXpJZDCSq53yaejKKpNhFUiKoHKHV", "Uniswap", 8)),
    ("GRAM", "Gram (prev. Toncoin)", TON, "the-open-network", {"resolution": "CoinGecko search 'gram' -> 'Gram (prev. Toncoin)' (id the-open-network, symbol GRAM, rank 38); "
                                                                 "DefiLlama, Coinbase GRAM-USD and OKX GRAM-USDT agree on the price. Native chain: TON."}),
    ("PEPE", "Pepe", ETHEREUM, "pepe", {"sol_note": "Jupiter lists two different verified Solana tokens named 'Pepe' (ambiguous): no Solana mint is attached"}),
    ("AAVE", "Aave", ETHEREUM, "aave", _w("AavE1kKKnesPw4MuRJmJ9jZs9QzEE8CPxQ3ViczUDfc1", "Aave", 8)),
    ("CAKE", "PancakeSwap", BNB, "pancakeswap-token", _w("4qQeZ5LwSz6HuupUu8jCtgXyW1mYQcNbFAW1sWZp89HL", "PancakeSwap Token", 9)),
    ("ASTER", "Aster", BNB, "aster-2", _w("ASTERYpc2EhivYWSbtuWPuCMdXtZGmHwtH93NqYVw45Z", "Aster", 8)),
    ("ARB", "Arbitrum", ARBITRUM, "arbitrum", _w("ARBzQTYDCW2KnVEjs1Mc81LekB1ibVFZKbSVmorkoT9d", "Arbitrum", 8)),
    ("EURC", "EURC (Circle euro)", ETHEREUM, "euro-coin", {**_n("HzwqbKZw8HxMN6bF2yFZNrht3c2iXXzpKcFu7uBEDKtr", "EURC", 6), "multi_native": True}),
    ("PYUSD", "PayPal USD", ETHEREUM, "paypal-usd", {**_n("2b1kV6DkPAnxd5ixfnxCpjxmKwqjjaYmCZfHsFu24GXo", "PayPal USD", 6), "multi_native": True}),
    ("DAI", "Dai", ETHEREUM, "dai", {"sol_note": "no Jupiter-verified Solana DAI: no Solana mint attached"}),
    ("XAUt", "Tether Gold", ETHEREUM, "tether-gold", _w("AymATz4TCL9sWNEEV9Kvyz45CHVhDZ6kUgjTJPzLpU9P", "Tether Gold (XAUt0)", 6)),
    ("PAXG", "PAX Gold", ETHEREUM, "pax-gold", _w("5GgRAEmv8ZxF2PR5hY72Qs5x1bnQ6UK2RbTPoqJ3wSwW", "PAX Gold (Solana, Token-2022)", 6)),
    ("XMR", "Monero", MONERO, "monero", _w("WXMRyRZhsa19ety5erZhHg4N3xj3EVN92u94422teJp", "Monero (wrapped)", 12)),
    ("USDD", "USDD", TRON, "usdd", {}),
    ("TUSD", "TrueUSD", ETHEREUM, "true-usd", {}),
    ("HYPE", "Hyperliquid", HYPERLIQUID, "hyperliquid", {"sol_note": "a Jupiter-verified Solana token named just 'HYPE' exists but is not identified as Hyperliquid's HYPE: no Solana mint attached"}),
    ("BCH", "Bitcoin Cash", BCH, "bitcoin-cash", {}),
    ("ETC", "Ethereum Classic", ETC, "ethereum-classic", {}),
    ("SHIB", "Shiba Inu", ETHEREUM, "shiba-inu", _w("shib5gSoVKPjwkXrxRk7SbQFzb2R9rQB3TgQWYX4RwW", "SHIBA INU", 4)),
    ("ZEC", "Zcash", ZCASH, "zcash", _w("A7bdiYdS5GjqGFtxf17ppRHtDKPkkRqbKtR27dxvQXaS", "Zcash (wrapped)", 8)),
]
assert len(OWNER_42) == 42

# existing ecosystem assets kept after the 42 (principal protection backings + the token's swap targets)
ECOSYSTEM_AFTER = ["USDY", "USYC", "OUSG", "MSOL", "JITOSOL", "BONK", "WIF"]
ECO_CG = {"MSOL": "msol", "JITOSOL": "jito-staked-sol", "BONK": "bonk", "WIF": "dogwifcoin"}

# USDC on several chains: token contract addresses READ BACK on-chain (eth_call symbol()/decimals() via public RPC, 2026-12-15) or from the existing registry.
USDC_CHAINS = {
    SOLANA: {"address": None, "decimals": 6, "verified": "existing registry (pbot_token SOLANA_TOKENS)"},
    ETHEREUM: {"address": "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48", "decimals": 6, "verified": "eth_call symbol()=USDC decimals()=6, chainId 1 (ethereum-rpc.publicnode.com)"},
    BNB: {"address": "0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d", "decimals": 18, "verified": "eth_call symbol()=USDC decimals()=18, chainId 56 (bsc-rpc.publicnode.com). Binance-Peg USDC uses 18 decimals"},
    ARBITRUM: {"address": "0xaf88d065e77c8cC2239327C5EDb3A432268e5831", "decimals": 6, "verified": "eth_call symbol()=USDC decimals()=6, chainId 42161 (arbitrum-one-rpc.publicnode.com)"},
    CRONOS: {"address": "0xc21223249CA28397B4B6541dfFaEcC539BfF0c59", "decimals": 6, "verified": "eth_call symbol()=USDC decimals()=6, chainId 25 (evm.cronos.org)"},
    STELLAR: {"address": "USDC:GA5ZSEJYB37JRC5AVCIA5MOP4RHTM335X2KGX3IHOJAPP5RE34K4KZVN", "decimals": 7,
              "verified": "issuer listed for code USDC in Circle's own https://circle.com/.well-known/stellar.toml (2026-12-15). Note: Horizon also lists a look-alike "
                          "issuer GDHU6WRG...TNPP2 whose home domain claims circle.com but is NOT in Circle's toml: it is not used"},
}


# t205u: individual tokenized stocks (owner: "Tokenized Stocks are a category. Add the individual stocks as supported assets").
# Rule (live, 2026-12-15T02:22:53-0700): Jupiter-VERIFIED xStocks token (Solana SPL Token-2022, issuer Backed) with Jupiter liquidity >= $50k AND a live Kraken xUSD
# market (api.kraken.com Ticker, asset_class=tokenized_asset) AND a live Jupiter swap quote USDC -> token. Mint, name, symbol and decimals were read
# back from the mint's on-chain Token-2022 metadata. Recorded checks: research/t205u/stocks-verified.json. Nothing here is a price or a balance.
# (symbol, Jupiter / on-chain name, mint, decimals, Kraken pair)
TOKENIZED_STOCKS = [
    ('SPCXx', 'SpaceX xStock', 'Xs3oZwbHvqis4NYcf4YKWmEia2eC84wSiVrcYcTqpH8', 8, 'SPCXxUSD'),
    ('SPYx', 'SP500 xStock', 'XsoCS1TfEyfFhfvj8EtZ528L3CaKBDBRqRapnBbDF2W', 8, 'SPYxUSD'),
    ('NVDAx', 'NVIDIA xStock', 'Xsc9qvGR1efVDFGLrVsmkzv3qi45LTBjeUKSPmx9qEh', 8, 'NVDAxUSD'),
    ('TSLAx', 'Tesla xStock', 'XsDoVfqeBukxuZHWhdvWHBhgEHjGNst4MLodqsJHzoB', 8, 'TSLAxUSD'),
    ('CRCLx', 'Circle xStock', 'XsueG8BtpquVJX9LVLLEGuViXUungE6WmK5YZ3p3bd1', 8, 'CRCLxUSD'),
    ('QQQx', 'Nasdaq xStock', 'Xs8S1uUs1zvS2p7iwtsG3b6fkhpvmwz4GYU3gWAmWHZ', 8, 'QQQxUSD'),
    ('METAx', 'Meta xStock', 'Xsa62P5mvPszXL1krVUnU5ar38bBSVcWAB6fmPCo5Zu', 8, 'METAxUSD'),
    ('MCDx', "McDonald's xStock", 'XsqE9cRRpzxcGKDXj1BJ7Xmg4GRhZoyY1KpmGSxAWT2', 8, 'MCDxUSD'),
    ('MSTRx', 'MicroStrategy xStock', 'XsP7xzNPvEHS1m6qfanPUGjNmdnmsLKEoNAnHjdxxyZ', 8, 'MSTRxUSD'),
    ('GLDx', 'Gold xStock', 'Xsv9hRk1z5ystj9MhnA7Lq4vjSsLwzL2nxrwmwtD3re', 8, 'GLDxUSD'),
    ('AAPLx', 'Apple xStock', 'XsbEhLAtcf6HdfpFZ5xEMdqW8nfAvcsP5bdudRLJzJp', 8, 'AAPLxUSD'),
    ('MSFTx', 'Microsoft xStock', 'XspzcW1PRtgf6Wj92HCiZdjzKCyFekVD8P5Ueh3dRMX', 8, 'MSFTxUSD'),
    ('GOOGLx', 'Alphabet xStock', 'XsCPL9dNWBMvFtTmwcCA5v3xWPSMEBCszbQdiLLq6aN', 8, 'GOOGLxUSD'),
    ('AMZNx', 'Amazon.com xStock', 'Xs3eBt7uRfJX8QUs4suhyU8p2M6DoUDrJyWBa8LLZsg', 8, 'AMZNxUSD'),
    ('GMEx', 'Gamestop xStock', 'Xsf9mBktVB9BSU5kf4nHxPq5hCBJ2j2ui3ecFGxPRGc', 8, 'GMExUSD'),
    ('COINx', 'Coinbase xStock', 'Xs7ZdzSHLU9ftNJsii5fCeJhoRWSC32SQGzGQtePxNu', 8, 'COINxUSD'),
    ('PLTRx', 'Palantir xStock', 'XsoBhf2ufR8fTyNSjqfU71DYGaE6Z3SUGAidpzriAA4', 8, 'PLTRxUSD'),
    ('AVGOx', 'Broadcom xStock', 'XsgSaSvNSqLTtFuyWPBhK9196Xb9Bbdyjj4fH3cPJGo', 8, 'AVGOxUSD'),
    ('HOODx', 'Robinhood xStock', 'XsvNBAYkrDRNhA7wPHQfX3ZUXZyZLdnCQDfHZ56bzpg', 8, 'HOODxUSD'),
    ('ANTx', 'Anthropic xStock', 'XsYzw7XHj8K2WHeoeNQVyevMmzjzXfcJ8tQ4FmdN1DL', 8, 'ANTxUSD'),
    ('KOx', 'Coca-Cola xStock', 'XsaBXg8dU5cPM6ehmVctMkVqoiRG2ZjMo1cyBJ3AykQ', 8, 'KOxUSD'),
    ('STRCx', 'Strategy PP Variable xStock', 'Xs78JED6PFZxWc2wCEPspZW9kL3Se5J7L5TChKgsidH', 8, 'STRCxUSD'),
    ('INTCx', 'Intel xStock', 'XshPgPdXFRWB8tP1j82rebb2Q9rPgGX37RuqzohmArM', 8, 'INTCxUSD'),
]
