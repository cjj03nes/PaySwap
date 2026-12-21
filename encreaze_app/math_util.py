"""t240u: wide-range Decimal math, rounding, and formatting utilities.

Uses a dedicated 72-digit Decimal context so very small (e.g. 1e-18) and very large finite amounts
(e.g. 1e36 or -1e36) calculate cleanly without float overflow or binary precision loss.
Always rejects NaN, Infinity, -Infinity, and non-numeric values on external feeds and user inputs."""
from __future__ import annotations

from decimal import Context, Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_EVEN, localcontext

WIDE_PREC = 72
WIDE_MAX_EXP = 60     # supports finite numbers from 1e-60 to 1e+60 safely without DoS string blowup
WIDE_MIN_EXP = -60


def wide_context() -> Context:
    return Context(prec=WIDE_PREC, rounding=ROUND_HALF_EVEN)


def parse_wide(v, name: str = "value", *, allow_zero: bool = False, allow_negative: bool = False) -> Decimal:
    """Parse a finite Decimal across a wide range (1e-60 .. 1e+60), rejecting NaN, Infinity and DoS exponents."""
    if v is None or isinstance(v, bool):
        raise ValueError(f"{name} is required (a finite number)")
    s = str(v).strip()
    if not s or s.lower() in ("nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"):
        raise ValueError(f"{name} must be a finite number (NaN and Infinity are rejected)")
    try:
        with localcontext(wide_context()):
            d = Decimal(s)
    except InvalidOperation:
        raise ValueError(f"{name} must be a finite number") from None
    if not d.is_finite():
        raise ValueError(f"{name} must be a finite number (NaN and Infinity are rejected)")
    if not allow_negative and d < 0:
        raise ValueError(f"{name} must be >= 0")
    if not allow_zero and d == 0:
        raise ValueError(f"{name} must be non-zero")
    if d != 0 and (d.adjusted() > WIDE_MAX_EXP or d.adjusted() < WIDE_MIN_EXP):
        raise ValueError(f"{name} exponent out of safe finite bounds (1e{WIDE_MIN_EXP}..1e+{WIDE_MAX_EXP})")
    if len(d.as_tuple().digits) > WIDE_PREC:
        raise ValueError(f"{name} exceeds {WIDE_PREC} significant digits")
    return d


def fmt_wide(d: Decimal, max_dp: int = 18) -> str:
    """Format a finite Decimal cleanly without binary float drift."""
    if not isinstance(d, Decimal):
        d = Decimal(str(d))
    if not d.is_finite():
        raise ValueError("cannot format non-finite Decimal")
    if d == 0:
        return "0"
    with localcontext(wide_context()):
        if abs(d.adjusted()) > 24:
            return format(d.normalize(), "E")
        q = Decimal(1).scaleb(-max_dp)
        if abs(d) < q:
            return format(d.normalize(), "f")
        s = format(d.quantize(q, rounding=ROUND_DOWN).normalize(), "f")
        return "0" if s in ("-0", "") else s


def wide_calc(op: str, a, b) -> dict:
    """Safe wide-range Decimal calculator (+, -, *, /, pct) with full finite validation."""
    da = parse_wide(a, "a", allow_zero=True, allow_negative=True)
    db = parse_wide(b, "b", allow_zero=True, allow_negative=True)
    with localcontext(wide_context()):
        if op == "add":
            r = da + db
        elif op == "sub":
            r = da - db
        elif op == "mul":
            r = da * db
        elif op == "div":
            if db == 0:
                raise ValueError("division by zero")
            r = da / db
        elif op == "pct":
            r = (da * db) / Decimal(100)
        else:
            raise ValueError("op must be one of add, sub, mul, div, pct")
        if not r.is_finite():
            raise ValueError("result is not finite")
    return {
        "op": op,
        "a": fmt_wide(da),
        "b": fmt_wide(db),
        "result": fmt_wide(r),
        "precision_digits": WIDE_PREC,
        "finite_only": True,
    }
