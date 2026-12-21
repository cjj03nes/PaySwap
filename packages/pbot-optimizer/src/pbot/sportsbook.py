"""Sportsbook-odds PAPER adapter. Keyless public data only: ESPN's public site/core APIs, which embed DraftKings moneylines.

What this is NOT: Stake and PrizePicks (excluded: they ban bots, have no API, and are not available in AZ/US). Nothing is bet, no account exists.
A paper "bet" is the favourite on a moneyline at the quoted DraftKings price; the sportsbook's vig is already inside that price.

Real-API notes (verified Dec 14, 2026):
  * ESPN scoreboard date RANGES are refused (HTTP 400): one request per day per league.
  * the scoreboard 'odds' field is empty for finished games; the odds live at
    sports.core.api.espn.com/v2/sports/<sport>/leagues/<league>/events/<id>/competitions/<id>/odds (provider 100 = DraftKings), with
    open / close / current moneylines per team.
  * only OPEN and CLOSE lines exist historically (no time series), so calibration uses the CLOSING no-vig probability (bucket '<2d').
    Live scans are restricted to games starting within 48h and use the CURRENT line as a stand-in for the closing line: a disclosed approximation.
Calibration key = favourite's NO-VIG probability  p_nv = (1/D_fav) / (1/D_fav + 1/D_dog).  Break-even price paid = 1/D_fav (> p_nv by the vig).
"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from .config import Config
from .httpx_util import PublicGet
from .model import build_table, wilson_lower, wilson_upper
from .paperbook import GCand, qualify

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data"
LEAGUES = {"nba": "basketball/nba", "nhl": "hockey/nhl", "nfl": "football/nfl", "cfb": "football/college-football",
           "ncaab": "basketball/mens-college-basketball"}
SITE = "https://site.api.espn.com/apis/site/v2/sports"
CORE = "https://sports.core.api.espn.com/v2/sports"
DK = "100"


def american_to_decimal(a) -> float | None:
    try:
        v = float(str(a).replace("+", "").strip())
    except (TypeError, ValueError):
        return None
    if v == 0:
        return None
    return 1 + v / 100 if v > 0 else 1 + 100 / abs(v)


def no_vig(dec_home: float, dec_away: float) -> tuple[float, float]:
    ih, ia = 1 / dec_home, 1 / dec_away
    return ih / (ih + ia), ia / (ih + ia)


def favourite(dec_home: float, dec_away: float) -> dict:
    ph, pa = no_vig(dec_home, dec_away)
    side = "home" if dec_home <= dec_away else "away"
    d = dec_home if side == "home" else dec_away
    return {"side": side, "p_nv": ph if side == "home" else pa, "dec": d, "price": 1 / d, "overround": 1 / dec_home + 1 / dec_away - 1}


def pnl_per_1000(dec: float, win: bool) -> float:
    return 1000.0 * (dec - 1) if win else -1000.0


def parse_odds(item: dict, which: str) -> tuple[float, float] | None:
    """(dec_home, dec_away) for 'open' | 'close' | 'current' from an ESPN core odds item."""
    try:
        h, a = item["homeTeamOdds"], item["awayTeamOdds"]
        if which == "current":
            dh, da = american_to_decimal(h.get("moneyLine")), american_to_decimal(a.get("moneyLine"))
        else:
            dh = american_to_decimal(h[which]["moneyLine"]["american"])
            da = american_to_decimal(a[which]["moneyLine"]["american"])
    except (KeyError, TypeError):
        return None
    return (dh, da) if dh and da else None


class ESPN:
    def __init__(self):
        self.site = PublicGet(SITE, min_interval=0.02, user_agent=None)
        self.core = PublicGet(CORE, min_interval=0.02, user_agent=None)

    def day(self, league: str, day: str) -> list[dict]:
        p = {"dates": day, "limit": 400}
        if league in ("ncaab",):
            p["groups"] = 50
        d = self.site.get(f"/{LEAGUES[league]}/scoreboard", p)
        return (d or {}).get("events", [])

    def odds(self, league: str, eid: str) -> dict | None:
        sport, lg = LEAGUES[league].split("/")
        d = self.core.get(f"/{sport}/leagues/{lg}/events/{eid}/competitions/{eid}/odds")
        for it in (d or {}).get("items", []):
            if (it.get("provider") or {}).get("id") == DK:
                return it
        return None


def _event_info(e: dict) -> dict | None:
    c = e["competitions"][0]
    comp = {t["homeAway"]: t for t in c["competitors"]}
    if "home" not in comp or "away" not in comp:
        return None
    return {"id": e["id"], "date": e["date"], "state": e["status"]["type"]["state"], "completed": e["status"]["type"].get("completed", False),
            "home": comp["home"]["team"]["abbreviation"], "away": comp["away"]["team"]["abbreviation"],
            "home_win": comp["home"].get("winner"), "away_win": comp["away"].get("winner"), "name": e.get("name", "")}


def collect(days: int = 75, workers: int = 6, log=print) -> dict:
    DATA.mkdir(exist_ok=True)
    es = ESPN()
    today = datetime.now(timezone.utc).date()
    jobs = [(lg, (today - timedelta(days=k)).strftime("%Y%m%d")) for lg in LEAGUES for k in range(1, days + 1)]

    def day_work(j):
        lg, day = j
        return lg, [i for e in es.day(lg, day) if (i := _event_info(e)) and i["completed"] and i["state"] == "post"]

    games = []
    with ThreadPoolExecutor(workers) as ex:
        for lg, evs in ex.map(day_work, jobs):
            games += [{**g, "league": lg} for g in evs]
    log(f"completed games found (5 leagues, last {days} days): {len(games)}")

    def odds_work(g):
        try:
            return g, es.odds(g["league"], g["id"])
        except RuntimeError as e:
            return g, e

    rows, no_odds, failed, ties = [], 0, 0, 0
    with ThreadPoolExecutor(workers) as ex:
        for k, (g, it) in enumerate(ex.map(odds_work, games), 1):
            if isinstance(it, Exception):
                failed += 1
                continue
            if it is None:
                no_odds += 1
                continue
            if g["home_win"] == g["away_win"]:
                ties += 1
                continue
            for which in ("close", "open"):
                o = parse_odds(it, which)
                if not o:
                    continue
                f = favourite(*o)
                win = (g["home_win"] if f["side"] == "home" else g["away_win"]) is True
                rows.append({"t": f"{g['league']}:{g['id']}", "event": f"{g['league']}:{g['id']}", "p": round(f["p_nv"], 5), "price": round(f["price"], 5),
                             "dec": round(f["dec"], 4), "win": win, "ttc": "<2d", "cat": g["league"], "line": which,
                             "c": int(datetime.fromisoformat(g["date"].replace("Z", "+00:00")).timestamp())})
            if k % 500 == 0:
                log(f"  odds fetched for {k}/{len(games)} games")
    if games and failed > 0.2 * len(games):
        raise RuntimeError(f"ESPN core odds API failed for {failed}/{len(games)} games - stopping, not using partial data")
    (DATA / "sb_rows.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
    return {"games": len(games), "no_draftkings_odds": no_odds, "fetch_failed": failed, "ties_or_no_winner": ties, "rows": len(rows),
            "api_calls": es.site.calls + es.core.calls}


def load_rows(line: str = "close") -> list[dict]:
    return [r for r in (json.loads(l) for l in (DATA / "sb_rows.jsonl").read_text().splitlines() if l.strip()) if r["line"] == line]


def calibrate(cfg: Config) -> tuple[dict, dict]:
    rows = load_rows("close")
    table = build_table(rows, float(cfg.lb_z))
    meta = {"rows": len(rows), "events": len({r["event"] for r in rows}), "lb_z": float(cfg.lb_z), "line": "closing no-vig",
            "first": datetime.fromtimestamp(min(r["c"] for r in rows), timezone.utc).isoformat(),
            "last": datetime.fromtimestamp(max(r["c"] for r in rows), timezone.utc).isoformat(),
            "built": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    (DATA / "sb_calibration.json").write_text(json.dumps({"meta": meta, "table": table}))
    return table, meta


def load_table() -> tuple[dict, dict]:
    d = json.loads((DATA / "sb_calibration.json").read_text())
    return d["table"], d["meta"]


def selected(table, rows, cfg: Config):
    from .model import lookup
    sel = []
    for r in rows:
        pm = lookup(table, r["cat"], r["ttc"], r["p"], cfg.min_n_eff, float(cfg.lb_z))
        if pm and (cfg.min_p_model is None or pm.p_model >= float(cfg.min_p_model)) and pm.p_model - r["price"] > float(cfg.min_edge):
            sel.append({**r, "p_model": pm.p_model})
    return sel


def summarize_sel(sel: list[dict]) -> dict:
    if not sel:
        return {"n": 0}
    n, k = len(sel), sum(r["win"] for r in sel)
    return {"n": n, "wins": k, "hit_rate": k / n, "wilson95": (wilson_lower(k, n), wilson_upper(k, n)),
            "ev_per_1000": sum(pnl_per_1000(r["dec"], r["win"]) for r in sel) / n}


def descriptive(rows: list[dict]) -> list[dict]:
    """Realised favourite win rate by no-vig bucket, all leagues pooled (so the reader sees whether ANY bucket reaches 98%)."""
    from .model import PRICE_EDGES, price_bucket
    out = {}
    for r in rows:
        out.setdefault(price_bucket(r["p"]), []).append(r)
    res = []
    for b, rs in sorted(out.items(), key=lambda kv: kv[0] or ""):
        n, k = len(rs), sum(r["win"] for r in rs)
        res.append({"bucket": b, "n": n, "wins": k, "hit": k / n, "lb067": wilson_lower(k, n, 0.67), "lb196": wilson_lower(k, n),
                    "mean_no_vig": sum(r["p"] for r in rs) / n, "mean_price": sum(r["price"] for r in rs) / n,
                    "ev_per_1000": sum(pnl_per_1000(r["dec"], r["win"]) for r in rs) / n})
    return res


def oos_test(cfg: Config) -> dict:
    rows = sorted(load_rows("close"), key=lambda r: r["c"])
    cut = rows[int(len(rows) * 0.7)]["c"]
    train, test = [r for r in rows if r["c"] < cut], [r for r in rows if r["c"] >= cut]
    table = build_table(train, float(cfg.lb_z))
    return {"train": len(train), "test": len(test), "selected": summarize_sel(selected(table, test, cfg))}


def scan(cfg: Config, table: dict, now: datetime | None = None) -> tuple[list[GCand], dict]:
    now = now or datetime.now(timezone.utc)
    es = ESPN()
    stats = {"games_listed": 0, "starting_within_48h": 0, "with_dk_odds": 0}
    cands: list[GCand] = []
    days = [(now + timedelta(days=k)).strftime("%Y%m%d") for k in range(0, int(cfg.max_days_to_resolution) + 1)]
    for lg in LEAGUES:
        for day in days:
            for e in es.day(lg, day):
                i = _event_info(e)
                if not i or i["state"] != "pre":
                    continue
                stats["games_listed"] += 1
                start = datetime.fromisoformat(i["date"].replace("Z", "+00:00"))
                hrs = (start - now).total_seconds() / 3600
                if hrs < cfg.min_hours_to_resolution or hrs > 48:       # calibration covers the closing line only ('<2d')
                    continue
                stats["starting_within_48h"] += 1
                it = es.odds(lg, i["id"])
                o = parse_odds(it, "current") if it else None
                if not o:
                    continue
                stats["with_dk_odds"] += 1
                f = favourite(*o)
                ask = Decimal(str(round(f["price"], 4)))
                q = qualify(cfg, table, lg, "<2d", f["p_nv"], ask, Decimal("0"))
                if q:
                    p_model, pmod, edge = q
                    team = i["home"] if f["side"] == "home" else i["away"]
                    cands.append(GCand("sportsbook", f"{lg}:{i['id']}:{f['side']}", f"{lg}:{i['id']}", f"{i['name']} - {team} moneyline", f["side"], ask,
                                       Decimal("1000000"), start, lg, p_model, pmod.level, pmod.key, pmod.n_eff, Decimal("0"), edge,
                                       note=f"DraftKings via ESPN, decimal {f['dec']:.3f}, no-vig p {f['p_nv']:.4f}; ask_size is NOT real depth (none published)",
                                       status="pre", result="", quoted_at=datetime.now(timezone.utc), tick=Decimal("0.001")))
    cands.sort(key=lambda c: float(c.edge), reverse=True)
    done = datetime.now(timezone.utc)
    from .zeropoint_luck import Source
    stats["scan_complete"] = True
    stats["sources"] = [Source("ESPN scoreboard (games, start times)", SITE, done), Source("ESPN core odds, DraftKings line (current)", CORE, done),
                        Source("ESPN settled games + DraftKings closing lines -> calibration table", CORE, datetime.fromtimestamp((DATA / "sb_calibration.json").stat().st_mtime, timezone.utc))]
    return cands, stats


def resolve_factory():
    es = ESPN()

    def resolve(p: dict):
        lg, eid, side = p["ticker"].split(":")
        d = es.site.get(f"/{LEAGUES[lg]}/summary", {"event": eid})
        if not d:
            return None
        st = d["header"]["competitions"][0]["status"]["type"]
        if not st.get("completed"):
            return None
        comp = {t["homeAway"]: t for t in d["header"]["competitions"][0]["competitors"]}
        w = {k: v.get("winner") for k, v in comp.items()}
        if w["home"] == w["away"]:
            return "void/no winner"
        return "won" if w[side] else "lost"
    return resolve
