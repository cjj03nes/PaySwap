"""findWayToSuccess: a 5-factor sub-group folded into zeropointLuck (17 factors total). SCORE ONLY by default.

Every factor is computed from data fetched for this run or from recorded settled history; missing data FAILS the factor.
  presentInformation          a live quote/state fetched THIS run, with a valid fresh timestamp (age handled by quote_age, see below)
  present_past_information    settled history exists for this series or category AND the market's own price history over the last ~24h
                              is available and shows no large adverse move for our side (STARTING VALUE: drop > 0.05 = large)
  present_future_information  market-implied forward view (MARKET EXPECTATIONS, NOT knowledge of the future): our side's price trend over
                              the last ~24h is not against us (STARTING VALUE: fall > 0.02 = against us), the close is still ahead, and no
                              scheduled catalyst before close is found in the venue's own schedule fields (where they exist)
  arbitrageInformation        cross-venue check for the same event (sportsbook games vs Polymarket / Kalshi moneylines, matched by both
                              team names/abbreviations, league and date); passes if the other venue does not price our side materially worse
                              (STARTING VALUE: > 0.03 worse) or a free arbitrage exists. With no cross-venue match, the INTERNAL check is
                              used (Kalshi/Polymarket YES ask + NO ask, sportsbook two-sided booksum/vig): passes on a free arb or a normal
                              overround (<= 0.10, STARTING VALUE). If neither is available: FAIL "no comparable". Never a guessed match.
  true_information            a second, separate endpoint agrees on the price of our side (within 1 tick + 0.005) or, if no second price
                              exists, on the market status
Quote age (clock-skew fix): the age is measured from the moment the quote was fetched against the evaluation clock. A timestamp slightly
in the future (evaluation clock read before the fetch, or small clock skew) within CLOCK_SKEW_TOLERANCE_S is clamped to age 0 and noted;
a timestamp further in the future than that is invalid and fails.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data"

WAY_FACTORS = ("presentInformation", "present_past_information", "present_future_information", "arbitrageInformation", "true_information")
CLOCK_SKEW_TOLERANCE_S = 5.0        # STARTING VALUE chosen by me: negative ages up to 5 s are treated as clock skew and clamped to 0
ADVERSE_MOVE = 0.05                # STARTING VALUE: our-side price drop over ~24h larger than this = large adverse move
TREND_AGAINST = 0.02               # STARTING VALUE: our-side price fall over ~24h larger than this = trend against us
CROSS_WORSE = 0.03                 # STARTING VALUE: other venue lower by more than this = materially worse
MAX_OVERROUND = 0.10               # STARTING VALUE: internal overround above this = inconsistent / illiquid quotes
TRUE_TOL = 0.005                   # STARTING VALUE added to one tick for the second-endpoint price agreement


def quote_age(now: datetime, quoted_at: datetime | None, max_age_s: float) -> tuple[bool, float | None, str]:
    """(fresh_and_valid, age_used, text). See module docstring for the clock-skew fix."""
    if quoted_at is None:
        return False, None, "no quote timestamp"
    raw = (now - quoted_at).total_seconds()
    if raw < -CLOCK_SKEW_TOLERANCE_S:
        return False, raw, f"quote timestamp {-raw:.0f}s in the future (> {CLOCK_SKEW_TOLERANCE_S:g}s skew tolerance): invalid"
    age = max(raw, 0.0)
    note = f" [raw age {raw:.1f}s clamped to 0: clock skew <= {CLOCK_SKEW_TOLERANCE_S:g}s]" if raw < 0 else ""
    return age <= max_age_s, age, f"quote age {age:.0f}s (max {max_age_s:g}s){note}"


@dataclass
class WayEvidence:
    venue: str
    fetched_this_run: bool = False
    state_ok: bool | None = None
    state_text: str = ""
    settled_n: int | None = None
    settled_scope: str = ""
    hist: list = field(default_factory=list)          # [(ts, our-side price)] oldest first, ~last 30h
    hist_note: str = ""
    side_now: float | None = None                     # our side's current price (mid or implied) for trend comparisons
    catalyst: tuple | None = None                     # (found: bool, text) or None = not detectable
    cross: list = field(default_factory=list)         # [(venue, our-side price, label)]
    cross_notes: list = field(default_factory=list)
    internal: tuple | None = None                     # (overround, text) ; overround < 0 means free arb
    second: tuple | None = None                       # (kind 'price'|'status', agrees: bool, text)
    errors: list = field(default_factory=list)


def _f(x):
    try:
        return None if x is None or x == "" else float(x)
    except (TypeError, ValueError):
        return None


def evaluate_way(ev: WayEvidence | None, inp, cfg, now: datetime) -> dict[str, tuple[bool, str]]:
    F: dict[str, tuple[bool, str]] = {}
    if ev is None:
        return {k: (False, "findWayToSuccess evidence not collected for this item") for k in WAY_FACTORS}
    # presentInformation
    fresh, age, atxt = quote_age(now, inp.quoted_at, cfg.luck_max_quote_age_s)
    live = ev.fetched_this_run and inp.ask is not None and ev.state_ok is True
    F["presentInformation"] = (bool(live and fresh),
                               f"fetched this run {ev.fetched_this_run}; quote {inp.ask}; state {ev.state_text or inp.status!r} live {ev.state_ok}; {atxt}")
    # present_past_information
    hist_ok = len(ev.hist) >= 2
    if ev.settled_n is None:
        s_ok, s_txt = False, "settled history not checked"
    else:
        s_ok, s_txt = ev.settled_n > 0, f"settled history {ev.settled_scope}: {ev.settled_n} settled markets/games"
    if hist_ok and ev.side_now is not None:
        base = ev.hist[0][1]
        drop = base - min([p for _, p in ev.hist] + [ev.side_now])
        h_ok = drop <= ADVERSE_MOVE
        h_txt = f"own price history {len(ev.hist)} pts ({ev.hist_note}): our side {base:.4f} -> {ev.side_now:.4f}, worst drop {drop:.4f} vs max {ADVERSE_MOVE}"
    else:
        h_ok, h_txt = False, f"own price history unavailable ({ev.hist_note or 'no points'})"
    F["present_past_information"] = (s_ok and h_ok, f"{s_txt}; {h_txt}")
    # present_future_information (market expectations, not knowledge of the future)
    if hist_ok and ev.side_now is not None:
        chg = ev.side_now - ev.hist[0][1]
        t_ok = chg >= -TREND_AGAINST
        t_txt = f"trend of our side over ~24h {chg:+.4f} (against-us limit -{TREND_AGAINST})"
    else:
        t_ok, t_txt = False, "no price history to read the market's trend"
    fut = inp.close_time is not None and inp.close_time > now
    if ev.catalyst is None:
        c_ok, c_txt = True, "scheduled catalyst: not detectable from this venue's data (not counted against)"
    else:
        c_ok, c_txt = (not ev.catalyst[0]), f"scheduled catalyst check: {ev.catalyst[1]}"
    F["present_future_information"] = (t_ok and fut and c_ok,
                                       f"[market expectations, not knowledge of the future] {t_txt}; close ahead {fut}; {c_txt}")
    # arbitrageInformation
    if ev.cross:
        worst = min(ev.cross, key=lambda c: c[1])
        ours = float(inp.ask) if inp.ask is not None else None
        arb = [c for c in ev.cross if len(c) > 3 and c[3] is not None and ours is not None and ours + c[3] < 1]
        if ours is None:
            F["arbitrageInformation"] = (False, "no price of our side to compare")
        else:
            ok = bool(arb) or worst[1] >= ours - CROSS_WORSE
            F["arbitrageInformation"] = (ok, "cross-venue: " + "; ".join(f"{c[0]} prices our side {c[1]:.4f} ({c[2]})" for c in ev.cross)
                                         + f"; our price {ours:.4f}; materially-worse limit {CROSS_WORSE}" + ("; free cross-venue arbitrage found" if arb else ""))
    elif ev.internal is not None:
        o, txt = ev.internal
        ok = o < 0 or o <= MAX_OVERROUND
        F["arbitrageInformation"] = (ok, f"no comparable market on another venue ({'; '.join(ev.cross_notes) or 'none matched'}); internal check: {txt}"
                                     + ("; free arbitrage" if o < 0 else ""))
    else:
        F["arbitrageInformation"] = (False, f"no comparable ({'; '.join(ev.cross_notes) or 'no cross-venue match and no internal two-sided quote'})")
    # true_information
    if ev.second is None:
        F["true_information"] = (False, "no second endpoint available" + (f" ({'; '.join(ev.errors)})" if ev.errors else ""))
    else:
        kind, agrees, txt = ev.second
        F["true_information"] = (bool(agrees), f"second endpoint ({kind}): {txt}")
    return F


# ============================================================================ collectors (GET only)
_cache: dict = {}


def _settled_kalshi_counts():
    if "k_settled" not in _cache:
        from .categories import category_of, load_series
        ser = load_series()
        by_series: dict = {}
        by_cat: dict = {}
        for l in (DATA / "universe.jsonl").read_text().splitlines():
            d = json.loads(l)
            s = d["t"].split("-")[0]
            by_series[s] = by_series.get(s, 0) + 1
            c = category_of(ser, d["e"])
            by_cat[c] = by_cat.get(c, 0) + 1
        _cache["k_settled"] = (by_series, by_cat)
    return _cache["k_settled"]


def kalshi_evidence(k, m_raw: dict, side: str, category: str, ask) -> WayEvidence:
    """m_raw: the raw market object from GET /markets/{ticker} fetched in this run."""
    from .kalshi import parse_market
    ev = WayEvidence("kalshi", fetched_this_run=True)
    m = parse_market(m_raw)
    ev.state_ok = m.status == "active" and m.result == ""
    ev.state_text = f"status '{m.status}' result '{m.result}'"
    by_series, by_cat = _settled_kalshi_counts()
    s = m.event_ticker.split("-")[0]
    if by_series.get(s):
        ev.settled_n, ev.settled_scope = by_series[s], f"series {s}"
    else:
        ev.settled_n, ev.settled_scope = by_cat.get(category, 0), f"category {category} (series {s} has 0 settled markets in the recorded universe)"
    # own price history: hourly candlesticks, last ~30h
    end = int(time.time())
    try:
        cs = k.batch_candlesticks([m.ticker], end - 30 * 3600, end, 60)
        candles = cs[0].get("candlesticks", []) if cs else []
        pts = []
        for c in candles:
            ya, yb = _f(c.get("yes_ask", {}).get("close_dollars")), _f(c.get("yes_bid", {}).get("close_dollars"))
            if ya is None or yb is None:
                continue
            mid_yes = (ya + yb) / 2
            pts.append((c["end_period_ts"], mid_yes if side == "yes" else 1 - mid_yes))
        ev.hist = pts
        ev.hist_note = "Kalshi GET /markets/candlesticks hourly, mid of yes bid/ask" + (" (NO = 1 - YES mid)" if side == "no" else "")
    except Exception as e:  # noqa: BLE001
        ev.errors.append(f"candlesticks: {type(e).__name__}: {e}")
        ev.hist_note = f"candlesticks failed: {e}"
    ya, yb = _f(m_raw.get("yes_ask_dollars")), _f(m_raw.get("yes_bid_dollars"))
    if ya is not None and yb is not None:
        mid_yes = (ya + yb) / 2
        ev.side_now = mid_yes if side == "yes" else 1 - mid_yes
    # internal arbitrage check: YES ask + NO ask
    na = _f(m_raw.get("no_ask_dollars"))
    if ya is not None and na is not None and ya > 0 and na > 0:
        o = ya + na - 1
        ev.internal = (o, f"YES ask {ya:.4f} + NO ask {na:.4f} = {ya + na:.4f}, overround {o:+.4f} (max {MAX_OVERROUND})")
    # true information: orderbook endpoint (separate from /markets) -> derived asks
    try:
        ob = k._get(f"/markets/{m.ticker}/orderbook").get("orderbook_fp") or {}
        ybids = [_f(p) for p, _ in ob.get("yes_dollars") or []]
        nbids = [_f(p) for p, _ in ob.get("no_dollars") or []]
        derived = None
        if side == "yes" and nbids:
            derived = 1 - max(nbids)
        if side == "no" and ybids:
            derived = 1 - max(ybids)
        if derived is None:
            ev.second = ("price", False, "orderbook has no opposing bids, so no second price for our side")
        else:
            tick = float(m.tick_at(Decimal(str(ask))) or Decimal("0.01"))
            diff = abs(derived - float(ask))
            ev.second = ("price", diff <= tick + TRUE_TOL, f"GET /markets/{{ticker}}/orderbook implies {side.upper()} ask {derived:.4f} vs quote {float(ask):.4f}, diff {diff:.4f}, tolerance {tick + TRUE_TOL:.4f}")
    except Exception as e:  # noqa: BLE001
        ev.errors.append(f"orderbook: {type(e).__name__}: {e}")
    # cross-venue: Kalshi <-> Polymarket only for sports moneylines (handled by the sportsbook collector); other Kalshi markets: no strict matcher
    ev.cross_notes.append("no strict same-event matcher implemented for this Kalshi market type")
    return ev


# ------------------------------------------------------------------ cross-venue helpers
def _pm_search(q: str) -> list[dict]:
    from .httpx_util import PublicGet
    key = ("pms", q)
    if key not in _cache:
        g = PublicGet("https://gamma-api.polymarket.com", min_interval=0.05)
        d = g.get("/public-search", {"q": q, "limit_per_type": 10})
        _cache[key] = (d or {}).get("events") or []
    return _cache[key]


def _pm_clob_best_ask(token: str) -> float | None:
    """Best (lowest) ask for a token: the executable price, used for the free-arbitrage test."""
    from .httpx_util import PublicGet
    c = PublicGet("https://clob.polymarket.com", min_interval=0.05)
    b = c.get("/book", {"token_id": token}) or {}
    asks = [_f(x["price"]) for x in b.get("asks") or []]
    return min(asks) if asks else None


def _pm_clob_mid(token: str) -> float | None:
    from .httpx_util import PublicGet
    c = PublicGet("https://clob.polymarket.com", min_interval=0.05)
    b = c.get("/book", {"token_id": token}) or {}
    bids = [_f(x["price"]) for x in b.get("bids") or []]
    asks = [_f(x["price"]) for x in b.get("asks") or []]
    if not bids or not asks:
        return None
    return (max(bids) + min(asks)) / 2


def _kalshi_game_markets(series: str) -> list[dict]:
    from .kalshi import KalshiPublic
    key = ("kg", series)
    if key not in _cache:
        k = KalshiPublic()
        out, cursor = [], ""
        for _ in range(10):
            p = {"series_ticker": series, "status": "open", "limit": 1000}
            if cursor:
                p["cursor"] = cursor
            d = k._get("/markets", p)
            out += d.get("markets", [])
            cursor = d.get("cursor") or ""
            if not cursor:
                break
        _cache[key] = out
    return _cache[key]


KALSHI_GAME_SERIES = {"ncaab": "KXNCAAMBGAME", "nba": "KXNBAGAME", "nfl": "KXNFLGAME", "nhl": "KXNHLGAME", "cfb": "KXNCAAFGAME"}
PM_PREFIX = {"ncaab": "cbb-", "nba": "nba-", "nfl": "nfl-", "nhl": "nhl-", "cfb": "cfb-"}


def _norm(s: str) -> str:
    return "".join(ch for ch in (s or "").lower() if ch.isalnum())


def sports_cross(league: str, home: dict, away: dict, start: datetime, side: str) -> tuple[list, list]:
    """Find the SAME game on Polymarket and Kalshi. Match requires BOTH teams and the game date; otherwise no match (never guessed).
    Returns (cross list [(venue, our-side price, label, opposite price or None)], notes)."""
    cross, notes = [], []
    et = start.astimezone(timezone(timedelta(hours=-5)))
    dates = {et.strftime("%Y-%m-%d"), (et + timedelta(days=1)).strftime("%Y-%m-%d"), (et - timedelta(days=1)).strftime("%Y-%m-%d")}
    # Polymarket
    try:
        evs = _pm_search(f"{away['displayName']} {home['displayName']}")
        hit = None
        for e in evs:
            slug = e.get("slug") or ""
            if not slug.startswith(PM_PREFIX.get(league, "??")) or e.get("closed"):
                continue
            if not any(dd in slug for dd in dates):
                continue
            for mk in e.get("markets") or []:
                try:
                    outs = json.loads(mk["outcomes"])
                except (KeyError, ValueError, TypeError):
                    continue
                if len(outs) == 2 and {_norm(o) for o in outs} == {_norm(home["displayName"]), _norm(away["displayName"])} and not mk.get("closed"):
                    hit = (e, mk, outs)
                    break
            if hit:
                break
        if hit:
            e, mk, outs = hit
            toks = json.loads(mk["clobTokenIds"])
            want = _norm(home["displayName"] if side == "home" else away["displayName"])
            i = 0 if _norm(outs[0]) == want else 1
            px = _pm_clob_mid(toks[i])
            opp = _pm_clob_best_ask(toks[1 - i])     # executable ask of the OTHER outcome (a mid would fake an arb)
            if px is None:
                pr = json.loads(mk["outcomePrices"])
                px = float(pr[i])
                opp = float(pr[1 - i])
                lab = f"Polymarket {e['slug']} gamma outcomePrices"
            else:
                lab = f"Polymarket {e['slug']} CLOB mid"
            cross.append(("Polymarket", px, lab, opp))
        else:
            notes.append("Polymarket: no open event with both teams and the game date")
    except Exception as e:  # noqa: BLE001
        notes.append(f"Polymarket search failed: {type(e).__name__}: {e}")
    # Kalshi
    try:
        series = KALSHI_GAME_SERIES.get(league)
        ms = _kalshi_game_markets(series) if series else []
        tag = et.strftime("%y%b%d").upper()
        want_ab = (home if side == "home" else away)["abbreviation"].upper()
        other_ab = (away if side == "home" else home)["abbreviation"].upper()
        found = None
        for mk in ms:
            ev_t = mk.get("event_ticker", "")
            suffix = ev_t.split("-")[-1]
            if suffix.startswith(tag) and suffix.endswith(want_ab) and other_ab in suffix and mk.get("ticker", "").endswith("-" + want_ab):
                found = mk
                break
        if found:
            ya, yb = _f(found.get("yes_ask_dollars")), _f(found.get("yes_bid_dollars"))
            if ya is not None and yb is not None:
                no_ask = _f(found.get("no_ask_dollars"))
            cross.append(("Kalshi", (ya + yb) / 2, f"Kalshi {found['ticker']} mid of yes bid/ask", no_ask if no_ask and no_ask < 1 else None))
        else:
            notes.append(f"Kalshi {series}: no open market with both team abbreviations {other_ab}/{want_ab} on {tag}")
    except Exception as e:  # noqa: BLE001
        notes.append(f"Kalshi lookup failed: {type(e).__name__}: {e}")
    return cross, notes


def sportsbook_evidence(league: str, eid: str, side: str, ask) -> WayEvidence:
    from .sportsbook import CORE, LEAGUES, SITE, DK, american_to_decimal
    from .httpx_util import PublicGet
    ev = WayEvidence("sportsbook", fetched_this_run=True)
    site = PublicGet(SITE, min_interval=0.02, user_agent=None)
    core = PublicGet(CORE, min_interval=0.02, user_agent=None)
    sport, lg = LEAGUES[league].split("/")
    try:
        summ = site.get(f"/{LEAGUES[league]}/summary", {"event": eid})
    except Exception as e:  # noqa: BLE001
        ev.errors.append(f"ESPN summary: {e}")
        return ev
    comp = summ["header"]["competitions"][0]
    st = comp["status"]["type"]
    ev.state_ok = st.get("state") == "pre" and not st.get("completed")
    ev.state_text = f"ESPN state '{st.get('state')}' ({st.get('name')})"
    teams = {t["homeAway"]: t["team"] for t in comp["competitors"]}
    start = datetime.fromisoformat(comp["date"].replace("Z", "+00:00"))
    rows = [json.loads(l) for l in (DATA / "sb_rows.jsonl").read_text().splitlines()]
    ev.settled_n = sum(1 for r in rows if r["cat"] == league and r["line"] == "close")
    ev.settled_scope = f"league {league} (DraftKings closing lines, recorded)"
    item = None
    try:
        d = core.get(f"/{sport}/leagues/{lg}/events/{eid}/competitions/{eid}/odds")
        item = next((it for it in (d or {}).get("items", []) if (it.get("provider") or {}).get("id") == DK), None)
    except Exception as e:  # noqa: BLE001
        ev.errors.append(f"ESPN core odds: {e}")
    if item is None:
        ev.hist_note = "no DraftKings odds item"
        return ev

    def ml(which, sd):
        t = item.get(f"{sd}TeamOdds") or {}
        try:
            if which == "current":
                return american_to_decimal(t.get("moneyLine"))
            return american_to_decimal(t[which]["moneyLine"]["american"])
        except (KeyError, TypeError):
            return None
    cur_s, cur_o = ml("current", side), ml("current", "away" if side == "home" else "home")
    op_s, op_o = ml("open", side), ml("open", "away" if side == "home" else "home")

    def nv(a, b):
        return (1 / a) / (1 / a + 1 / b) if a and b else None
    p_open, p_cur = nv(op_s, op_o), nv(cur_s, cur_o)
    ev.side_now = p_cur
    if p_open is not None and p_cur is not None:
        ev.hist = [(0, p_open), (1, p_cur)]
        ev.hist_note = "DraftKings OPENING line vs CURRENT line, no-vig probability of our side (ESPN core odds)"
    else:
        ev.hist_note = "opening or current DraftKings line missing"
    if cur_s and cur_o:
        o = 1 / cur_s + 1 / cur_o - 1
        ev.internal = (o, f"two-sided booksum 1/{cur_s:.3f} + 1/{cur_o:.3f} = {1 / cur_s + 1 / cur_o:.4f}, vig {o:+.4f} (max {MAX_OVERROUND})")
    # second endpoint: ESPN summary pickcenter (site API) DraftKings moneylines vs core odds
    pc = next((p for p in summ.get("pickcenter") or [] if (p.get("provider") or {}).get("id") == DK), None)
    if pc is None or cur_s is None:
        ev.second = ("price", False, "ESPN summary pickcenter has no DraftKings moneyline to compare")
    else:
        try:
            a2 = american_to_decimal((pc.get(f"{side}TeamOdds") or {}).get("moneyLine"))
            d2 = abs(1 / a2 - 1 / cur_s)
            ev.second = ("price", d2 <= 0.001 + TRUE_TOL, f"ESPN summary pickcenter implied {1 / a2:.4f} vs core odds implied {1 / cur_s:.4f}, diff {d2:.4f}")
        except (TypeError, ZeroDivisionError):
            ev.second = ("price", False, "pickcenter moneyline unreadable")
    cross, notes = sports_cross(league, teams["home"], teams["away"], start, side)
    ev.cross, ev.cross_notes = cross, notes
    return ev


def polymarket_evidence(ticker: str, ask) -> WayEvidence:
    from .polymarket import Polymarket
    pm = Polymarket()
    ev = WayEvidence("polymarket", fetched_this_run=True)
    cid, i = ticker.split(":")
    i = int(i)
    try:
        d = pm.gamma.get("/markets", {"condition_ids": cid})
        m = d[0] if d else None
    except Exception as e:  # noqa: BLE001
        ev.errors.append(f"gamma market: {e}")
        m = None
    if not m:
        ev.state_text = "market not returned by gamma"
        return ev
    ev.state_ok = bool(m.get("active")) and not m.get("closed") and bool(m.get("acceptingOrders"))
    ev.state_text = f"active {m.get('active')} closed {m.get('closed')} acceptingOrders {m.get('acceptingOrders')}"
    from .polymarket import category_of
    cat = category_of(m)
    rows = [json.loads(l) for l in (DATA / "pm_rows.jsonl").read_text().splitlines()]
    ev.settled_n = sum(1 for r in rows if r["cat"] == cat)
    ev.settled_scope = f"Polymarket category '{cat}' (recorded settled rows)"
    toks = json.loads(m["clobTokenIds"])
    end = int(time.time())
    try:
        h = pm.history(toks[i], end - 30 * 3600, end, 3600)
        ev.hist = [(p["timestamp"], float(p["price"])) for p in h if p.get("price") is not None]
        ev.hist_note = "Polymarket data-api v2 prices-history of our outcome token, hourly"
    except Exception as e:  # noqa: BLE001
        ev.hist_note = f"prices-history failed: {e}"
    try:
        b = pm.clob.get("/book", {"token_id": toks[i]}) or {}
        bids = [_f(x["price"]) for x in b.get("bids") or []]
        asks = [_f(x["price"]) for x in b.get("asks") or []]
        if bids and asks:
            ev.side_now = (max(bids) + min(asks)) / 2
        b2 = pm.clob.get("/book", {"token_id": toks[1 - i]}) or {}
        asks2 = [_f(x["price"]) for x in b2.get("asks") or []]
        if asks and asks2:
            o = min(asks) + min(asks2) - 1
            ev.internal = (o, f"best ask our side {min(asks):.4f} + best ask other side {min(asks2):.4f} = {min(asks) + min(asks2):.4f}, overround {o:+.4f}")
        if asks:
            gp = [float(x) for x in json.loads(m["outcomePrices"])]
            if bids:
                mid = (max(bids) + min(asks)) / 2
                diff = abs(gp[i] - mid)
                ev.second = ("price", diff <= 0.02, f"gamma outcomePrices our side {gp[i]:.4f} vs CLOB book mid {mid:.4f}, diff {diff:.4f}, tolerance 0.02")
            else:
                ev.second = ("status", bool(m.get("active")) and not m.get("closed"), f"no CLOB bid; gamma status active {m.get('active')} closed {m.get('closed')}")
    except Exception as e:  # noqa: BLE001
        ev.errors.append(f"clob book: {e}")
    ev.cross_notes.append("no strict same-event matcher implemented for this Polymarket market type")
    return ev


def simple_evidence(venue: str, note: str) -> WayEvidence:
    ev = WayEvidence(venue, fetched_this_run=False)
    ev.hist_note = note
    ev.cross_notes.append(note)
    return ev
