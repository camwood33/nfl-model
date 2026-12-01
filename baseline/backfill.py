"""Kalshi 2025 backfill (Amendment 41 decision 13; Amendment 42 decisions 1, 3 and 5; Amendment 43).

    caffeinate -i nohup env PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -u -m baseline.backfill --approved \
        > data/historical/kalshi_2025.log 2>&1 &

Started from a Terminal window, never inside Claude Code, only after Cam approves the run.

What it does:
- Reads the 2025 schedule through baseline/cutoffs.py (READ_COLS only, pinned SHA-256, 258 version 1 games).
- GET /historical/cutoff, recorded in the manifest.
- Lists every KXNFLSPREAD and KXNFLTOTAL market on the historical route (/historical/markets, paged by
  cursor; the historical route has no events listing) and groups them into events by event_ticker.
- Each event's season is the year of its ticker date, minus 1 in January or February; events of any other
  season are counted and dropped. Preseason (season 2025, ticker date before 2025-09-04) is counted and
  dropped (Amendment 43 decisions 5 and 6).
- The teams are read from the event ticker by trying every split into two known Kalshi codes (away then
  home); no split or more than one stops the run. Kalshi JAC is nflverse JAX; LA and WAS are unchanged.
- Each event is matched on (season, away, home). With one candidate game, the ticker date must be within
  7 days of its gameday, else the run stops. With more than one, the event goes to the one game within 7
  days; none or more than one stops the run (Amendment 43 decisions 1 to 4). Events matching no game, or a
  game outside version 1, are counted and kept out.
- Stops unless every version 1 game has exactly one spread event and exactly one total event.
- For every market of a matched version 1 game: the market record (from the listing) and candles.
  1-minute from 120 minutes before the cutoff to the cutoff, 1-minute from 120 minutes before kickoff to
  kickoff, 60-minute from the market's open_time to its close_time, each split into requests of at most
  5,000 candles.
- Raw prices only, no fee. Candles of both routes normalise to one schema in dollars, route per row.

Run behaviour (Amendment 42 decision 5): one progress line per game; at most 10 requests per second; on
HTTP 429 or 5xx, retries with doubling waits (1, 2, 4, 8, 16 s), at most 5 times, then stops naming the
request; any other HTTP error or a network error stops at once. Every response is saved as received before
it is parsed. A rerun skips responses already saved and records each start in the manifest.

Output, git-ignored, in data/historical/kalshi_2025/: raw/, markets.parquet, candles.parquet, manifest.json.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pandas as pd

from baseline.cutoffs import SEASON, StopRun, build_2025, sha256
from features.ids import CURRENT_CODES, map_and_check

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "historical" / "kalshi_2025"
STATUS_PATHS = ["baseline", "score", "features", "tuning", "tests", "docs/backtest_rules_v1.md"]

BASE_URL = "https://api.elections.kalshi.com/trade-api/v2"
SERIES = ("KXNFLSPREAD", "KXNFLTOTAL")
HISTORICAL, LIVE = "historical", "live"
LIST_LIMIT = 1000
MAX_CANDLES = 5000
MIN_INTERVAL_S = 0.1           # at most 10 requests per second
RETRIES = 5
FIRST_WAIT_S = 1.0
TIMEOUT_S = 30
WINDOW_S = 120 * 60            # 1-minute windows: 120 minutes
MATCH_DAYS = 7
PRESEASON_BEFORE = date(2025, 9, 4)

KALSHI_TO_NFLVERSE = {"JAC": "JAX"}  # docs/data_sources.md section 2; LA and WAS are unchanged in 2025
KALSHI_CODES = frozenset((CURRENT_CODES - set(KALSHI_TO_NFLVERSE.values())) | set(KALSHI_TO_NFLVERSE))
MONTHS = {m: i for i, m in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], start=1)}

PRICE_FIELDS = {"yes_bid": ("open", "high", "low", "close"),
                "yes_ask": ("open", "high", "low", "close"),
                "price": ("open", "high", "low", "close", "mean", "previous")}
PRICE_COLS = [f"{g}_{f}" for g, fs in PRICE_FIELDS.items() for f in fs]
NORM_COLS = ["end_period_ts", "end_period_utc", *PRICE_COLS, "volume", "open_interest", "route"]
CANDLE_COLS = ["ticker", "event_ticker", "series", "game_id", "window", "period_interval", *NORM_COLS]
MARKET_COLS = ["ticker", "event_ticker", "series", "game_id", "floor_strike", "strike_type", "status",
               "open_time", "close_time", "result", "settlement_ts", "rules_primary", "rules_secondary",
               "yes_sub_title", "team", "route"]


def now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


# --- normalising ------------------------------------------------------------------------------------------

def _names(route: str) -> tuple[str, str, str]:
    """(price suffix, volume key, open interest key) per route, from the saved fixtures."""
    if route == HISTORICAL:
        return "", "volume", "open_interest"
    if route == LIVE:
        return "_dollars", "volume_fp", "open_interest_fp"
    raise ValueError(f"unknown route {route}")


def _num(v) -> float:
    """A decimal string as float; None or a missing key is NaN. No fee and no rescaling: values are dollars."""
    if v is None:
        return float("nan")
    if not isinstance(v, str):
        raise StopRun(f"candle value {v!r} is not a decimal string")
    return float(Decimal(v))


def normalise_candles(resp: dict, route: str) -> pd.DataFrame:
    """One row per candle, NORM_COLS, prices in dollars.

    Stops on any key the route's naming does not know, so a change of names or units cannot pass silently.
    An absent key (the live route leaves out the trade price fields of a period with no trade) is NaN, the
    same as the historical route's null.
    """
    suffix, vol, oi = _names(route)
    allowed_top = {"end_period_ts", vol, oi, *PRICE_FIELDS}
    rows = []
    for c in resp.get("candlesticks") or []:
        extra = set(c) - allowed_top
        if extra:
            raise StopRun(f"{route} candle has unknown keys {sorted(extra)}")
        row = {"end_period_ts": int(c["end_period_ts"])}
        for g, fs in PRICE_FIELDS.items():
            sub = c.get(g) or {}
            unknown = set(sub) - {f + suffix for f in fs}
            if unknown:
                raise StopRun(f"{route} candle {g} has unknown keys {sorted(unknown)}")
            for f in fs:
                row[f"{g}_{f}"] = _num(sub.get(f + suffix))
        row["volume"] = _num(c.get(vol))
        row["open_interest"] = _num(c.get(oi))
        row["route"] = route
        rows.append(row)
    d = pd.DataFrame(rows, columns=[c for c in NORM_COLS if c != "end_period_utc"])
    d["end_period_ts"] = d.end_period_ts.astype("int64")
    d.insert(1, "end_period_utc", pd.to_datetime(d.end_period_ts, unit="s", utc=True))
    for c in PRICE_COLS + ["volume", "open_interest"]:
        d[c] = d[c].astype("float64")
    return d


def _ts(s: str | None):
    return pd.Timestamp(s).tz_convert("UTC") if s else pd.NaT


# --- tickers and matching ---------------------------------------------------------------------------------

def to_nflverse(code: str) -> str:
    return KALSHI_TO_NFLVERSE.get(code, code)


def ticker_date(event_ticker: str) -> date:
    """The YYMONDD date of an event ticker such as KXNFLSPREAD-25SEP07SFSEA."""
    part = event_ticker.split("-", 1)[1] if "-" in event_ticker else ""
    m = re.fullmatch(r"(\d{2})([A-Z]{3})(\d{2})[A-Z]+", part)
    if not m or m.group(2) not in MONTHS:
        raise StopRun(f"event ticker {event_ticker} has no YYMONDD date")
    return date(2000 + int(m.group(1)), MONTHS[m.group(2)], int(m.group(3)))


def event_season(d: date) -> int:
    """Amendment 43 decision 5: the ticker date's year, minus 1 in January or February."""
    return d.year - 1 if d.month in (1, 2) else d.year


def split_teams(event_ticker: str, codes=KALSHI_CODES) -> tuple[str, str]:
    """(away, home) in nflverse codes, from the only split of the ticker's team part into two known codes."""
    teams = event_ticker.split("-", 1)[1][7:]
    splits = [(teams[:i], teams[i:]) for i in range(1, len(teams)) if teams[:i] in codes and teams[i:] in codes]
    if len(splits) != 1:
        raise StopRun(f"event ticker {event_ticker}: {len(splits)} splits of {teams!r} into two known codes")
    away, home = (to_nflverse(c) for c in splits[0])
    if codes is KALSHI_CODES:
        map_and_check(pd.Series([away, home]), f"event {event_ticker}")
    return away, home


def spread_team(ticker: str, event_ticker: str, away: str, home: str) -> str:
    """The team of a spread market, from the ticker suffix (e.g. -CLE10); stops unless one of the two."""
    suffix = ticker[len(event_ticker) + 1:] if ticker.startswith(event_ticker + "-") else ""
    m = re.fullmatch(r"([A-Z]+)\d+", suffix)
    team = to_nflverse(m.group(1)) if m else None
    if team not in (away, home):
        raise StopRun(f"spread market {ticker}: suffix team {team} is not {away} or {home}")
    return team


def classify_events(event_tickers, games: pd.DataFrame) -> tuple[dict, dict]:
    """Map each event ticker to a game_id, or count it as dropped. Returns (matches, report).

    games: baseline.cutoffs.table rows of the season, every game type. Stops per Amendment 43.
    """
    gamedays = pd.to_datetime(games.gameday, format="%Y-%m-%d").dt.date.tolist()
    by_key: dict = {}
    for gid, season, away, home, gd in zip(games.game_id, games.season, games.away_team, games.home_team,
                                           gamedays):
        by_key.setdefault((int(season), away, home), []).append((gid, gd))
    matches, other_season, preseason, no_game = {}, [], [], []
    for ev in sorted(set(event_tickers)):
        d = ticker_date(ev)
        if event_season(d) != SEASON:
            other_season.append(ev)
            continue
        if d < PRESEASON_BEFORE:
            preseason.append(ev)
            continue
        away, home = split_teams(ev)
        cands = by_key.get((SEASON, away, home), [])
        if not cands:
            no_game.append(ev)
            continue
        near = [gid for gid, gd in cands if abs((gd - d).days) <= MATCH_DAYS]
        if len(cands) == 1 and not near:
            raise StopRun(f"event {ev}: its only game {cands[0][0]} is more than {MATCH_DAYS} days from "
                          f"the ticker date {d}")
        if len(near) != 1:
            raise StopRun(f"event {ev}: {len(near)} of {len(cands)} candidate games within {MATCH_DAYS} days")
        matches[ev] = near[0]
    v1 = set(games.game_id[games.in_v1])
    report = {"events": len(set(event_tickers)), "other_season": len(other_season), "preseason": len(preseason),
              "no_game": no_game, "matched": len(matches),
              "matched_outside_v1": sorted(ev for ev, g in matches.items() if g not in v1),
              "matched_v1": sum(g in v1 for g in matches.values())}
    return matches, report


def check_v1_events(matches: dict, games: pd.DataFrame) -> dict:
    """Stop unless every version 1 game has exactly one spread and exactly one total event."""
    v1 = list(games.game_id[games.in_v1])
    counts = {(g, s): 0 for g in v1 for s in SERIES}
    for ev, g in matches.items():
        key = (g, ev.split("-", 1)[0])
        if key in counts:
            counts[key] += 1
    bad = {f"{g} {s}": n for (g, s), n in counts.items() if n != 1}
    if bad:
        raise StopRun(f"version 1 games without exactly one event per series ({len(bad)}): "
                      f"{dict(list(bad.items())[:10])}")
    return {"v1_games": len(v1), "v1_games_matched": len(v1), "match_rate_v1": f"{len(v1)}/{len(v1)}"}


# --- windows ----------------------------------------------------------------------------------------------

def split_window(start: int, end: int, interval_min: int) -> list[tuple[int, int]]:
    """[start, end] in consecutive pieces of at most MAX_CANDLES candles each."""
    step = MAX_CANDLES * interval_min * 60
    out, s = [], start
    while s < end:
        e = min(s + step, end)
        out.append((s, e))
        s = e
    return out


def candle_requests(market: dict, cutoff_ts: int, kickoff_ts: int) -> list[tuple[str, int, int, int]]:
    """(window, interval in minutes, start_ts, end_ts) for one market (Amendment 41 decision 13)."""
    reqs = [("cutoff_1m", 1, s, e) for s, e in split_window(cutoff_ts - WINDOW_S, cutoff_ts, 1)]
    reqs += [("kickoff_1m", 1, s, e) for s, e in split_window(kickoff_ts - WINDOW_S, kickoff_ts, 1)]
    o, c = (int(_ts(market[k]).timestamp()) for k in ("open_time", "close_time"))
    reqs += [("life_60m", 60, s, e) for s, e in split_window(o, c, 60)]
    return reqs


# --- HTTP -------------------------------------------------------------------------------------------------

class Client:
    """Public GETs, saved as received under raw/ before parsing, at most 10 per second, with retries."""

    def __init__(self, raw: Path, session=None, sleep=time.sleep, clock=time.monotonic):
        if session is None:
            import requests
            session = requests.Session()
        self.raw, self.session, self.sleep, self.clock = raw, session, sleep, clock
        self.requests = self.skipped = 0
        self.first_request = self.last_request = None
        self._last = None

    def _throttle(self) -> None:
        if self._last is not None:
            wait = MIN_INTERVAL_S - (self.clock() - self._last)
            if wait > 0:
                self.sleep(wait)
        self._last = self.clock()

    @staticmethod
    def _save(path: Path, content: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".part")
        tmp.write_bytes(content)
        os.replace(tmp, path)

    def get(self, path: str, params: dict, key: str) -> dict:
        f = self.raw / key
        if f.exists():
            self.skipped += 1
            return json.loads(f.read_bytes())
        what = f"GET {path} {params}"
        for attempt in range(RETRIES + 1):
            self._throttle()
            self.first_request = self.first_request or now()
            try:
                r = self.session.get(BASE_URL + path, params=params, timeout=TIMEOUT_S)
            except Exception as e:  # network error: stop at once, naming the request
                raise StopRun(f"{what}: {type(e).__name__}: {e}") from e
            finally:
                self.requests += 1
                self.last_request = now()
            if r.status_code == 200:
                self._save(f, r.content)
                return json.loads(r.content)
            self._save(self.raw / "errors" / f"{key[:-5]}__try{attempt}__{r.status_code}.json", r.content)
            if r.status_code == 429 or 500 <= r.status_code < 600:
                if attempt == RETRIES:
                    raise StopRun(f"{what}: HTTP {r.status_code} after {RETRIES} retries")
                self.sleep(FIRST_WAIT_S * 2 ** attempt)
                continue
            raise StopRun(f"{what}: HTTP {r.status_code}")
        raise AssertionError("unreachable")


def list_markets(client: Client, series: str) -> list[dict]:
    """Every market of a series on the historical route, paged by cursor."""
    out, cursor, page, seen = [], None, 1, set()
    while True:
        params = {"series_ticker": series, "limit": LIST_LIMIT, **({"cursor": cursor} if cursor else {})}
        d = client.get("/historical/markets", params, f"list/{series}_p{page:04d}.json")
        ms = d.get("markets") or []
        for m in ms:
            if not str(m.get("event_ticker", "")).startswith(series + "-"):
                raise StopRun(f"{series} listing returned {m.get('ticker')} of event {m.get('event_ticker')}")
        out += ms
        cursor = d.get("cursor") or None
        print(f"listing {series}: page {page}, {len(out):,} markets, requests {client.requests}", flush=True)
        if not cursor or not ms:
            return out
        if cursor in seen:
            raise StopRun(f"{series} listing repeated a cursor at page {page}")
        seen.add(cursor)
        page += 1


def market_row(m: dict, series: str, game_id: str, away: str, home: str) -> dict:
    return {"ticker": m["ticker"], "event_ticker": m["event_ticker"], "series": series, "game_id": game_id,
            "floor_strike": m.get("floor_strike"), "strike_type": m.get("strike_type"), "status": m.get("status"),
            "open_time": _ts(m.get("open_time")), "close_time": _ts(m.get("close_time")),
            "result": m.get("result"), "settlement_ts": _ts(m.get("settlement_ts")),
            "rules_primary": m.get("rules_primary"), "rules_secondary": m.get("rules_secondary"),
            "yes_sub_title": m.get("yes_sub_title"),
            "team": spread_team(m["ticker"], m["event_ticker"], away, home) if series == "KXNFLSPREAD" else None,
            "route": HISTORICAL}


# --- run --------------------------------------------------------------------------------------------------

def git_head() -> str:
    return subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True,
                          check=True).stdout.strip()


def uncommitted() -> list[str]:
    r = subprocess.run(["git", "-C", str(ROOT), "status", "--porcelain", "--", *STATUS_PATHS],
                       capture_output=True, text=True, check=True)
    return r.stdout.splitlines()


def gate(approved: bool, status=uncommitted) -> str | None:
    if not approved:
        return "the backfill needs --approved (Amendment 41 decision 13: it runs only after Cam approves it)"
    changes = status()
    if changes:
        return f"uncommitted changes in {', '.join(STATUS_PATHS)}: {changes[:5]}"
    return None


def ensure_ignored(path: Path) -> None:
    if subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-q", str(path / "manifest.json")]).returncode != 0:
        raise RuntimeError(f"{path} is not git-ignored")


def _write_manifest(out: Path, manifest: dict) -> None:
    tmp = out / "manifest.json.part"
    tmp.write_text(json.dumps(manifest, indent=2, default=str))
    os.replace(tmp, out / "manifest.json")


def run(out: Path = OUT, games: pd.DataFrame | None = None, client: Client | None = None,
        head: str | None = None) -> int:
    out.mkdir(parents=True, exist_ok=True)
    raw = out / "raw"
    t0 = time.time()
    mpath = out / "manifest.json"
    manifest = json.loads(mpath.read_text()) if mpath.exists() else {}
    start = {"start": now(), "git_head": head or git_head()}
    manifest.setdefault("run_starts", []).append(start)
    manifest["base_url"] = BASE_URL
    _write_manifest(out, manifest)
    print(f"git HEAD {start['git_head']}; start {start['start']}", flush=True)

    games = build_2025() if games is None else games
    client = client or Client(raw)
    manifest["historical_cutoff"] = client.get("/historical/cutoff", {}, "historical_cutoff.json")

    by_event: dict = {}
    for s in SERIES:
        for m in list_markets(client, s):
            by_event.setdefault(m["event_ticker"], []).append(m)
    matches, report = classify_events(by_event, games)
    report.update(check_v1_events(matches, games))
    print(f"match: {json.dumps(report)}", flush=True)
    manifest["match_report"] = report
    _write_manifest(out, manifest)

    g = games.set_index("game_id")
    v1 = list(games.game_id[games.in_v1])
    markets, candles = [], []
    for i, gid in enumerate(v1, start=1):
        r = g.loc[gid]
        cut, kick = int(r.cutoff_utc.timestamp()), int(r.kickoff_utc.timestamp())
        for ev in sorted(ev for ev, m in matches.items() if m == gid):
            series = ev.split("-", 1)[0]
            for m in sorted(by_event[ev], key=lambda m: m["ticker"]):
                markets.append(market_row(m, series, gid, r.away_team, r.home_team))
                for window, interval, s, e in candle_requests(m, cut, kick):
                    d = client.get(f"/historical/markets/{m['ticker']}/candlesticks",
                                   {"start_ts": s, "end_ts": e, "period_interval": interval},
                                   f"candles/{m['ticker']}/{window}_{s}_{e}.json")
                    c = normalise_candles(d, HISTORICAL)
                    c = c.assign(ticker=m["ticker"], event_ticker=ev, series=series, game_id=gid, window=window,
                                 period_interval=interval)
                    candles.append(c[CANDLE_COLS])
        print(f"game {i}/{len(v1)} {gid}: requests {client.requests} (saved responses reused "
              f"{client.skipped}), elapsed {time.time() - t0:.0f}s", flush=True)

    mk = pd.DataFrame(markets, columns=MARKET_COLS)
    cd = pd.concat(candles, ignore_index=True) if candles else pd.DataFrame(columns=CANDLE_COLS)
    cd = cd.drop_duplicates(["ticker", "window", "end_period_ts"]).reset_index(drop=True)
    mk.to_parquet(out / "markets.parquet", index=False)
    cd.to_parquet(out / "candles.parquet", index=False)
    start.update({"end": now(), "requests": client.requests, "responses_reused": client.skipped,
                  "first_request": client.first_request, "last_request": client.last_request})
    manifest["files"] = {name: {"sha256": sha256(out / name), "rows": int(len(df))}
                         for name, df in (("markets.parquet", mk), ("candles.parquet", cd))}
    manifest["raw_files"] = sum(1 for _ in raw.rglob("*.json"))
    _write_manifest(out, manifest)
    print(f"end {start['end']}: {len(mk):,} markets, {len(cd):,} candles, {client.requests} requests, "
          f"{time.time() - t0:.0f}s; wrote {out}", flush=True)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Kalshi 2025 backfill (Amendments 41 to 43)")
    ap.add_argument("--approved", action="store_true")
    a = ap.parse_args(argv)
    why = gate(a.approved)
    if why:
        print(f"refusing the backfill: {why}")
        return 2
    OUT.mkdir(parents=True, exist_ok=True)
    ensure_ignored(OUT)
    try:
        return run()
    except StopRun as e:
        print(f"STOPPED: {e}", flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
