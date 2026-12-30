# ENCREAZE (live, noncustodial, local only)

"WELCOME TO ENCREAZE; A WEB3 ECOSYSTEM BUILT UPON PRINCIPAL PROTECTION". Footer: ENCREAZE API button + "Extensive Field Noncustodial Holdings LLC".

ENCREAZE is noncustodial. Users sign transactions in their own browser wallet. The server never generates, receives, stores, or logs seed phrases or private keys. SECRET_REFUSED scanning stays on every POST.

Paper mode is removed. User-facing send, swap, and deposit confirmation use live quotes, simulation, a confirmation of amount / fees / destination, a browser-wallet signature, broadcast, and a real signature or hash with an explorer link. Tests use the mock live transport (`ENCREAZE_LIVE_TRANSPORT=mock`); they never send mainnet funds.

This tree still binds `127.0.0.1` only. Nothing in this change deploys the site, launches `$pBOT`, or deploys contracts.

## Run
```
./encreaze serve --port 8795            # http://127.0.0.1:8795/
./encreaze verify
python3 -m pytest -q
```

Live broadcast additionally needs operator arming (all required, otherwise the action reports not configured):
`ENCREAZE_MODE=LIVE`, `ENCREAZE_MAINNET_ARMED=1`, the chain arm flag, kill-switch off, and `ENCREAZE_LIVE_MAX_TX_USD` / `ENCREAZE_LIVE_MAX_DAILY_USD` (or explicit `UNLIMITED`).

## What is live
| Feature | Needs | Safeguards |
|---|---|---|
| Receive | public address + deposit tx hash; chain RPC | credits only a confirmed lookup; failed RPC = unavailable |
| Send | wallet, unsigned tx, browser signature | simulate, confirm amount/fees/destination, slippage n/a, idempotency, rate limit, pause/breaker |
| Swap (Solana / supported DEX) | Jupiter or configured router, slippage | quote preview, max slippage, simulate, idempotency |
| Same-chain xStock swap | live prices; mock transport in tests | quote TTL, drift check |
| Visa | `ENCREAZE_VISA_*` env | missing creds = NOT_CONNECTED; live host needs `ENCREAZE_VISA_LIVE_ARMED=1` |
| Fiat prices | Frankfurter (no key) | stale/failed = unavailable |

## Still gated or not connected
- `$pBOT` buy/sell/lots: token not launched. Launch stays behind `./encreaze deploy-ghost` plus an explicit operator command; this change does not launch it.
- Protected farm / stake / principal-protection enable: programs not deployed.
- Cross-chain settlement: no bridge connected (`BRIDGE_NOT_CONNECTED`).
- Paper contracts `cheesepizzacheesecake` / `ethereumLoss`: no on-chain code; deploy is operator-gated and was not run.
- README sources still not connected: Uniswap (key), Zerion (key), Pyth Hermes (401), pump.fun API (404), MetaMask swaps, VVS, ult.
- Visa production host stays blocked unless live-armed.

## Safety rails kept
Simulate before send, confirmation with amount/fees/destination, slippage limits, idempotency, rate limits, pause and breaker, operator approval threshold, security headers, SECRET_REFUSED, noncustodial browser signing.

## Data sources
Market data stays live. A failed source is shown as unavailable and is never filled in.

## Accounts and wallets
Email + password accounts. Wallets are created in the browser (`web/static/ncwallet.js`) or connected (Phantom / MetaMask / UniSat / Freighter). The server stores public addresses only.
