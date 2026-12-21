# ENCREAZE (PAPER trading mode, live market data, local only)

"WELCOME TO ENCREAZE; A WEB3 ECOSYSTEM BUILT UPON PRINCIPAL PROTECTION". Footer: ENCREAZE API button + "Extensive Field Noncustodial Holdings LLC".
Owner requests t197u (site), t198u (42 supported assets + InstilledInteroperability), t199u (email/password accounts + connect wallet), t200u (no fake / mock / sample data).
Paper only: nothing is signed, sent, bridged, deployed or ordered; $pBOT is not launched; LIVE trading does not exist here. Displayed market data is live.

## Run
```
./encreaze serve --port 8795            # http://127.0.0.1:8795/  (binds 127.0.0.1 only)
./encreaze verify                       # hash-chain check of the site's ledgers
python -m pytest -q      # site tests (offline: internal fixtures + recorded REAL responses in tests/recorded/)
```
Pages: `/` landing (public), `/signup`, `/login` (public), `/dashboard` (login required), `/api-docs` (public).

## Data sources (all live; failures are shown and left out, never filled)
| What | Source |
|---|---|
| Supported assets | owner's 42 in his order (encreaze_app/assets.py), then USDY, USYC, OUSG, mSOL, JitoSOL, BONK, WIF |
| marketPrice | average of the sources that answered: DefiLlama coins API (coingecko id / Solana mint) + Jupiter Price v3 (Solana tokens); SOL/mSOL also pbot_token market; USDY/USYC/OUSG issuer NAV / oracle |
| Graphs | DefiLlama coins chart (30 d daily); GeckoTerminal pool OHLCV fallback for Solana tokens DefiLlama does not chart |
| Best price across venues | Binance (HTTP 451 here: not connected), Binance.US, OKX, Coinbase, Kraken, Crypto.com, Aster (perp), Pionex, Jupiter, Stellar DEX (Horizon), Chainlink Data Feeds (BTC/USD, ETH/USD via public RPC), CoinGecko, ECB forex (EURC reference) |
| Not connected | Uniswap (key), Zerion (key), Pyth Hermes (401), pump.fun API (404), MetaMask swaps, VVS (price field not usable), ult (unresolved) |
| Tokenized Stocks | one category row; detail shows live EXAMPLES from Jupiter token search (xStocks), labelled as examples, not holdings |

## Accounts and wallets
`accounts/users.json` (0600): email + PBKDF2-SHA256 hash (600k iterations, random salt). Sessions in memory (restart = log in again). Wallets: public addresses per chain only;
seed phrases / private keys are refused and never stored.

## Ledgers (the only files the site writes besides accounts)
`ledger/wallet-paper.jsonl`, `ledger/token-paper.jsonl`, `ledger/defi-paper.jsonl`, `ledger/interop-paper.jsonl` (hash-chained JSONL).
The existing projects (bundled under packages/, or the sibling folders pbot-api, pbot-token, pbot-optimizer, pdvadsm/asset-storage) are imported read-only and never written.
Removed in t200u: the labelled sample ledger and sample run (moved to backup-t198u/removed-sample-data/, not served), the --label banner option, USDC "par 1.00" pricing.

## t205u / t206u / t207u
- Per-account: every signup gets a random account id and its own ledgers in ledger/accounts/<id>/ (0700). New accounts start at $0.00. The balance moves with this account's deposits and withdrawals (paper records), the REAL on-chain balances of its connected public wallets (encreaze_app/onchain.py: Solana RPC, publicnode EVM RPCs, mempool.space, Stellar and Pi Horizon) and live prices. The legacy shared ledger/*.jsonl files are unused.
- Tokenized stocks: 23 xStocks (encreaze_app/assets.py TOKENIZED_STOCKS), shown nested under #21 as 21.1 to 21.23. Each one was verified live (Jupiter verified token + Jupiter quote + Kraken xUSD market + on-chain Token-2022 metadata): research/t205u/stocks-verified.json. Prices come from Jupiter + DefiLlama + Kraken. Logos come from the issuer metadata image.
- Security (t207u): test-runs/security-audit-t207u.md. Serve over HTTPS with --secure-cookies. Operator password reset: ./encreaze reset-password --email <email>.

## t218u
Security audit + per-feature tests: test-runs/security-audit-t218u.md (runner test-runs/run-t218u.sh). Fixed: deeply nested JSON body (400 instead of a dropped request + traceback), one-line server error log; pbot-api server: 30 s request timeout, bad Content-Length 400, no exception text in 500s.

## t222u / t223u / t224u
Frictionless onboarding + PAPER ghostSign + two paper contracts + zeropointLuck security audit: test-runs/ux-audit-t222u.md.
- Read-only browse before login: /explore (public). Public read-only API: /api/public/overview, /api/public/assets (live prices; failed feeds say unavailable),
  /api/public/endpoints, /api/public/contracts. No account data without login. Landing has "Browse without an account".
- Sign-in: email + password only. Google / Apple / wallet sign-in are shown as "not available" (no provider configured), never as buttons.
- ghostSign (encreaze_app/ux.py): GET/POST /api/ghostsign (login). A PAPER approval record (amount, function, 'signature' = SHA-256 digest of the record, not a key
  signature, no key material) in the account's ghostsign-paper.jsonl. Moves no funds. Network fee in paper = $0.00; no gas sponsorship or paymaster exists.
- Paper contracts (encreaze_app/paper_contracts.py): cheesepizzacheesecake = 25 % of bitcoin private markets -> principal protection reserves as USDC;
  ethereumLoss = 100 % of ethereum private markets -> principal protection reserves as USDC. zeropointLuck score only. POST /api/contracts/preview (login) previews
  at the live price and records nothing. No credentials in code; the existing BTC_PM_OVERRIDE_CODE env-only gate in pdvadsm is unchanged.
- UI: plain-language states (loading / preview / waiting for approval / confirmed / refused / unavailable), wallet states, formatted numbers, mobile layout (<= 640 px).

## t227u: launch candidate (still PAPER, still 127.0.0.1 only, LIVE off)
Report: test-runs/launch-ready-t227u.md. New module encreaze_app/launch.py, encreaze_app/release.py, requirements.lock.txt, release/MANIFEST-t227u.sha256.
- Per-visitor rate limits: anonymous GET /api/public/assets (live prices) 30/min, burst 10; logged-in live price / quote routes 120/min, burst 40; other anonymous /api 240/min, burst 60.
  A visitor = account id when logged in, else client address (X-Forwarded-For right-most entry only with ENCREAZE_TRUST_PROXY=1 behind a proxy you run). 429 + Retry-After.
- Plain-language errors: upstream response text, exception text and internal reasons never reach the browser (SOURCE_FAILURE / REFUSED / BAD_REQUEST / BAD_JSON get fixed text).
- Approvals: an account can no longer approve its own farm / stake position over the $2,500 threshold (403 OPERATOR_APPROVAL_REQUIRED). The approver is the operator at this computer:
  ./encreaze pending-approvals ; ./encreaze approve-position --account <id> --id <position>. There is no web admin role.
- Wrapped-on-Solana sends (BTC ETH BNB LINK ONDO UNI AAVE CAKE ASTER ARB XAUt PAXG XMR SHIB ZEC): a native-chain address is refused with WRAPPED_ON_SOLANA_ONLY, saying the send is for the Solana-wrapped token on Solana.
- Server: at most 64 requests in progress (more get an immediate 503 BUSY), listen backlog 64, 30 s socket timeout, 64 KB body cap, security headers on every response,
  HSTS only when started with --secure-cookies (HTTPS behind a proxy).
- Day two: ./encreaze pause --reason "..." / ./encreaze resume (halts every paper action and sign-ups; reads keep working; auto-trips above 600 paper actions/min site-wide,
  ENCREAZE_BREAKER_ACTIONS_PER_MIN). ./encreaze ops-status shows the state + ops/monitor.jsonl (0600): unusual activity and privilege changes, account ids only, no secrets.
- Custody (t228u): ENCREAZE is NONCUSTODIAL. See the t228u section below.
- Frozen version: ./encreaze manifest (write) / ./encreaze manifest --check.

## t228u: noncustodial wallet (still PAPER, still 127.0.0.1 only, LIVE off)
- You hold the keys. The wallet is created in the account owner's own browser by web/static/ncwallet.js: crypto.getRandomValues makes a 64-byte HD seed,
  then BIP32/BIP44 secp256k1 (EVM via keccak-256 + EIP-55, Bitcoin P2PKH) and SLIP-0010 ed25519 (Solana, Stellar, Pi) give one chain address per chain and
  one asset address per asset, at the public paths from GET /api/wallet/specs (98 addresses).
- The seed never leaves the browser. It is not sent, not written to browser storage, and wiped after use. The browser encrypts it with a backup passphrase
  (PBKDF2-SHA256 600,000 iterations -> AES-256-GCM) and downloads encreaze-wallet-backup-<...>.json. The file and passphrase are never uploaded.
  ENCREAZE cannot recover a lost backup.
- Ownership: the browser signs a one-time, account-bound, 10-minute challenge (POST /api/wallet/challenge) with the Solana chain key (ed25519). The server
  verifies it (pure-Python RFC 8032) before storing anything (POST /api/wallet/register). POST /api/wallet/verify re-proves control from the backup file.
- The server stores PUBLIC addresses only (accounts/public-wallets.json, accounts/registered-addresses.json, both 0600). It has no wallet master key,
  no secrets directory, no ciphertext and no key generator. The server-side generator (vault.py, keygen.js) was removed; originals are in backup-t228u/.
- Every POST is scanned before routing: a seed phrase, private key (hex, base58, WIF, Stellar S...), keypair byte array, extended private key, or a field
  named like key material is refused with 400 SECRET_REFUSED, never stored, logged or echoed. Login passwords are account credentials (PBKDF2 hash only)
  and are never used for the wallet.
- The server cannot prove that the non-Solana addresses come from the same seed (it never sees the seed). They are the browser's own derivation, are
  format-checked (Base58Check, strkey CRC16, 0x + 40 hex) and must not repeat any address already registered, reserved or connected.
- An account with no wallet yet shows no receive address (never the owner's or the site's address) until the owner creates one.
- The LLC name "Extensive Field Noncustodial Holdings LLC" now matches the product's custody model; a legal review is still required before any launch.

## t229u: simple launch UI

The read-only browse mode (/explore and /api/public/*) is removed. Public pages are only the landing, login, signup and API docs; public API is only /api/health and /api/auth/me. The dashboard main screen shows real-time data only: a live status strip, the live total, actions, live prices and the public wallet. Other tools are in a closed "More tools" section. A failed feed shows unavailable. Report: test-runs/simple-launch-t229u.md.

## t238u: deployment ghostSign / ghostTransfer (PAPER; nothing is deployed)

- `./encreaze deploy-ghost` shows the deployment readiness plan. It records nothing.
- `./encreaze deploy-ghost --record` is for the operator terminal only. It writes the paper records once per plan. It is refused while paper actions are paused.
- `./encreaze deploy-ghost --summary` shows what was recorded. `GET /api/deploy/readiness` (login required) is read-only. There is no POST route.
- Steps: site_launch_candidate (release manifest + launch guards), pbot_mint ($pBOT SPL mint), pbot_protection_program (Anchor program, SBF build not done), and one step per paper contract. Every step reports deployed = false and lists its blockers.
- ghostSign: one off-chain approval record per step in ops/deploy-ghostsign-paper.jsonl. The signature is a SHA-256 digest, not a key signature.
- ghostTransfer: one internal fee-leg record per priced step in ops/deploy-ghosttransfer-paper.jsonl. It stays pending (paper: never settled).
- Both files are 0600 and hash-chained. The recorded deployment fee is $0.00, and sponsored is false.
- The live network estimate (Solana rent + base fee, read live; unavailable when a source gives none) is shown separately as not charged. The program and the paper contracts have no binary or chain, so their cost is unavailable.
- Launching $pBOT or any contract on-chain needs the owner's explicit yes at that time. Report: test-runs/deployment-ghost-audit-sim-t238u.md.

