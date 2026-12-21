# Rule map and v0 limits

| Owner decision | Contract (`lib.rs` / `math.rs`) | Paper API | Tests |
|---|---|---|---|
| $pBOT: 100,000,000 max supply, 18 decimals, $5 start (t188u, t192u) | `MAX_SUPPLY_UNITS`, `PBOT_DECIMALS`, `START_PRICE_USD_E6`, `within_supply` | `/v1/token`, buy cap check | `price_and_decimals`, `max_supply_enforced`, `test_buy_at_5_dollars_18_decimals` |
| buy / sell / swap (t188u) | `pbot_buy / pbot_sell / pbot_swap` | `/v1/token/buy, sell, swap` | `test_sell_gain_and_loss`, `test_swap_increase_and_decrease` |
| Settlement: loss -> principal as USDC, proceeds to reserves; gain -> proceeds, reserves get principal backing (t185u) | `plan_exit` | token engine `settle()` | `loss_user_gets_principal...`, `gain_user_gets_proceeds...` |
| Backing USDY / USYC / OUSG / USDC (t195u) | `Backing` enum, `set_backing_price` | `ApiToken.choose_backing`, `/v1/protection/backings` | `test_four_backings`, `four_backings_exist` |
| Enable principal protection: $20 once per holder -> reserves; funds not used for trading/gambling (t193u) | `FEE_USDC_E6`, `enable_principal_protection`, `check_use`, `optimizer_use_funds` | `/v1/protection/enable`, `/v1/optimizer/use` | `test_enable_protection_20_dollars_once_to_reserves`, `test_protected_funds_never_used...`, `protected_funds_and_research_venues_cannot_be_used` |
| Interest while stored 25/25/50 (t185u) | `STORAGE_SPLIT_BPS`, `allocate_storage_interest` | `/v1/protection/interest` | `test_storage_interest_25_25_50`, `test_measured_interest...` |
| Reserve interest 25/25/50, 50% stays (t186u) | `RESERVE_SPLIT_BPS` | `/v1/reserves/interest` | `test_reserve_interest_split_matches_storage_example` |
| Farm 30/30/40, stake 30/30/40 (t187u) | `FARM_SPLIT_BPS, STAKE_SPLIT_BPS` (contract only) | DeFi venue, not re-implemented | `splits_add_up_and_match_owner_rules` |
| Winnings 25% SOL / 50% pBOT holders / 25% USDC desk | `WINNINGS_SPLIT_BPS`, `allocate_winnings` | `/v1/optimizer/allocate-winnings` (pbot.split) | `test_winnings_allocation_25_50_25` |
| Reserves cover a fall in a backing price (t186u) | `backing_topup`, `protect_backing` | `/v1/protection/protect-backing` | `test_protect_backing_*`, `backing_protection_topup`, fixture run |
| Reserves give swap liquidity (t195u) | `liquidity_assist`, `reserve_swap_liquidity` | `/v1/reserves/swap-liquidity` | `test_swap_liquidity_*`, `liquidity_assist_respects_cap_and_reserves` |
| Polymarket research only | `Venue::usable` | `VENUES` | `test_optimizer_polymarket_research_only` |
| Reserves optional | no instruction requires reserves > 0 | storage works with an empty reserves vault | `short_backing_is_topped_up...` (reserves $0 -> shortfall recorded) |

## Assumptions (mine, not the owner's)
1. **Optimizer deposit = a $pBOT buy** (the owner: the buy money funds the bets). It mints pBOT at the price rule like `/v1/token/buy`; the optimizer view reports available/held/deployed.
2. **The venue split is supplied by the caller**; the API never invents weights. Per-venue caps are not enforced (none were given).
3. **Automatic backing = USYC/USDY only** (the existing rule); OUSG and USDC only when named. USDC counts 1.00 (par assumption); OUSG decimals on Solana are not recorded and Jupiter lists it as not tradable, so it is never quoted.
4. **Partners cannot create money in the shared reserves by assertion:** recorded interest must be measured (backing price growth); explicit interest, reserve interest and winnings are computed only for partners (the operator CLI records them);
   swap-liquidity assist is capped by an operator-set per-credential cap, default 0.
5. **Holder namespace** `<partner_id>:<holder>` keeps partners apart in one shared ledger/pool/reserves (a design parameter).
6. Winnings: the 50% pBOT-holder leg is pro rata to all holders' holdings (as in the token package), so only the operator records it.

## What v0 does NOT do (contract)
- **Not deployed, not built for SBF:** `cargo check/test` pass on the host; `cargo build-sbf` fails here (rustup missing), so no `.so` exists. Program id is a placeholder.
- **Backing is accounting.** No USYC/USDY/OUSG is bought or held; payouts are USDC from custody (held vault for protected holders, pool vault otherwise) and the reserves vault. A real build needs backing custody and the DEX CPI.
- **Backing prices come from an oracle signer** (`set_backing_price`), trusted in v0; a real build reads the issuers' oracles. Staleness is not checked on-chain.
- **pBOT is booked, not minted:** `Holder.units` / `Config.circulating_units` track supply; no SPL mint or transfer of pBOT exists (the token is not created).
- **pbot_swap does not call a DEX:** it settles and emits `SwapRequested` for the holder's own Jupiter swap.
- **Optimizer use is booked only** (the admin signs `optimizer_use_funds`); no money leaves custody for a venue.
- **One position per (partner, owner)** (the paper API has lots); `allocate_*` only emit events (nothing is sent), `allocate_storage_interest` books the reserves share but moves no USDC.
- Pool/held/reserve vault balances are not reconciled against holder accounting on-chain; no audit of fee rounding beyond the tests.
