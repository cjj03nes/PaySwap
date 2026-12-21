# Prediction Market Optimizer API (PAPER / LOCAL ONLY)

An API contract + local paper API that external companies can integrate (owner request t195u). Three areas:

1. **$pBOT token**: buy, sell, swap.
2. **Prediction market optimizer**: deposit asset => amount used to trade / gamble / etc => allocation.
3. **Principal protection**: assets backed by **$USDY, $USYC, $OUSG or $USDC**.

The interest from the storage model is allocated the same (25% owner's Solana $SOL address / 25% Solana $USDC address / 50% principal protection reserves). The reserves still provide
swap liquidity and cover a fall in the price of a backing token.

**Paper only.** No contract is deployed, no token is created on-chain, nothing is signed or sent, no wallet or key is used, and the API never places a real bet or trade.
The HTTP server binds 127.0.0.1 only (anything else is refused). Partner credentials are local paper credentials generated on this box.

## Layout
| Path | What |
|---|---|
| `contracts/pbot_optimizer_api/src/lib.rs` | Anchor (Solana) program source: the on-chain API contract (SOURCE ONLY, placeholder program id) |
| `contracts/pbot_optimizer_api/src/math.rs` | the contract's rules as pure functions, 15 unit tests (`cargo test`) |
| `pbot_api/` | local paper API: `service.py` (rules), `server.py` (HTTP, loopback), `partners.py` (API keys), `engine.py` / `market.py` (extend the paper token engine) |
| `pbot-api` | CLI: serve, partner create/list/revoke, admin init/price/interest/winnings/reserve-interest/status/verify |
| `docs/INTEGRATION.md` | integration guide for external companies (endpoints, examples, rules) |
| `docs/SPEC.md` | rule-by-rule mapping (owner decision -> contract -> API -> test) and what v0 does not do |
| `pbot_api/zeropoint.py` | zeropointLuck (t219u): score only, never blocks; `GET /v1/zeropoint-luck` + `X-Zeropoint-Luck` header |
| `tests/` | 80 pytest tests (offline fixtures) |
| `test-runs/` | compile output, test output, sample calls (live data), fixture scenario |

## Reuse (read-only)
`../pbot-token` (paper token engine: buy/sell/swap/protection/exit), `../pdvadsm/asset-storage` (prices, interest split, Jupiter backing quotes),
`../pbot-optimizer` (pbot.split for the 25/50/25 winnings). Imported with bytecode writing disabled; none of them is modified. The API writes only `ledger/api-paper.jsonl`
(hash-chained JSONL) or the ledger given by `--ledger`.

## Run
```
./pbot-api partner create --name acme --scopes token,optimizer,protection [--reserve-assist-cap-usd 0]   # key -> var/credentials/p_acme.key (0600), never printed
./pbot-api serve --port 8790                                       # 127.0.0.1 only; records TOKEN_DEFINED ($5 start, 18 decimals) on first start
curl -sS http://127.0.0.1:8790/v1/token -H "X-API-Key: $(cat var/credentials/p_acme.key)"
.venv python -m pytest -q          # ../pbot-optimizer/.venv/bin/python (80 tests)
(cd contracts/pbot_optimizer_api && cargo test)                    # 15 tests
./test-runs/run-samples.sh [token|optimizer|protection|interest]   # live-data sample calls (free loopback port)
```
Ports 8790 and 8791 already have listeners on this box (not started by this project); pass --port or let the sample script pick a free one.
