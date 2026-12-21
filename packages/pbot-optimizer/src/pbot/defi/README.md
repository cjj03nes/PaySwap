# pBOT DeFi venue (PAPER ONLY)

Wrapper: `./pbot-defi` (uv). Code: `src/pbot/defi/`. Tests: `tests/test_defi.py` (offline, all external calls faked). Demo outputs: `test-runs/defi/` (re-run with `test-runs/defi/run-demo.sh`).
Ledger: `ledger/defi-paper.jsonl` (hash-chained, same format as the other venues). Optional policy override: `ledger/defi-policy.json`.

    ./pbot-defi swap "swap 1 SOL to USDC" [--record] [--no-sim] [--json]
    ./pbot-defi lend snapshot [--chain C] | supply USDC 2000 --chain ethereum [--protocol compound-v3] [--record] | borrow --collateral WETH=1.5 --borrow USDC=900 [--record]
    ./pbot-defi stake 10 --protocol marinade|jito [--record]
    ./pbot-defi yields scan [--stable --symbol USDC --min-tvl 50 --chains ethereum,base] | staking | rwa
    ./pbot-defi earn <defillama-pool-id> <usd> [--record]
    ./pbot-defi rebalance propose [--position ID] | apply <RPxxxx>
    ./pbot-defi positions | approve <id> | close <id> | policy | status | sources | research | tokens

## Protected Farm and protected Stake (t187u, PAPER ONLY)

    ./pbot-defi farm   deposit <amount> <asset> [--chain solana] [--backing usyc|usdy] [--record]
    ./pbot-defi farm   accrue [<id>] [--amount-usd X --label TEXT] [--record] | positions | withdraw <id> [--record] | preview <usd> [--days 30]
    ./pbot-defi pstake <same subcommands>        # protected stake; "stake" (Marinade/Jito) is unchanged
    ./pbot-defi pr-positions | pr-reserves       # both products / the principal protection reserves
    ./pbot-defi --ledger PATH ...                # optional: use a separate paper ledger (sample runs)

Deposit -> swapped to USDC (real Jupiter/DFlow quote + unsigned-tx simulation, same engine as "swap") -> stored as pr_$USDC($USYC, USDDenomination) or
pr_$USDC($USDY, USDDenomination). Interest is split 30% farmer / 30% owner Solana USDC address (78Rsk...Sytr) / 40% principal protection reserves:
Farm pays the farmer in $pBOT (USD value only: $pBOT has no mint/price yet, so no token amount is recorded), Pstake pays the farmer in $USDC.
Code: protected.py (rules, docstring documents the backing-form rule and the withdrawal assumption), protected_cli.py. Tests: tests/test_defi_protected.py.
Without --record each command is a dry run. Records go through Book.record (guardrails, daily cap, approval threshold) in the same hash-chained ledger.
Demo output: test-runs/defi-farm-stake/ (uses a separate sample ledger).

Guarantees: no key/signer/broadcast code; RPC allow-lists are read-only; POST is limited to Aave GraphQL queries, three unsigned-tx builders, Jito's read query;
every recorded action needs a successful simulation (tx simulation, or a live state re-check when no tx exists); per-trade/daily caps, allow-lists, approval threshold.

Hook for the zeropointLuck before/after-execution check (not wired in, to avoid touching the other venues' files): every recorded DeFi action goes through
`Book.record(event, id_prefix, Action, **fields)` in book.py. Call the "before" check just before it (the `Action` and the simulation evidence are all in scope in
cli.py: swap_action/record_swap, cmd_lend, cmd_stake, cmd_earn, Rebalancer.apply) and the "after" check on the returned ledger record.
