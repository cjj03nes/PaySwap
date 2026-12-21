# Prediction Market Optimizer API: integration guide (PAPER / LOCAL ONLY)

Base URL (local demo): `http://127.0.0.1:<port>` (loopback only; this is **not** a public server). Everything is paper: no on-chain action, no signing, no wallet or key, and
the API never places a real bet or trade. Every response carries `"mode": "PAPER"` and `"sent": false` where amounts are only computed.

## 1. Access
- Credentials are local paper API keys, generated on the box by the operator: `./pbot-api partner create --name <company> --scopes token,optimizer,protection`.
  The key is stored only as a SHA-256 hash (`var/partners.json`) and written once to `var/credentials/<partner>.key` (0600). It is never printed, logged or returned.
- Send `X-API-Key: <key>` on every call except `GET /health` and `GET /v1/endpoints`.
- Scopes: `token` (area 1), `optimizer` (area 2), `protection` (area 3 + reserves). A missing scope = 403 `FORBIDDEN_SCOPE`. Bad/revoked key = 401.
- Optional `Idempotency-Key` header on POST: same key + same body replays the stored response (`"idempotent_replay": true`); same key + different body = 409.
- Rate limit: 120 requests/minute per credential, burst 30 (429 `RATE_LIMITED`).
- Public routes (`GET /health`, `GET /v1/endpoints`) and failed keys are rate limited per client address (240/min, burst 60; failed keys 60/min, burst 20).
- Every response carries `Cache-Control: no-store` and `X-Content-Type-Options: nosniff`. Methods other than GET/POST answer 405 JSON.
- `Idempotency-Key`: printable text, at most 128 characters. A second request with the same key while the first is still running = 409 `IDEMPOTENCY_IN_PROGRESS` (it never runs twice). The store keeps the newest 5000 keys and is a 0600 file.

## 1b. Caller, status and zeropointLuck (any valid credential)
| Call | Notes |
|---|---|
| `GET /v1/partner` | your partner id, name, scopes and reserve-assist cap |
| `GET /v1/status` | ledger status, circulating supply, your open lots and protected holders |
| `GET /v1/zeropoint-luck[?detail=summary]` | **zeropointLuck scores** (below). `detail=summary` returns the counts, the averages and the lowest items only |

zeropointLuck is a **score only** (`mode: "score"`, `blocks: false`): it never blocks or refuses a request, never changes a balance or the ledger, invents no market data and is never key material.
Score = factors passed / factors checked x 100 %. Each factor is a yes/no check computed from the code or the real server state, with its evidence. Scored: every endpoint, every module, every public function,
and the API's security state (paper mode, loopback bind, credential file modes, hash-only registry, rate limits, headers, ledger chain, idempotency store).
Every response also carries `X-Zeropoint-Luck: <score of that endpoint>` and `X-Zeropoint-Luck-Mode: score` (headers only: no response field changes).
- Isolation: your `holder` ids are namespaced to your credential. Another partner's holders and lots answer 404; shared aggregates (reserves, circulating supply) are visible.
- Every POST accepts `"dry_run": true` (compute the plan, record nothing). Without it the plan is recorded in the paper ledger (hash-chained).
- Errors: `{"error": {"code": "...", "message": "..."}}`. 400 bad request, 403 refused by rule, 404 unknown lot, 422 refused/source failure, 429, 500.
  A failed market source (Jupiter, issuer oracle, SOL price) is **named** in the message and nothing is recorded: no price is ever estimated.

## 2. Token facts (owner decisions)
Name Prediction Market Optimizer, symbol $pBOT, custom Solana token (not pump.fun), max supply 100,000,000, 18 decimals, starting price $5 (paper price, not a market price: not launched).
Pay assets: SOL (valued at the live Jupiter price) and USDC (1.00 par assumption).

## 3. Area 1: $pBOT token (scope `token`)
| Call | Body | Notes |
|---|---|---|
| `GET /v1/token` | | name, symbol, supply, price rule, swap targets |
| `POST /v1/token/buy` | `holder, pay_asset (SOL/USDC), amount, backing? (usyc/usdy/ousg/usdc), principal_protection? (default true), dry_run?` | units = USD paid / price, rounded down to 18 decimals; refused above the 100M cap |
| `POST /v1/token/sell` | `lot, units? (default all)` | t185u settlement (below) |
| `POST /v1/token/swap` | `lot, to (pBOT, SOL, MSOL, JUP, USDC, ...), units?, backing?` | settles like a sell, then buys the target with what the user receives (real Jupiter quote) |
| `GET /v1/token/holder?holder=H` | | lots, protection state, what is held vs available |

**Settlement (sell and swap, owner t185u):** loss (sale proceeds < principal): the user gets the principal as $USDC (from the backing), the sale proceeds go to the principal protection reserves.
Gain (proceeds > principal): the user gets the sale proceeds, the reserves get the principal backing. Equal = a gain with zero gain.
**Swap** = the same, plus: *price increase* -> the asset is swapped to the other asset (reserves get the principal backing); *price decrease* -> the principal is swapped to the other asset while the asset is sold
to $USDC and its proceeds go to the reserves. Swapping into pBOT is a buy. A quote that fails = refused.

Example (real data, `test-runs/samples/token/output.txt`):
~~~
POST /v1/token/buy   {"holder":"a1","pay_asset":"SOL","amount":"0.5"}
-> pay_usd 27.53152525 (SOL at Jupiter Price v3), pbot_units 5.506305050000000000, stored_as "pr_$pBOT(USDY, USDDenomination)", funding.available_for_bets true
POST /v1/token/sell  {"lot":"L0001"}        # after the operator's scenario price 7.50
-> settlement.outcome "gain", user_receives_usd 41.29728788, reserves_units_in {"USDY": "23.800507011940"}
POST /v1/token/sell  {"lot":"L0003"}        # scenario price 3.00
-> outcome "loss", principal 27.53278130 paid as $USDC, reserves_usd_in 16.51966878
POST /v1/token/swap  {"lot":"L0004","to":"MSOL"}   # price decrease
-> direction "decrease", usd_delivered_to_target_leg 27.52534666, received {"asset":"MSOL","units":"0.351088808"}
~~~

## 4. Area 2: prediction market optimizer (scope `optimizer`)
Flow: **deposit asset => amount used to trade/gamble/etc => allocation.**
| Call | Body | Notes |
|---|---|---|
| `POST /v1/optimizer/deposit` | `holder, asset (SOL/USDC), amount, backing?` | recorded like a $pBOT buy (owner: the buy money funds the bets). Returns `optimizer.amount_available_for_use_usd` / `amount_held_protected_usd` |
| `POST /v1/optimizer/use` | `holder, purpose (bet/trade/gamble/other), allocations: [{venue, amount_usd}]` | books the use per venue. **Never places a bet or trade.** The API never invents a venue split: you give amounts |
| `GET /v1/optimizer/status?holder=H` | | available / held / deployed per holder, totals per venue |
| `POST /v1/optimizer/allocate-winnings` | `profit_usd` | computes the winnings split (below). For partners it is **computed only**; the operator records it |

Venues (paper): `kalshi`, `sportsbook`, `pumpfun`, `defi`, `casino` usable; `polymarket` is research only and always refused (422 `VENUE_RESEARCH_ONLY`).
The paper optimizer's own sizing rules (positive expected value after fees, 98% win-probability floor removed, bet <= 1-2% of bankroll, 25% open exposure, 10% per category) apply when it actually opens paper bets; this API does not open them.

**Protected holders:** a holder with principal protection enabled has the deposit HELD (ring-fenced): `amount_available_for_use_usd = 0` and `/use` answers **403** with `"refused": true` for every purpose (bet, trade, gamble, other).

**Winnings allocation:** 25% to the owner's Solana address `<owner Solana address from ENCREAZE_TREASURY_SOL_ADDRESS>` as $SOL, 50% to $pBOT holders as $pBOT (pro rata to holdings), 25% to the trading desk as $USDC
(`<trading desk USDC address from ENCREAZE_TREASURY_USDC_ADDRESS>`). Real example: profit $100 -> $25 = 0.453359299 SOL at 55.14390023802701 (Jupiter), $25 USDC, $50 as pBOT credits at $5.

## 5. Area 3: principal protection (scope `protection`)
Backing assets: **USYC, USDY, OUSG, USDC.**
| Asset | Solana | Ethereum | Price source |
|---|---|---|---|
| USDY | A1KLoBrKBde8Ty9qtNQUtq3C2ortoC3u7twggz7sEto6 | 0x96F6eF951840721AdBF46Ac996b59E0235CB985C | Ondo USDY oracle (+ CoinGecko cross-check) |
| USYC | 7LWanZteUKtvFjv4MHYgKXXdAuCQYFPJysL9pxxdRQGn (Jupiter: not tradable) | 0x136471a34f6ef19fE571EFFC1CA711fdb8E49f2b | Hashnote API + Circle oracle |
| OUSG | i7u4r16TcsJTgq1kAG8opmVZyVnAKBwLKu6ZPMwzxNc (Jupiter: not tradable) | 0x1B19C19393e2d034D8Ff31ff34c81252FcBbee92 | Ondo OndoOracle (single source) |
| USDC | EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v | not recorded in this build | par assumption: 1.00, not measured |

If you do not name a backing, USYC or USDY is chosen automatically (a real Jupiter route preferred, else USYC then USDY). OUSG and USDC only when you name them in `backing`.
Backing units are an accounting allocation at the quoted NAV price; nothing is bought or moved. Where Jupiter cannot quote a backing to USDC (USYC, OUSG) the conversion is reported as `"not quoted"`, never invented.

| Call | Body | Notes |
|---|---|---|
| `GET /v1/protection/backings` | | the four backings with addresses, live price (or the named failed source) and Jupiter tradability |
| `POST /v1/protection/enable` | `holder, pay_asset? (USDC/SOL), backing?` | **$20 once per holder**, allocated to the principal protection reserves; second call = 422. From then on the holder's funds are ring-fenced: never used for trading, gambling or betting. Funds already counted as available move to held |
| `GET /v1/protection/status?holder=H` | | enabled?, held vs available, lots that still carry price risk |
| `POST /v1/protection/use-funds` | `holder, purpose, amount_usd` | the gate: a protected holder is always refused (403) |
| `POST /v1/protection/exit` | `holder, lot?, units?, accept_capped_gain?` | protected exit under the settlement rules above; the principal never depends on the pool |
| `POST /v1/protection/protect-backing` | `lot` | if the backing is worth less than the principal (a backing token fell in price), the reserves top it up; any uncovered part is recorded as a shortfall |
| `POST /v1/protection/interest` | `lot, amount_usd? (dry_run only), label?` | interest while stored: **25% Solana $SOL address / 25% Solana $USDC address / 50% reserves**. Measured from the backing's real price growth; an explicit amount is computed only |
| `GET /v1/reserves` | | reserves (optional): USD form + backing units; purposes: principal protection, swap liquidity, scaling, future categories, covering a fall in USYC/USDY |
| `POST /v1/reserves/interest` | `amount_usd` | reserve interest 25/25/50 (the 50% stays in the reserves); computed only for partners |
| `POST /v1/reserves/swap-liquidity` | `holder, target, amount_usd, reason?` | the reserves provide extra swap liquidity, recorded up to your credential's `reserve_assist_cap_usd` (operator-set, default 0); gives what the reserves hold, reports `unmet_usd` |

Farm (30% farmer as $pBOT / 30% USDC address / 40% reserves) and stake (30% farmer as $USDC / 30% / 40%) belong to the DeFi venue and are not re-implemented in this API; the contract source carries their splits for completeness.

Real example (`test-runs/samples/protection/output.txt`): `p1` enables protection ($20 -> reserves), deposits 100 USDC backed by USDY (86.448193885171 USDY), the operator moves the scenario price to 3.00:
~~~
POST /v1/protection/use-funds {"holder":"p1","purpose":"trade","amount_usd":"25"}  -> 403 refused
POST /v1/protection/exit      {"holder":"p1"}
-> outcome "loss", principal 100.00000000, sale_proceeds 60.00000000, user_receives_usd 100.00000000 ($USDC), reserves_usd_in 60.00000000, guarantee.at_least_principal true
~~~

## 6. Contract
`contracts/pbot_optimizer_api` is the on-chain form of the same rules (Anchor program, source only). Instruction map: `register_partner, open_holder` (access), `pbot_buy, pbot_sell, pbot_swap` (area 1),
`optimizer_deposit, optimizer_use_funds, allocate_winnings` (area 2), `enable_principal_protection, protect_backing, allocate_storage_interest, reserve_swap_liquidity, set_backing_price` (area 3).
`optimizer_use_funds` fails with `ProtectedFundsCannotBeUsed` for a protected holder and `VenueResearchOnly` for polymarket. The program id is a placeholder; **nothing is deployed**. See `SPEC.md`.
