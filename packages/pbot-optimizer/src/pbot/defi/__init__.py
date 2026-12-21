"""pBOT DeFi venue: PAPER ONLY.

Quotes, simulations, lending snapshots and yield scans use real public keyless data. Nothing here can sign, send or
broadcast a transaction, and no key material of any kind is loaded. See guardrails.py for the enforced policy.
"""
MODE = "PAPER"
LIVE = False      # constant: no code path reads an environment variable or file to change this
