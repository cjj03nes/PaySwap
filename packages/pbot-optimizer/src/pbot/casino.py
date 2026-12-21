"""Fixed-odds casino games: exact EV / win probability from PUBLISHED rules, plus a seeded Monte-Carlo SIMULATION (labelled as such).
No site is contacted. Source of the rules: ClawdCasino's published skill (v1.4.0, third-party GitHub copy; its own API/docs host is down).

European roulette (37 pockets, 0-36), payouts per ClawdCasino's published table:  straight 35:1 (1 number), 1:1 bets (18 numbers),
dozens / columns 2:1 (12 numbers). House edge as published: 2.70%.
"""
from __future__ import annotations

import random
from fractions import Fraction

POCKETS = 37
BETS = {"straight": (1, 35), "red/black/odd/even/low/high": (18, 1), "dozen/column": (12, 2)}


def exact(cover: int, pay: int) -> dict:
    p = Fraction(cover, POCKETS)
    ev = p * pay - (1 - p)             # per 1 unit staked
    return {"win_prob": p, "ev_per_unit": ev}


def simulate(cover: int, pay: int, spins: int = 1_000_000, seed: int = 2026) -> dict:
    rng = random.Random(seed)
    wins = sum(1 for _ in range(spins) if rng.randrange(POCKETS) < cover)
    return {"spins": spins, "wins": wins, "hit": wins / spins, "ev_per_unit": (wins * pay - (spins - wins)) / spins}


def max_coverage_prob() -> Fraction:
    """Highest possible win probability of ANY set of pockets that does not cover the whole wheel: 36/37."""
    return Fraction(POCKETS - 1, POCKETS)


def report(spins: int = 1_000_000) -> str:
    L = ["ClawdCasino-style European roulette: exact math from the published rules, then a seeded SIMULATION (not real play, no site contacted).",
         f"{'bet':<30}{'covers':>7}{'payout':>8}{'exact P(win)':>14}{'exact EV/1000 USD':>19}{'sim hit':>10}{'sim EV/1000':>13}   >=98%?"]
    for name, (cov, pay) in BETS.items():
        e, s = exact(cov, pay), simulate(cov, pay, spins)
        L.append(f"{name:<30}{cov:>7}{str(pay)+':1':>8}{float(e['win_prob']):>14.4%}{float(e['ev_per_unit'])*1000:>+19.2f}{s['hit']:>10.4%}{s['ev_per_unit']*1000:>+13.2f}   "
                 f"{'YES' if e['win_prob'] >= Fraction(98, 100) else 'no'}")
    m = max_coverage_prob()
    L.append(f"Upper bound: a set of 36 of 37 pockets wins {float(m):.4%} (< 98%) and its EV is still {-1000/37:+.2f} per 1000 USD staked;")
    L.append("no combination of roulette bets can reach a 98% win probability, and every bet has the same -2.70% expected value (the house edge).")
    return "\n".join(L)
