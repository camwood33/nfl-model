"""Kalshi backfill and 2025 cutoff table (Amendments 41 to 43). Synthetic data and saved fixtures only.

Every network call is faked; a guard fails the test if a socket connection or a real HTTP request is tried.
"""
from __future__ import annotations

import json
import socket
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import pandas as pd

from baseline import backfill as B
from baseline import cutoffs as C
from features.game_times import READ_COLS, SCHEDULES

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests" / "fixtures"
GAME_TIMES = ROOT / "data" / "historical" / "derived" / "game_times.parquet"

_patchers = []


def _no_network(*a, **k):
    raise AssertionError("network call attempted in tests/test_kalshi_backfill.py")


def setUpModule():
    import requests
    for target in (mock.patch.object(socket.socket, "connect", _no_network),
                   mock.patch.object(requests.Session, "send", _no_network)):
        _patchers.append(target)
        target.start()


def tearDownModule():
    while _patchers:
        _patchers.pop().stop()


def fixture(name: str) -> dict:
    return json.loads((FIX / name).read_text())


def sched(rows) -> pd.DataFrame:
    """Synthetic schedule rows: (game_id, game_type, gameday, gametime, away, home)."""
    out = []
    for gid, gt, gd, tm, away, home in rows:
        season = int(gd[:4]) - (1 if gd[5:7] in ("01", "02") else 0)
        out.append({"game_id": gid, "season": season, "week": int(gid.split("_")[1]), "game_type": gt,
                    "gameday": gd, "gametime": tm, "home_team": home, "away_team": away, "location": "Home"})
    return pd.DataFrame(out, columns=READ_COLS)


GAMES = C.table(sched([
    ("2025_01_SF_SEA", "REG", "2025-09-07", "16:05", "SF", "SEA"),     # Sunday, version 1
    ("2025_20_SF_SEA", "DIV", "2026-01-17", "16:30", "SF", "SEA"),     # playoff rematch, not version 1
    ("2025_18_CAR_TB", "REG", "2026-01-03", "16:30", "CAR", "TB"),     # Saturday, not version 1, ticker 26JAN04
    ("2025_02_NYG_DAL", "REG", "2025-09-14", "13:00", "NYG", "DAL"),   # Sunday, version 1
    ("2025_05_ATL_NO", "REG", "2025-10-05", "13:00", "ATL", "NO"),     # same pairing a week apart (synthetic)
    ("2025_06_ATL_NO", "REG", "2025-10-12", "13:00", "ATL", "NO"),
]))


class FakeResponse:
    def __init__(self, status: int, content: bytes):
        self.status_code, self.content = status, content


class FakeSession:
    """Returns queued responses (or raises queued exceptions), or routes by URL with a function."""

    def __init__(self, queue=None, route=None):
        self.queue, self.route, self.calls = list(queue or []), route, []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, dict(params or {})))
        if self.route:
            return self.route(url, params or {})
        item = self.queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class Clock:
    def __init__(self, step=1.0):
        self.t, self.step = 0.0, step

    def __call__(self):
        self.t += self.step
        return self.t


# --- step 1 fixtures and the normaliser ------------------------------------------------------------------

class Normaliser(unittest.TestCase):
    def test_historical_fixture_plain_names_in_dollars(self):
        raw = fixture("kalshi_hist_candles_KXNFLTOTAL-25AUG21NENYG-0_60m.json")
        d = B.normalise_candles(raw, B.HISTORICAL)
        self.assertEqual(len(d), 49)
        self.assertEqual(list(d.columns), B.NORM_COLS)
        first = raw["candlesticks"][0]
        self.assertEqual(d.yes_bid_close.iloc[0], 0.05)          # "0.0500" is $0.05, not 0.05 cents
        self.assertEqual(d.yes_ask_close.iloc[0], 1.0)           # "1.0000" is $1.00
        self.assertEqual(d.end_period_ts.iloc[0], first["end_period_ts"])
        self.assertEqual(str(d.end_period_utc.iloc[0]), "2025-08-19 01:00:00+00:00")
        self.assertTrue(d.price_close.isna().all())              # historical: null when nothing traded
        self.assertTrue((d.route == "historical").all())

    def test_live_fixture_suffixed_names_in_dollars(self):
        raw = fixture("kalshi_live_candles_KXNFLSPREAD-26NOV29LVCLE-CLE10_1m.json")
        d = B.normalise_candles(raw, B.LIVE)
        self.assertEqual(len(d), 120)
        self.assertEqual(list(d.columns), B.NORM_COLS)
        last = d.iloc[-1]
        self.assertEqual((last.yes_ask_close, last.yes_bid_close, last.price_close), (0.01, 0.0, 0.01))
        self.assertEqual((last.volume, last.open_interest), (61.88, 773347.28))
        # live leaves out trade price fields of a minute with no trade; they become NaN like historical nulls
        missing = sum("close_dollars" not in c.get("price", {}) for c in raw["candlesticks"])
        self.assertEqual(int(d.price_close.isna().sum()), missing)

    def test_both_routes_give_the_same_schema(self):
        h = B.normalise_candles(fixture("kalshi_hist_candles_KXNFLTOTAL-25AUG21NENYG-0_60m.json"), B.HISTORICAL)
        lv = B.normalise_candles(fixture("kalshi_live_candles_KXNFLSPREAD-26NOV29LVCLE-CLE10_60m.json"), B.LIVE)
        self.assertEqual(list(h.columns), list(lv.columns))
        self.assertEqual(dict(h.dtypes.astype(str)), dict(lv.dtypes.astype(str)))
        self.assertEqual(lv.price_mean.iloc[-1], 0.4531)

    def test_empty_fixture(self):
        d = B.normalise_candles(fixture("kalshi_hist_candles_KXNFLSPREAD-25AUG21NENYG-NE1_1m.json"), B.HISTORICAL)
        self.assertEqual((len(d), list(d.columns)), (0, B.NORM_COLS))

    def test_wrong_route_names_stop(self):
        with self.assertRaises(C.StopRun):
            B.normalise_candles(fixture("kalshi_hist_candles_KXNFLTOTAL-25AUG21NENYG-0_60m.json"), B.LIVE)
        with self.assertRaises(C.StopRun):
            B.normalise_candles(fixture("kalshi_live_candles_KXNFLSPREAD-26NOV29LVCLE-CLE10_1m.json"),
                                B.HISTORICAL)

    def test_non_string_value_stops(self):
        bad = {"candlesticks": [{"end_period_ts": 1, "yes_ask": {"close": 5}}]}
        with self.assertRaises(C.StopRun):
            B.normalise_candles(bad, B.HISTORICAL)

    def test_no_fee_applied(self):
        for name, route in (("kalshi_live_candles_KXNFLSPREAD-26NOV29LVCLE-CLE10_60m.json", B.LIVE),
                            ("kalshi_hist_candles_KXNFLTOTAL-25AUG21NENYG-0_60m.json", B.HISTORICAL)):
            raw = fixture(name)
            d = B.normalise_candles(raw, route)
            sfx = "_dollars" if route == B.LIVE else ""
            for side in ("yes_ask", "yes_bid"):
                expect = [float(c[side]["close" + sfx]) for c in raw["candlesticks"]]
                self.assertEqual(d[f"{side}_close"].tolist(), expect)


# --- cutoffs.py ------------------------------------------------------------------------------------------

class Cutoffs(unittest.TestCase):
    @unittest.skipUnless(GAME_TIMES.exists() and SCHEDULES.exists(), "local data/historical files needed")
    def test_equals_game_times_parquet_2010_to_2024(self):
        t = C.table(C.load_schedule(range(2010, 2025))).set_index("game_id").sort_index()
        ref = pd.read_parquet(GAME_TIMES, columns=["game_id", "kickoff_et", "cutoff_et"]).set_index("game_id")
        ref = ref.sort_index()
        self.assertEqual(list(t.index), list(ref.index))
        self.assertTrue((t.cutoff_utc == ref.cutoff_et.dt.tz_convert("UTC")).all())
        self.assertTrue((t.kickoff_utc == ref.kickoff_et.dt.tz_convert("UTC")).all())

    @unittest.skipUnless(SCHEDULES.exists(), "local schedules file needed")
    def test_2025_has_258_version_1_games(self):
        with mock.patch("builtins.print"):
            self.assertEqual(int(C.build_2025().in_v1.sum()), 258)

    def test_utc_across_2025_11_02(self):
        t = C.table(sched([
            ("2025_08_A", "REG", "2025-10-26", "13:00", "MIA", "ATL"),   # Sunday, EDT
            ("2025_09_A", "REG", "2025-11-02", "13:00", "CHI", "CIN"),   # Sunday of the change, EST
            ("2025_10_A", "REG", "2025-11-09", "13:00", "BUF", "MIA"),   # Sunday, EST
        ])).set_index("game_id")
        k, c = t.kickoff_utc.astype(str), t.cutoff_utc.astype(str)
        self.assertEqual(k["2025_08_A"], "2025-10-26 17:00:00+00:00")
        self.assertEqual(c["2025_08_A"], "2025-10-25 00:00:00+00:00")   # Fri 24 Oct 20:00 EDT
        self.assertEqual(k["2025_09_A"], "2025-11-02 18:00:00+00:00")   # 13:00 EST
        self.assertEqual(c["2025_09_A"], "2025-11-01 00:00:00+00:00")   # Fri 31 Oct 20:00 EDT
        self.assertEqual(k["2025_10_A"], "2025-11-09 18:00:00+00:00")
        self.assertEqual(c["2025_10_A"], "2025-11-08 01:00:00+00:00")   # Fri 7 Nov 20:00 EST

    def test_thursday_uses_wednesday(self):
        t = C.table(sched([("2025_10_B", "REG", "2025-11-06", "20:15", "LV", "DEN")]))
        self.assertEqual(t.weekday.iloc[0], "Thursday")
        self.assertEqual(str(t.cutoff_utc.iloc[0]), "2025-11-06 01:00:00+00:00")   # Wed 5 Nov 20:00 EST
        self.assertEqual(str(t.kickoff_utc.iloc[0]), "2025-11-07 01:15:00+00:00")
        self.assertTrue(t.in_v1.iloc[0])

    def test_version_1_rule_imported(self):
        self.assertEqual(dict(zip(GAMES.game_id, GAMES.in_v1)),
                         {"2025_01_SF_SEA": True, "2025_20_SF_SEA": False, "2025_18_CAR_TB": False,
                          "2025_02_NYG_DAL": True, "2025_05_ATL_NO": True, "2025_06_ATL_NO": True})

    def test_schedules_hash_stop(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "games.parquet"
            sched([("2025_01_X", "REG", "2025-09-07", "13:00", "SF", "SEA")]).to_parquet(p)
            with mock.patch.object(pd, "read_parquet") as rp, self.assertRaises(C.StopRun):
                C.load_schedule(path=p)
            rp.assert_not_called()

    @unittest.skipUnless(SCHEDULES.exists(), "local schedules file needed")
    def test_loader_reads_only_read_cols(self):
        real = pd.read_parquet
        with mock.patch.object(pd, "read_parquet", side_effect=lambda *a, **k: real(*a, **k)) as rp:
            g = C.load_schedule()
        self.assertEqual(rp.call_args.kwargs["columns"], READ_COLS)
        self.assertEqual(list(g.columns), READ_COLS)
        self.assertEqual(set(g.season), {2025})

    def test_v1_count_stop(self):
        with self.assertRaises(C.StopRun):
            C.check_v1_count(GAMES)


# --- tickers, codes and matching -------------------------------------------------------------------------

class Tickers(unittest.TestCase):
    def test_team_code_mapping(self):
        self.assertEqual([B.to_nflverse(c) for c in ("JAC", "LA", "WAS", "NE")], ["JAX", "LA", "WAS", "NE"])
        self.assertIn("JAC", B.KALSHI_CODES)
        self.assertNotIn("JAX", B.KALSHI_CODES)
        self.assertNotIn("LAR", B.KALSHI_CODES)
        self.assertEqual(len(B.KALSHI_CODES), 32)

    def test_split(self):
        self.assertEqual(B.split_teams("KXNFLSPREAD-25SEP07SFSEA"), ("SF", "SEA"))
        self.assertEqual(B.split_teams("KXNFLSPREAD-25NOV30LACAR"), ("LA", "CAR"))
        self.assertEqual(B.split_teams("KXNFLTOTAL-25SEP07JACTEN"), ("JAX", "TEN"))
        self.assertEqual(B.split_teams("KXNFLTOTAL-25SEP14LACLV"), ("LAC", "LV"))

    def test_every_real_pairing_splits_uniquely(self):
        for a in B.KALSHI_CODES:
            for h in B.KALSHI_CODES - {a}:
                self.assertEqual(B.split_teams(f"KXNFLSPREAD-25SEP07{a}{h}"), (B.to_nflverse(a), B.to_nflverse(h)))

    def test_split_stops(self):
        with self.assertRaises(C.StopRun):       # ambiguous: A+BC and AB+C
            B.split_teams("KX-25SEP07ABC", codes=frozenset({"A", "AB", "BC", "C"}))
        with self.assertRaises(C.StopRun):       # no split
            B.split_teams("KXNFLSPREAD-25SEP07QQQZZZ")
        with self.assertRaises(C.StopRun):       # the 2026 Rams code is not a 2025 code
            B.split_teams("KXNFLSPREAD-25SEP07LARSEA")

    def test_ticker_date_and_season(self):
        self.assertEqual(B.ticker_date("KXNFLSPREAD-26JAN04CARTB"), date(2026, 1, 4))
        self.assertEqual(B.event_season(date(2026, 1, 4)), 2025)
        self.assertEqual(B.event_season(date(2026, 2, 8)), 2025)
        self.assertEqual(B.event_season(date(2026, 3, 1)), 2026)
        self.assertEqual(B.event_season(date(2025, 9, 7)), 2025)
        with self.assertRaises(C.StopRun):
            B.ticker_date("KXNFLSPREAD-25XYZ07SFSEA")

    def test_spread_team_suffix(self):
        m = fixture("kalshi_hist_market_KXNFLSPREAD-25AUG21NENYG-NE1.json")["market"]
        self.assertEqual(B.spread_team(m["ticker"], m["event_ticker"], "NE", "NYG"), "NE")
        self.assertEqual(B.spread_team("KXNFLSPREAD-25SEP07JACTEN-JAC3", "KXNFLSPREAD-25SEP07JACTEN", "JAX", "TEN"),
                         "JAX")
        with self.assertRaises(C.StopRun):
            B.spread_team("KXNFLSPREAD-26NOV29LVCLE-NYG3", "KXNFLSPREAD-26NOV29LVCLE", "LV", "CLE")
        with self.assertRaises(C.StopRun):
            B.spread_team("KXNFLSPREAD-26NOV29LVCLE-CLE", "KXNFLSPREAD-26NOV29LVCLE", "LV", "CLE")


class Matching(unittest.TestCase):
    def test_match_and_drops(self):
        events = ["KXNFLSPREAD-25SEP07SFSEA", "KXNFLTOTAL-25SEP07SFSEA",
                  "KXNFLSPREAD-26JAN17SFSEA", "KXNFLSPREAD-26JAN18SFSEA",      # both go to the DIV game
                  "KXNFLSPREAD-26JAN04CARTB",                                  # moved game, ticker a day late
                  "KXNFLSPREAD-25SEP15NYGDAL", "KXNFLTOTAL-25SEP14NYGDAL",     # a day off, and exact
                  "KXNFLSPREAD-25AUG21NENYG",                                  # preseason
                  "KXNFLSPREAD-26OCT12BUFLAR", "KXNFLSPREAD-26SEP10DALPHI",    # season 2026
                  "KXNFLSPREAD-25SEP07MIAKC"]                                  # no game
        m, rep = B.classify_events(events, GAMES)
        self.assertEqual(m["KXNFLSPREAD-25SEP07SFSEA"], "2025_01_SF_SEA")
        self.assertEqual(m["KXNFLSPREAD-26JAN17SFSEA"], "2025_20_SF_SEA")
        self.assertEqual(m["KXNFLSPREAD-26JAN18SFSEA"], "2025_20_SF_SEA")
        self.assertEqual(m["KXNFLSPREAD-26JAN04CARTB"], "2025_18_CAR_TB")
        self.assertEqual(m["KXNFLSPREAD-25SEP15NYGDAL"], "2025_02_NYG_DAL")
        self.assertEqual((rep["preseason"], rep["other_season"]), (1, 2))
        self.assertEqual(rep["no_game"], ["KXNFLSPREAD-25SEP07MIAKC"])
        self.assertEqual(rep["matched_outside_v1"], ["KXNFLSPREAD-26JAN04CARTB", "KXNFLSPREAD-26JAN17SFSEA",
                                                     "KXNFLSPREAD-26JAN18SFSEA"])
        self.assertEqual(rep["matched_v1"], 4)

    def test_preseason_boundary(self):
        g = C.table(sched([("2025_01_DAL_PHI", "REG", "2025-09-04", "20:20", "DAL", "PHI")]))
        m, rep = B.classify_events(["KXNFLSPREAD-25SEP04DALPHI", "KXNFLSPREAD-25SEP03BUFMIA"], g)
        self.assertEqual(m, {"KXNFLSPREAD-25SEP04DALPHI": "2025_01_DAL_PHI"})
        self.assertEqual(rep["preseason"], 1)

    def test_single_candidate_more_than_7_days_off_stops(self):
        with self.assertRaises(C.StopRun):
            B.classify_events(["KXNFLSPREAD-25SEP22NYGDAL"], GAMES)
        m, _ = B.classify_events(["KXNFLSPREAD-25SEP21NYGDAL"], GAMES)          # 7 days: kept
        self.assertEqual(m, {"KXNFLSPREAD-25SEP21NYGDAL": "2025_02_NYG_DAL"})

    def test_several_candidates(self):
        with self.assertRaises(C.StopRun):                                       # both within 7 days
            B.classify_events(["KXNFLSPREAD-25OCT08ATLNO"], GAMES)
        with self.assertRaises(C.StopRun):                                       # none within 7 days
            B.classify_events(["KXNFLSPREAD-25NOV20SFSEA"], GAMES)
        m, _ = B.classify_events(["KXNFLSPREAD-25OCT13ATLNO"], GAMES)
        self.assertEqual(m, {"KXNFLSPREAD-25OCT13ATLNO": "2025_06_ATL_NO"})

    def test_v1_events_check(self):
        ok = {"KXNFLSPREAD-25SEP07SFSEA": "2025_01_SF_SEA", "KXNFLTOTAL-25SEP07SFSEA": "2025_01_SF_SEA"}
        g = GAMES[GAMES.game_id.isin(["2025_01_SF_SEA", "2025_20_SF_SEA"])]
        self.assertEqual(B.check_v1_events(ok, g)["v1_games"], 1)
        with self.assertRaises(C.StopRun):                                       # missing total event
            B.check_v1_events({"KXNFLSPREAD-25SEP07SFSEA": "2025_01_SF_SEA"}, g)
        with self.assertRaises(C.StopRun):                                       # duplicate spread event
            B.check_v1_events({**ok, "KXNFLSPREAD-25SEP08SFSEA": "2025_01_SF_SEA"}, g)
        both = {**ok, "KXNFLSPREAD-26JAN17SFSEA": "2025_20_SF_SEA", "KXNFLSPREAD-26JAN18SFSEA": "2025_20_SF_SEA"}
        self.assertEqual(B.check_v1_events(both, g)["v1_games"], 1)            # duplicates outside v1 kept out


# --- windows ---------------------------------------------------------------------------------------------

class Windows(unittest.TestCase):
    def test_candle_windows(self):
        m = {"open_time": "2025-09-01T00:00:00Z", "close_time": "2025-09-08T03:00:00Z"}
        cut, kick = 1757116800, 1757275500
        r = B.candle_requests(m, cut, kick)
        o = int(pd.Timestamp("2025-09-01T00:00:00Z").timestamp())
        c = int(pd.Timestamp("2025-09-08T03:00:00Z").timestamp())
        self.assertEqual(r, [("cutoff_1m", 1, cut - 7200, cut), ("kickoff_1m", 1, kick - 7200, kick),
                             ("life_60m", 60, o, c)])

    def test_5000_split(self):
        self.assertEqual(B.split_window(0, 12000 * 60, 1), [(0, 300000), (300000, 600000), (600000, 720000)])
        self.assertEqual(B.split_window(0, 5000 * 60, 1), [(0, 300000)])
        m = {"open_time": "2025-01-01T00:00:00Z", "close_time": "2025-10-08T00:00:00Z"}   # 6,720 hours
        life = [x for x in B.candle_requests(m, 10 ** 9, 10 ** 9) if x[0] == "life_60m"]
        self.assertEqual(len(life), 2)
        self.assertEqual(life[0][3] - life[0][2], 5000 * 3600)
        self.assertEqual(life[1][2], life[0][3])


# --- HTTP ------------------------------------------------------------------------------------------------

class Http(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.raw = Path(self.tmp.name)
        self.sleeps = []

    def tearDown(self):
        self.tmp.cleanup()

    def client(self, session, clock=None):
        return B.Client(self.raw, session=session, sleep=self.sleeps.append, clock=clock or Clock(1.0))

    def test_retry_then_success(self):
        s = FakeSession([FakeResponse(429, b"{}"), FakeResponse(503, b"{}"), FakeResponse(200, b'{"a": 1}')])
        self.assertEqual(self.client(s).get("/x", {}, "x.json"), {"a": 1})
        self.assertEqual(self.sleeps, [1.0, 2.0])
        self.assertEqual(len(list((self.raw / "errors").glob("*.json"))), 2)

    def test_stop_after_5_retries(self):
        s = FakeSession([FakeResponse(500, b"{}") for _ in range(6)])
        with self.assertRaises(C.StopRun) as e:
            self.client(s).get("/historical/markets/T/candlesticks", {"period_interval": 1}, "t.json")
        self.assertIn("/historical/markets/T/candlesticks", str(e.exception))
        self.assertEqual(len(s.calls), 6)
        self.assertEqual(self.sleeps, [1.0, 2.0, 4.0, 8.0, 16.0])
        self.assertFalse((self.raw / "t.json").exists())

    def test_other_errors_stop_at_once(self):
        s = FakeSession([FakeResponse(404, b"404 page not found")])
        with self.assertRaises(C.StopRun):
            self.client(s).get("/x", {}, "x.json")
        self.assertEqual(len(s.calls), 1)
        s = FakeSession([ConnectionError("down")])
        with self.assertRaises(C.StopRun):
            self.client(s).get("/x", {}, "x.json")
        self.assertEqual(len(s.calls), 1)

    def test_at_most_10_per_second(self):
        s = FakeSession([FakeResponse(200, b"{}") for _ in range(3)])
        c = self.client(s, clock=lambda: 0.0)
        for k in ("a", "b", "c"):
            c.get("/x", {}, f"{k}.json")
        self.assertEqual(self.sleeps, [B.MIN_INTERVAL_S, B.MIN_INTERVAL_S])

    def test_resume_skips_saved(self):
        (self.raw / "list").mkdir(parents=True)
        (self.raw / "list" / "s.json").write_bytes(b'{"saved": true}')
        s = FakeSession([])
        c = self.client(s)
        self.assertEqual(c.get("/x", {}, "list/s.json"), {"saved": True})
        self.assertEqual((len(s.calls), c.requests, c.skipped), (0, 0, 1))

    def test_saved_before_parsed(self):
        s = FakeSession([FakeResponse(200, b"not json")])
        with self.assertRaises(ValueError):
            self.client(s).get("/x", {}, "x.json")
        self.assertEqual((self.raw / "x.json").read_bytes(), b"not json")


# --- run gate and a synthetic end-to-end run -------------------------------------------------------------

class Gate(unittest.TestCase):
    def test_refuses_without_approved(self):
        self.assertIsNotNone(B.gate(False, status=lambda: []))
        with mock.patch.object(B, "run") as run, mock.patch.object(B, "uncommitted", return_value=[]), \
                mock.patch("builtins.print"):
            self.assertEqual(B.main([]), 2)
        run.assert_not_called()

    def test_refuses_with_uncommitted_changes(self):
        self.assertIsNotNone(B.gate(True, status=lambda: [" M baseline/backfill.py"]))
        self.assertIsNone(B.gate(True, status=lambda: []))
        with mock.patch.object(B, "run") as run, \
                mock.patch.object(B, "uncommitted", return_value=[" M tests/x.py"]), mock.patch("builtins.print"):
            self.assertEqual(B.main(["--approved"]), 2)
        run.assert_not_called()

    def test_status_paths(self):
        self.assertEqual(B.STATUS_PATHS, ["baseline", "score", "features", "tuning", "tests",
                                          "docs/backtest_rules_v1.md"])


def _hist_candle(ts: int) -> dict:
    p = {"close": "0.4500", "high": "0.4600", "low": "0.4400", "open": "0.4500"}
    return {"end_period_ts": ts, "open_interest": "10.00", "volume": "2.00", "yes_ask": dict(p), "yes_bid": dict(p),
            "price": {"close": None, "high": None, "low": None, "mean": None, "open": None, "previous": None}}


def _market(ticker, ev, strike):
    return {"ticker": ticker, "event_ticker": ev, "floor_strike": strike, "strike_type": "greater",
            "status": "finalized", "open_time": "2025-09-08T00:00:00Z", "close_time": "2025-09-15T03:00:00Z",
            "result": "no", "settlement_ts": "2025-09-15T03:30:00Z", "rules_primary": "r", "rules_secondary": "",
            "yes_sub_title": "s", "yes_ask_dollars": "0.5000"}


def _route(url, params):
    path = url[len(B.BASE_URL):]
    if path == "/historical/cutoff":
        return FakeResponse(200, b'{"market_settled_ts": "2026-10-01T00:00:00Z"}')
    if path == "/historical/markets":
        if params["series_ticker"] == "KXNFLSPREAD":
            ms = [_market("KXNFLSPREAD-25SEP14NYGDAL-DAL3", "KXNFLSPREAD-25SEP14NYGDAL", 3.5),
                  _market("KXNFLSPREAD-25SEP14NYGDAL-NYG3", "KXNFLSPREAD-25SEP14NYGDAL", 3.5),
                  _market("KXNFLSPREAD-25AUG21NENYG-NE1", "KXNFLSPREAD-25AUG21NENYG", 1.5)]
        else:
            ms = [_market("KXNFLTOTAL-25SEP14NYGDAL-44", "KXNFLTOTAL-25SEP14NYGDAL", 44.5)]
        if "cursor" not in params:
            return FakeResponse(200, json.dumps({"markets": ms[:1], "cursor": "c2"}).encode())
        return FakeResponse(200, json.dumps({"markets": ms[1:], "cursor": ""}).encode())
    if path.endswith("/candlesticks"):
        e = int(params["end_ts"])
        return FakeResponse(200, json.dumps({"candlesticks": [_hist_candle(e - 60), _hist_candle(e)],
                                             "ticker": path.split("/")[3]}).encode())
    raise AssertionError(f"unexpected {url}")


class EndToEnd(unittest.TestCase):
    def test_synthetic_run_and_rerun(self):
        games = GAMES[GAMES.game_id == "2025_02_NYG_DAL"].reset_index(drop=True)
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            s = FakeSession(route=_route)
            with mock.patch("builtins.print"):
                B.run(out, games=games, client=B.Client(out / "raw", session=s, sleep=lambda x: None), head="abc")
            first = len(s.calls)
            self.assertEqual(first, 1 + 4 + 3 * 3)   # cutoff, 2 pages x 2 series, 3 windows x 3 markets
            mk = pd.read_parquet(out / "markets.parquet")
            cd = pd.read_parquet(out / "candles.parquet")
            self.assertEqual(list(mk.columns), B.MARKET_COLS)
            self.assertEqual(list(cd.columns), B.CANDLE_COLS)
            self.assertEqual(sorted(mk.ticker), ["KXNFLSPREAD-25SEP14NYGDAL-DAL3", "KXNFLSPREAD-25SEP14NYGDAL-NYG3",
                                                 "KXNFLTOTAL-25SEP14NYGDAL-44"])
            self.assertEqual(dict(zip(mk.ticker, mk.team))["KXNFLSPREAD-25SEP14NYGDAL-NYG3"], "NYG")
            self.assertTrue((mk.game_id == "2025_02_NYG_DAL").all())
            self.assertNotIn("yes_ask_dollars", mk.columns)
            self.assertEqual(len(cd), 3 * 3 * 2)
            self.assertTrue((cd.yes_ask_close == 0.45).all())                    # raw, no fee
            g = games.iloc[0]
            self.assertEqual(cd[cd.window == "cutoff_1m"].end_period_ts.max(), int(g.cutoff_utc.timestamp()))
            self.assertEqual(cd[cd.window == "kickoff_1m"].end_period_ts.max(), int(g.kickoff_utc.timestamp()))
            man = json.loads((out / "manifest.json").read_text())
            self.assertEqual(man["files"]["candles.parquet"]["rows"], 18)
            self.assertEqual(man["match_report"]["preseason"], 1)
            self.assertEqual(man["match_report"]["match_rate_v1"], "1/1")
            self.assertEqual(man["historical_cutoff"]["market_settled_ts"], "2026-10-01T00:00:00Z")
            self.assertEqual(man["raw_files"], first)
            self.assertEqual(man["base_url"], B.BASE_URL)
            sha = man["files"]["candles.parquet"]["sha256"]
            with mock.patch("builtins.print"):
                B.run(out, games=games, client=B.Client(out / "raw", session=s, sleep=lambda x: None), head="abc")
            self.assertEqual(len(s.calls), first)                                 # rerun: nothing fetched
            man = json.loads((out / "manifest.json").read_text())
            self.assertEqual(len(man["run_starts"]), 2)
            self.assertEqual(man["files"]["candles.parquet"]["sha256"], sha)


if __name__ == "__main__":
    unittest.main()
