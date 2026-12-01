"""2025 kickoff and cutoff table (Amendment 41 decision 4, Amendment 42 decisions 1 and 2).

features/game_times.py's load_schedule keeps only 2010 to 2024, so this module has
a loader of its own. It reads exactly READ_COLS from the pinned schedules file and
stops unless the file's SHA-256 is the pinned one. The kickoff rule, the cutoff rule
and the version 1 rule are imported from features/game_times.py, not copied, and
the team codes are mapped and checked with features/ids.py. No line, score, result,
total or odds column is read.

A cutoff table is not a model feature (Amendment 41 decision 4).
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import pandas as pd

from features.game_times import READ_COLS, SCHEDULES, cutoff, exclusion_reason, kickoff
from features.ids import map_and_check

SCHEDULES_SHA256 = "5d5d5143ad01eff372401eda29bc8e43cb3f41f78c4de23a4fb282d26b8c241e"
SEASON = 2025
V1_COUNT_2025 = 258  # the review's count (Amendment 41 decision 1)
COLS = ["game_id", "season", "week", "game_type", "gameday", "weekday", "away_team", "home_team",
        "in_v1", "kickoff_utc", "cutoff_utc"]


class StopRun(RuntimeError):
    """A stop check failed; the run must not continue."""


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_schedule(seasons=(SEASON,), path: Path = SCHEDULES,
                  expected_sha256: str = SCHEDULES_SHA256) -> pd.DataFrame:
    """Schedule rows of the given seasons, READ_COLS only, team codes mapped and checked."""
    got = sha256(path)
    if got != expected_sha256:
        raise StopRun(f"schedules file {path} has SHA-256 {got}, expected {expected_sha256}")
    g = pd.read_parquet(path, columns=READ_COLS)
    g = g[g.season.isin(list(seasons))].copy()
    for side in ["home_team", "away_team"]:
        g[side] = map_and_check(g[side], f"schedules {side}")
    return g.reset_index(drop=True)


def table(sched: pd.DataFrame) -> pd.DataFrame:
    """Per game: ids, teams, version 1 flag, kickoff and cutoff in UTC."""
    g = sched.copy()
    g["weekday"] = pd.to_datetime(g.gameday, format="%Y-%m-%d").dt.day_name()
    g["kickoff_utc"] = kickoff(g.gameday, g.gametime).dt.tz_convert("UTC")
    g["cutoff_utc"] = cutoff(g.gameday, g.weekday).dt.tz_convert("UTC")
    g["in_v1"] = exclusion_reason(g).isna().to_numpy()
    return g[COLS].sort_values(["kickoff_utc", "game_id"]).reset_index(drop=True)


def check_v1_count(t: pd.DataFrame, expected: int = V1_COUNT_2025) -> int:
    n = int(t.in_v1.sum())
    if n != expected:
        raise StopRun(f"{n} version 1 games in {SEASON}, expected {expected}")
    return n


def build_2025(path: Path = SCHEDULES) -> pd.DataFrame:
    t = table(load_schedule((SEASON,), path))
    n = check_v1_count(t)
    print(f"{SEASON} schedule: {len(t)} games, {n} version 1", flush=True)
    return t
