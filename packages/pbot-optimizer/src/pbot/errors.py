class PaperOnlyError(RuntimeError):
    """Raised on ANY attempt to leave PAPER mode (LIVE trading, sending funds, authenticated calls)."""


class PayoutBlocked(RuntimeError):
    """Raised when a payout is attempted while a required destination (desk wallet) is unset."""


class CapExceeded(RuntimeError):
    """A position-size / exposure cap refuses the trade."""
