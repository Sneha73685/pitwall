"""Opt-in validation of red-flag pit-stop handling (H1) against real
FastF1 data from the local cache.

Skipped by default, and always in CI: it needs the locally populated
FastF1 cache (`data/fastf1_cache`, never committed). Nothing is downloaded:
each session's small timing pickles are *copied* out of that cache into a
temporary directory and loaded from there with FastF1 in offline mode, so
the real cache (including its HTTP cache database) is only ever read, never
opened for writing. Run it explicitly with:

    PITWALL_REAL_DATA_VALIDATION=1 uv run pytest tests/test_pit_stops_real_data.py -v

The expected counts were established during the H1 investigation by
classifying every pit-lane entry against session/track status: each race's
red-flag suspension entries are excluded, and only its genuine stops remain.
"""

import os
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import fastf1
import pandas as pd
import pytest
from fastf1.events import Event

from pitwall_pipeline.ingest import DEFAULT_FASTF1_CACHE_DIR
from pitwall_pipeline.models import PitStop
from pitwall_pipeline.normalize import normalize_stints
from pitwall_pipeline.providers.fastf1_provider import FastF1Provider

pytestmark = pytest.mark.skipif(
    os.environ.get("PITWALL_REAL_DATA_VALIDATION") != "1",
    reason="opt-in: set PITWALL_REAL_DATA_VALIDATION=1 with a local FastF1 cache",
)

# Everything Session.load(laps=True, telemetry=False, weather=False,
# messages=True) reads; the large car/position telemetry pickles are skipped.
_TIMING_PICKLES = (
    "_extended_timing_data",
    "timing_app_data",
    "session_status_data",
    "track_status_data",
    "lap_count",
    "driver_info",
    "session_info",
    "race_control_messages",
)


@pytest.fixture
def offline_cache(tmp_path: Path) -> Iterator[Path]:
    if not DEFAULT_FASTF1_CACHE_DIR.is_dir():
        pytest.fail(
            f"PITWALL_REAL_DATA_VALIDATION=1 but no FastF1 cache at {DEFAULT_FASTF1_CACHE_DIR}"
        )
    fastf1.Cache.enable_cache(str(tmp_path))
    fastf1.Cache.offline_mode(True)
    yield tmp_path
    fastf1.Cache.offline_mode(False)


def _load_race(cache: Path, season: int, event_dir_suffix: str) -> Any:
    """Load one race, offline, from a private copy of its cached timing data.

    The FastF1 Event is built from the cache directory's own name rather
    than fetched (fetching the schedule would need the HTTP cache): FastF1
    derives a session's cache path from the event name and dates, which
    the directory names encode exactly.
    """
    matches = sorted((DEFAULT_FASTF1_CACHE_DIR / str(season)).glob(f"*_{event_dir_suffix}/*_Race"))
    if len(matches) != 1:
        pytest.fail(f"Expected one cached {season} {event_dir_suffix} race, found {matches}")
    source = matches[0]
    target = cache / source.relative_to(DEFAULT_FASTF1_CACHE_DIR)
    target.mkdir(parents=True)
    for name in _TIMING_PICKLES:
        shutil.copy2(source / f"{name}.ff1pkl", target / f"{name}.ff1pkl")

    event_date, event_name = source.parent.name.split("_", 1)
    session_date = source.name.split("_", 1)[0]
    fields: dict[str, Any] = {
        "RoundNumber": 1,
        "Country": "",
        "Location": "",
        "OfficialEventName": event_name.replace("_", " "),
        "EventDate": pd.Timestamp(event_date),
        "EventName": event_name.replace("_", " "),
        "EventFormat": "conventional",
        "F1ApiSupport": True,
    }
    for slot in range(1, 5):
        fields[f"Session{slot}"] = None
        fields[f"Session{slot}Date"] = pd.NaT
        fields[f"Session{slot}DateUtc"] = pd.NaT
    fields["Session5"] = "Race"
    fields["Session5Date"] = pd.Timestamp(f"{session_date} 12:00")
    fields["Session5DateUtc"] = pd.Timestamp(f"{session_date} 12:00")

    session = fastf1.core.Session(
        Event(pd.Series(fields), year=season), "Race", f1_api_support=True
    )
    session.load(laps=True, telemetry=False, weather=False, messages=True)
    return session


def _pit_stops(session: Any, session_id: str) -> list[PitStop]:
    # The provider's own glue (status reading + suspension windows +
    # normalization), not a re-implementation of it.
    return FastF1Provider._normalize_pit_stops(session, session_id=session_id)


def _assert_genuine_stop_invariants(pit_stops: list[PitStop]) -> None:
    by_driver: dict[str, list[PitStop]] = {}
    for stop in pit_stops:
        by_driver.setdefault(stop.driver_id, []).append(stop)
    for stops in by_driver.values():
        assert [s.stop_number for s in stops] == list(range(1, len(stops) + 1))


def test_2024_monaco_race_has_seven_genuine_stops(offline_cache: Path) -> None:
    session = _load_race(offline_cache, 2024, "Monaco_Grand_Prix")

    pit_stops = _pit_stops(session, "2024_monaco_grand_prix_race")

    assert sorted((s.driver_id, s.stop_number, s.lap_number) for s in pit_stops) == [
        ("BOT", 1, 15),
        ("HAM", 1, 51),
        ("SAR", 1, 57),
        ("STR", 1, 42),
        ("STR", 2, 48),
        ("VER", 1, 52),
        ("ZHO", 1, 70),
    ]
    durations = [s.pit_lane_time_seconds for s in pit_stops]
    assert all(d is not None and 20.0 < d < 30.0 for d in durations)
    _assert_genuine_stop_invariants(pit_stops)
    # The tyre changes made under the lap-1 red flag are still stints.
    lec_stints = [s for s in normalize_stints(session.laps, session_id="x") if s.driver_id == "LEC"]
    assert [(s.compound, s.start_lap) for s in lec_stints] == [("MEDIUM", 1), ("HARD", 2)]


def test_2023_australia_race_has_sixteen_genuine_stops(offline_cache: Path) -> None:
    session = _load_race(offline_cache, 2023, "Australian_Grand_Prix")

    pit_stops = _pit_stops(session, "2023_australian_grand_prix_race")

    assert len(pit_stops) == 16
    durations = [s.pit_lane_time_seconds for s in pit_stops]
    assert all(d is not None and 15.0 < d < 25.0 for d in durations)
    # BOT/SAR/DEV's lap-55 entries (after AllClear, before the restart) are gone.
    assert not any(s.lap_number == 55 for s in pit_stops)
    _assert_genuine_stop_invariants(pit_stops)


def test_2022_japan_race_has_twenty_four_genuine_stops(offline_cache: Path) -> None:
    session = _load_race(offline_cache, 2022, "Japanese_Grand_Prix")

    pit_stops = _pit_stops(session, "2022_japanese_grand_prix_race")

    assert len(pit_stops) == 24
    # Every lap-2 entry (including GAS's second) was a red-flag suspension entry.
    assert not any(s.lap_number == 2 for s in pit_stops)
    # GAS's 41s lap-1 stop under the safety car is long but genuine.
    gas_first = next(s for s in pit_stops if s.driver_id == "GAS" and s.stop_number == 1)
    assert gas_first.lap_number == 1
    assert gas_first.pit_lane_time_seconds == pytest.approx(41.2, abs=0.1)
    assert all(s.pit_lane_time_seconds is not None for s in pit_stops)
    _assert_genuine_stop_invariants(pit_stops)
