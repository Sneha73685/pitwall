import pandas as pd
import pytest

from pitwall_pipeline.normalize import SuspensionWindow, normalize_pit_stops, suspension_windows
from tests.fixtures import build_laps_df, build_laps_df_with_pit_stop


def test_normalize_pit_stops_no_pit_stops() -> None:
    pit_stops = normalize_pit_stops(build_laps_df(), session_id="2023_monza_race")

    assert pit_stops == []


def test_normalize_pit_stops_computes_pit_lane_time_across_two_rows() -> None:
    """FastF1 splits one pit stop across two adjacent lap rows (verified,
    docs/m10-implementation-plan.md Phase 2 §2.0): PitInTime on the in-lap,
    PitOutTime on the following out-lap. pit_lane_time_seconds must be
    derived across both rows, not a same-row subtraction.
    """
    pit_stops = normalize_pit_stops(build_laps_df_with_pit_stop(), session_id="2023_monza_race")

    assert len(pit_stops) == 1
    stop = pit_stops[0]
    assert stop.session_id == "2023_monza_race"
    assert stop.driver_id == "VER"
    assert stop.stop_number == 1
    assert stop.lap_number == 2  # the in-lap, not the out-lap
    assert stop.pit_lane_time_seconds == pytest.approx(25.088)


def test_normalize_pit_stops_no_matching_out_lap_yields_null_duration() -> None:
    """A driver who pits on the session's final lap (or retires in the pits)
    has no following lap to read PitOutTime from -- the stop is still
    recorded, but pit_lane_time_seconds must be None, not fabricated.
    """
    laps_df = build_laps_df_with_pit_stop()
    # Drop the out-lap (lap 3) entirely, so lap 2's PitInTime has no
    # lap 2 + 1 = lap 3 row to pair with.
    laps_df = laps_df[laps_df["LapNumber"] != 3]

    pit_stops = normalize_pit_stops(laps_df, session_id="2023_monza_race")

    assert len(pit_stops) == 1
    assert pit_stops[0].lap_number == 2
    assert pit_stops[0].pit_lane_time_seconds is None


def test_normalize_pit_stops_out_lap_missing_pit_out_time_yields_null_duration() -> None:
    """The following lap exists but FastF1 didn't record a PitOutTime for it
    (a data-quality gap, design review §7) -- still None, not fabricated.
    """
    laps_df = build_laps_df_with_pit_stop()
    laps_df.loc[laps_df["LapNumber"] == 3, "PitOutTime"] = pd.NaT

    pit_stops = normalize_pit_stops(laps_df, session_id="2023_monza_race")

    assert len(pit_stops) == 1
    assert pit_stops[0].pit_lane_time_seconds is None


def test_normalize_pit_stops_counts_multiple_stops_in_order() -> None:
    laps_df = build_laps_df_with_pit_stop()
    extra_stop_lap = pd.DataFrame(
        [
            {
                "Driver": "VER",
                "LapNumber": 4,
                "LapTime": pd.Timedelta(seconds=92.0),
                "Sector1Time": pd.Timedelta(seconds=30.5),
                "Sector2Time": pd.Timedelta(seconds=31.0),
                "Sector3Time": pd.Timedelta(seconds=30.5),
                "IsPersonalBest": False,
                "IsAccurate": True,
                "Stint": 2.0,
                "Compound": "HARD",
                "TyreLife": 2.0,
                "PitInTime": pd.Timedelta(hours=2, minutes=0, seconds=0),
                "PitOutTime": pd.NaT,
            },
            {
                "Driver": "VER",
                "LapNumber": 5,
                "LapTime": pd.Timedelta(seconds=91.0),
                "Sector1Time": pd.Timedelta(seconds=30.0),
                "Sector2Time": pd.Timedelta(seconds=31.0),
                "Sector3Time": pd.Timedelta(seconds=30.0),
                "IsPersonalBest": False,
                "IsAccurate": True,
                "Stint": 3.0,
                "Compound": "SOFT",
                "TyreLife": 1.0,
                "PitInTime": pd.NaT,
                "PitOutTime": pd.Timedelta(hours=2, minutes=0, seconds=25),
            },
        ]
    )
    laps_df = pd.concat([laps_df, extra_stop_lap], ignore_index=True)

    pit_stops = normalize_pit_stops(laps_df, session_id="2023_monza_race")

    assert [p.stop_number for p in pit_stops] == [1, 2]
    assert [p.lap_number for p in pit_stops] == [2, 4]


# --- H1: red-flag suspensions (docs: normalize_pit_stops / suspension_windows) ---
#
# Deterministic synthetic fixtures. Session times are taken from the real
# sessions investigated for H1 (FastF1 3.8.3, local cache) so each case
# mirrors an observed pattern, but nothing here reads FastF1 or the cache.


def _t(seconds: float) -> pd.Timedelta:
    return pd.Timedelta(seconds=seconds)


def _laps(*rows: tuple[str, int, float | None, float | None]) -> pd.DataFrame:
    """(driver, lap_number, pit_in_seconds, pit_out_seconds) rows -- only the
    four columns normalize_pit_stops reads."""
    return pd.DataFrame(
        [
            {
                "Driver": driver,
                "LapNumber": float(lap),
                "PitInTime": pd.NaT if pit_in is None else _t(pit_in),
                "PitOutTime": pd.NaT if pit_out is None else _t(pit_out),
            }
            for driver, lap, pit_in, pit_out in rows
        ]
    )


def _status(*rows: tuple[float, str]) -> pd.DataFrame:
    return pd.DataFrame([{"Time": _t(time), "Status": status} for time, status in rows])


# 2024 Monaco GP race: red flag on lap 1. Session Aborted 3362.2s -> Started
# 5754.7s; track status Red 3362.5s -> AllClear 5258.8s.
MONACO_SESSION_STATUS = _status(
    (10.7, "Inactive"), (3305.7, "Started"), (3362.2, "Aborted"), (5754.7, "Started"),
    (11901.5, "Finished"), (12013.5, "Finalised"), (12014.2, "Ends"),
)  # fmt: skip
MONACO_TRACK_STATUS = _status(
    (49.0, "1"), (3330.2, "2"), (3362.5, "5"), (5258.8, "1"), (5756.6, "4"), (5865.8, "1")
)
# LEC entered the pit lane under the red flag (3405.4s) and left at the
# restart (5763.2s); BOT likewise, then made one real stop on lap 15.
MONACO_LAPS = _laps(
    ("LEC", 1, 3405.4, None),
    ("LEC", 2, None, 5763.2),
    ("LEC", 3, None, None),
    ("BOT", 1, 3434.6, None),
    ("BOT", 2, None, 5828.4),
    ("BOT", 15, 7012.5, None),
    ("BOT", 16, None, 7036.7),
)


def _monaco_windows() -> list[SuspensionWindow]:
    windows = suspension_windows(MONACO_SESSION_STATUS, MONACO_TRACK_STATUS)
    assert windows is not None
    return windows


def test_without_status_data_red_flag_entries_are_recorded_as_stops_as_before() -> None:
    """Documents the pre-H1 failure, which is still the deliberate fallback
    when no status data exists: every red-flag pit-lane entry becomes a
    "stop" lasting the whole stoppage."""
    pit_stops = normalize_pit_stops(MONACO_LAPS, session_id="s")

    lec = [p for p in pit_stops if p.driver_id == "LEC"]
    assert len(lec) == 1
    assert lec[0].pit_lane_time_seconds == pytest.approx(2357.8)
    assert [p.stop_number for p in pit_stops if p.driver_id == "BOT"] == [1, 2]


def test_monaco_style_red_flag_entries_are_not_pit_stops() -> None:
    pit_stops = normalize_pit_stops(MONACO_LAPS, session_id="s", suspensions=_monaco_windows())

    assert [(p.driver_id, p.stop_number, p.lap_number) for p in pit_stops] == [("BOT", 1, 15)]
    # The genuine stop keeps its exact original measured duration.
    assert pit_stops[0].pit_lane_time_seconds == pytest.approx(7036.7 - 7012.5)


def test_normal_pit_stops_are_unchanged_when_status_data_shows_no_red_flag() -> None:
    windows = suspension_windows(_status((0.0, "Started")), _status((0.0, "1"), (500.0, "4")))
    assert windows == []

    laps = _laps(("VER", 17, 1500.0, None), ("VER", 18, None, 1522.5))

    assert normalize_pit_stops(laps, session_id="s", suspensions=windows) == normalize_pit_stops(
        laps, session_id="s"
    )


def test_pit_entry_after_track_all_clear_but_before_session_restart_is_excluded() -> None:
    """2023 Australian GP, BOT lap 55: track status returned to AllClear at
    10208.6s, but the session stayed Aborted until 10498.6s; BOT entered the
    pit lane at 10479.4s under the restart procedure. Track status alone
    would wrongly keep this 77s "stop" -- and a duration threshold would
    too, which is why neither is used on its own."""
    session_status = _status((9605.7, "Aborted"), (10498.6, "Started"))
    track_status = _status((9450.7, "4"), (9606.3, "5"), (10208.6, "1"))
    laps = _laps(("BOT", 55, 10479.4, None), ("BOT", 56, None, 10556.1))

    track_only = suspension_windows(None, track_status)
    assert len(normalize_pit_stops(laps, session_id="s", suspensions=track_only)) == 1

    union = suspension_windows(session_status, track_status)
    assert normalize_pit_stops(laps, session_id="s", suspensions=union) == []

    session_only = suspension_windows(session_status, None)
    assert normalize_pit_stops(laps, session_id="s", suspensions=session_only) == []


def test_real_stop_interrupted_by_red_flag_is_kept_with_unknown_duration() -> None:
    """A genuine stop that began before the red flag, with the suspension
    starting while the car was in the pit lane (pattern of 2023 Dutch GP,
    PER lap 63): the stop is real, but its measured interval includes the
    stoppage, so no duration is fabricated or estimated."""
    windows = suspension_windows(_status((9100.0, "Aborted"), (11400.0, "Started")), None)
    laps = _laps(("PER", 63, 9004.1, None), ("PER", 64, None, 11465.8))

    pit_stops = normalize_pit_stops(laps, session_id="s", suspensions=windows)

    assert len(pit_stops) == 1
    assert pit_stops[0].stop_number == 1
    assert pit_stops[0].lap_number == 63
    assert pit_stops[0].pit_lane_time_seconds is None


def test_real_stop_completed_before_red_flag_keeps_its_duration() -> None:
    """2023 Australian GP, RUS lap 7: stopped under the safety car shortly
    before the red flag and was back out before it -- unaffected."""
    windows = suspension_windows(_status((4560.7, "Aborted"), (5518.6, "Started")), None)
    laps = _laps(("RUS", 7, 4440.1, None), ("RUS", 8, None, 4459.3))

    pit_stops = normalize_pit_stops(laps, session_id="s", suspensions=windows)

    assert pit_stops[0].pit_lane_time_seconds == pytest.approx(19.2)


def test_long_garage_stop_outside_any_suspension_is_preserved() -> None:
    """2023 Japanese GP, PER lap 13: a 2,486s stop in the garage with no red
    flag involved. Genuine -- must survive (guards against anyone replacing
    the suspension windows with a duration threshold)."""
    windows = suspension_windows(MONACO_SESSION_STATUS, MONACO_TRACK_STATUS)
    laps = _laps(("PER", 13, 6000.0, None), ("PER", 14, None, 8485.9))

    pit_stops = normalize_pit_stops(laps, session_id="s", suspensions=windows)

    assert len(pit_stops) == 1
    assert pit_stops[0].pit_lane_time_seconds == pytest.approx(2485.9)


def test_multiple_stops_separated_by_red_flag_are_numbered_sequentially() -> None:
    windows = suspension_windows(_status((4000.0, "Aborted"), (6000.0, "Started")), None)
    laps = _laps(
        ("HAM", 10, 1000.0, None),
        ("HAM", 11, None, 1024.0),
        ("HAM", 20, 4100.0, None),  # red-flag entry
        ("HAM", 21, None, 6050.0),
        ("HAM", 40, 8000.0, None),
        ("HAM", 41, None, 8023.5),
    )

    pit_stops = normalize_pit_stops(laps, session_id="s", suspensions=windows)

    assert [(p.stop_number, p.lap_number) for p in pit_stops] == [(1, 10), (2, 40)]
    assert [p.pit_lane_time_seconds for p in pit_stops] == [
        pytest.approx(24.0),
        pytest.approx(23.5),
    ]


def test_pre_start_red_flag_without_aborted_session_status_is_a_suspension() -> None:
    """2025 Belgian GP: red flag before the start ("STARTING PROCEDURE
    SUSPENDED") -- the session never reached Started, so no Aborted status
    exists; only track status shows it."""
    session_status = _status((2.5, "Inactive"), (8072.1, "Started"), (13194.9, "Finished"))
    track_status = _status((0.0, "2"), (393.4, "1"), (3390.2, "5"), (6562.6, "1"))

    windows = suspension_windows(session_status, track_status)

    assert windows == [SuspensionWindow(start=_t(3390.2), end=_t(6562.6))]
    laps = _laps(("NOR", 1, 4000.0, None), ("NOR", 2, None, 8100.0))
    assert normalize_pit_stops(laps, session_id="s", suspensions=windows) == []


def test_missing_pit_out_time_still_yields_null_duration_with_status_data() -> None:
    laps = _laps(("LEC", 20, 6038.8, None), ("LEC", 21, None, None))

    pit_stops = normalize_pit_stops(laps, session_id="s", suspensions=_monaco_windows())

    assert len(pit_stops) == 1
    assert pit_stops[0].pit_lane_time_seconds is None


def test_missing_pit_in_time_pit_lane_start_is_not_a_stop() -> None:
    """A pit-lane start (2023 Australian GP, PER lap 1) has a PitOutTime
    with no preceding PitInTime -- there is no stop to record."""
    laps = _laps(("PER", 1, None, 3790.0), ("PER", 2, None, None))

    assert normalize_pit_stops(laps, session_id="s", suspensions=_monaco_windows()) == []


def test_pit_entry_exactly_at_restart_is_a_stop() -> None:
    """Windows are end-exclusive: once the session has restarted, a pit
    entry is a race-time stop again."""
    laps = _laps(("VER", 30, 5754.7, None), ("VER", 31, None, 5779.0))

    pit_stops = normalize_pit_stops(laps, session_id="s", suspensions=_monaco_windows())

    assert len(pit_stops) == 1


def test_empty_laps_yield_no_pit_stops() -> None:
    empty = pd.DataFrame(columns=["Driver", "LapNumber", "PitInTime", "PitOutTime"])

    assert normalize_pit_stops(empty, session_id="s", suspensions=_monaco_windows()) == []


def test_suspension_windows_returns_none_only_when_both_datasets_unavailable() -> None:
    assert suspension_windows(None, None) is None
    assert suspension_windows(pd.DataFrame(), pd.DataFrame()) is None
    # Present but missing the expected columns is also "unavailable".
    assert suspension_windows(pd.DataFrame({"Foo": [1]}), None) is None
    # Available but showing nothing is an empty list, not None.
    assert suspension_windows(_status((0.0, "Started")), None) == []


def test_suspension_windows_session_status_aborted_until_restart() -> None:
    windows = suspension_windows(MONACO_SESSION_STATUS, None)

    assert windows == [SuspensionWindow(start=_t(3362.2), end=_t(5754.7))]


def test_suspension_windows_open_ended_when_never_resumed() -> None:
    """2023 Australian GP's final red flag came after the chequered flag
    and no later status closed it."""
    windows = suspension_windows(None, _status((12134.8, "1"), (12964.8, "5")))

    assert windows == [SuspensionWindow(start=_t(12964.8), end=None)]
    assert windows[0].contains(_t(99999.0))


def test_suspension_windows_union_of_both_signals_sorted_and_deduplicated() -> None:
    # Deliberately unsorted, with a repeated Aborted inside an open window.
    session_status = _status(
        (5518.6, "Started"),
        (4560.7, "Aborted"),
        (9605.7, "Aborted"),
        (9700.0, "Aborted"),
        (10498.6, "Started"),
    )
    track_status = _status((4561.1, "5"), (5501.7, "1"), (9606.3, "5"), (10208.6, "1"))

    windows = suspension_windows(session_status, track_status)

    assert windows == [
        SuspensionWindow(start=_t(4560.7), end=_t(5518.6)),
        SuspensionWindow(start=_t(4561.1), end=_t(5501.7)),
        SuspensionWindow(start=_t(9605.7), end=_t(10498.6)),
        SuspensionWindow(start=_t(9606.3), end=_t(10208.6)),
    ]


def test_suspension_windows_ignores_rows_with_missing_time() -> None:
    status = pd.DataFrame(
        [{"Time": pd.NaT, "Status": "Aborted"}, {"Time": _t(10.0), "Status": "Started"}]
    )

    assert suspension_windows(status, None) == []
