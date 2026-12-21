"""PD-VADSM asset storage system (test-only, no keys, no fund movement).

Bookkeeping model from the PD-VADSM patent deck: each stored asset gets a protected record
`pr_$asset` whose backing is a default basket (USYC, USDY, USDDenomination) with a fallback
(USDY, USDDenomination). Nothing here signs, sends, or deploys anything.
"""
__version__ = "0.1.0"
