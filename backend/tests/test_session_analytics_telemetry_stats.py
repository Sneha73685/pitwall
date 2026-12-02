"""Equivalence of the array-based lap statistics the session-analytics
endpoints now use with the original TelemetrySample-based definitions
(`full_throttle_pct`, `pooled_full_throttle_pct`, `brake_event_count`).

`lap_telemetry_stats_from_samples` is built from those reference
functions, so every test here compares the new path against them on the
same rows in the same order, including the order-sensitive cases (tied
timestamps, NaN timestamps) where a careless reimplementation would drift.
"""

import math
import random
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app.models.telemetry import TelemetrySample
from app.repositories.base import LapTelemetryColumns
from app.repositories.parquet_repository import ParquetRepository, invalidate_session_indexes
from app.services.session_analytics.aggregation import summarize_driver
from app.services.session_analytics.driving_style import (
    lap_telemetry_stats,
    lap_telemetry_stats_from_samples,
    pooled_full_throttle_pct,
)
from tests.fixtures import SESSION_ID, write_minimal_session


def _sample(distance: float, time_s: float, throttle: float, brake: bool) -> TelemetrySample:
    return TelemetrySample(
        distance_m=distance,
        time_seconds=time_s,
        speed_kph=200.0,
        throttle_pct=throttle,
        brake_active=brake,
        rpm=10000.0,
        gear=6,
        drs_active=False,
        x=0.0,
        y=0.0,
        z=0.0,
    )


def _columns(samples: list[TelemetrySample]) -> LapTelemetryColumns:
    """The samples as columns, in the order given (as get_telemetry would)."""
    return LapTelemetryColumns(
        distance_m=np.array([s.distance_m for s in samples], dtype=np.float64),
        time_seconds=np.array([s.time_seconds for s in samples], dtype=np.float64),
        throttle_pct=np.array([s.throttle_pct for s in samples], dtype=np.float64),
        brake_active=np.array([s.brake_active for s in samples], dtype=np.bool_),
    )


def _assert_same(samples: list[TelemetrySample]) -> None:
    assert lap_telemetry_stats(_columns(samples)) == lap_telemetry_stats_from_samples(samples)


CASES = {
    "empty lap": [],
    "single braking sample": [_sample(0, 0, 0, True)],
    "starts braking": [_sample(0, 0, 0, True), _sample(1, 1, 0, False), _sample(2, 2, 0, True)],
    "never brakes, all full throttle": [_sample(d, d, 100, False) for d in range(5)],
    "threshold edge 99.0 / 98.999": [
        _sample(0, 0, 99.0, False),
        _sample(1, 1, 98.999, False),
        _sample(2, 2, math.nan, False),
    ],
    # Distance order disagrees with time order (the reason brake_event_count
    # re-sorts by time).
    "distance order differs from time order": [
        _sample(0, 2, 0, True),
        _sample(1, 0, 0, False),
        _sample(2, 1, 0, True),
        _sample(3, 3, 0, False),
    ],
    # Equal timestamps: the stable sort must keep the given (distance) order.
    "tied timestamps keep their given order": [
        _sample(0, 1, 0, False),
        _sample(1, 1, 0, True),
        _sample(2, 1, 0, False),
        _sample(3, 1, 0, True),
    ],
    # NaN timestamps: the new path must fall back to Python's own sorted().
    "NaN timestamps": [
        _sample(0, 3, 0, True),
        _sample(1, math.nan, 0, False),
        _sample(2, 1, 0, True),
        _sample(3, math.nan, 0, True),
        _sample(4, 2, 0, False),
    ],
}


@pytest.mark.parametrize("samples", CASES.values(), ids=CASES.keys())
def test_lap_stats_match_the_reference_functions(samples: list[TelemetrySample]) -> None:
    _assert_same(samples)


def test_lap_stats_match_on_randomized_tie_heavy_laps() -> None:
    """Few distinct timestamp/throttle values so ties are common, NaN times
    sometimes, rows in arbitrary order."""
    rng = random.Random(20261202)
    for _ in range(2000):
        n = rng.randint(0, 40)
        with_nan = rng.random() < 0.1
        samples = [
            _sample(
                distance=float(rng.randint(0, 10)),
                time_s=math.nan if with_nan and rng.random() < 0.2 else float(rng.randint(0, 8)),
                throttle=rng.choice([0.0, 50.0, 98.9, 99.0, 100.0]),
                brake=rng.random() < 0.5,
            )
            for _ in range(n)
        ]
        _assert_same(samples)


def test_per_lap_and_pooled_full_throttle_match_the_reference() -> None:
    laps = [
        [_sample(0, 0, 100, False), _sample(1, 1, 20, False), _sample(2, 2, 99.5, False)],
        [_sample(0, 0, 100, False)],
        [],
    ]
    stats = [lap_telemetry_stats(_columns(samples)) for samples in laps]

    assert [s.full_throttle_pct for s in stats] == [
        lap_telemetry_stats_from_samples(samples).full_throttle_pct for samples in laps
    ]
    pooled = sum(s.full_throttle_sample_count for s in stats) / sum(s.sample_count for s in stats)
    assert pooled * 100.0 == pooled_full_throttle_pct(laps)


# --- get_lap_telemetry_columns returns get_telemetry's rows, in its order ---


@pytest.fixture
def tie_heavy_session(tmp_path: Path) -> Path:
    """A session whose telemetry has duplicate and NaN distances (the cases
    where get_telemetry's sort_values order is easiest to get wrong)."""
    invalidate_session_indexes()
    session_dir = write_minimal_session(
        tmp_path,
        session_id="2023_tie_race",
        season=2023,
        event_slug="tie",
        session_type="race",
        event_name="Tie",
        round_number=1,
        location="Testville",
        country="Testland",
        session_date=None,
    )
    rng = random.Random(7)
    rows = []
    for driver in ("VER", "LEC"):
        for lap_number in (1, 2, 3):
            for i in range(60):
                rows.append(
                    {
                        "session_id": "2023_tie_race",
                        "driver_id": driver,
                        "lap_number": lap_number,
                        "distance_m": math.nan if i % 17 == 0 else float(rng.randint(0, 12)),
                        "time_seconds": float(rng.randint(0, 20)),
                        "speed_kph": float(i),  # unique per row: identifies row order
                        "throttle_pct": rng.choice([0.0, 99.0, 100.0]),
                        "brake_active": rng.random() < 0.5,
                        "rpm": 10000.0,
                        "gear": 6,
                        "drs_active": False,
                        "x": 0.0,
                        "y": 0.0,
                        "z": 0.0,
                    }
                )
    rng.shuffle(rows)
    pd.DataFrame(rows).to_parquet(session_dir / "telemetry.parquet", index=False)
    return tmp_path


def test_lap_columns_are_get_telemetrys_rows_in_get_telemetrys_order(
    tie_heavy_session: Path,
) -> None:
    repo = ParquetRepository(tie_heavy_session)
    for driver in ("VER", "LEC"):
        for lap_number in (1, 2, 3):
            samples = repo.get_telemetry("2023_tie_race", driver, lap_number)
            columns = repo.get_lap_telemetry_columns("2023_tie_race", driver, lap_number)

            assert columns is not None
            assert len(columns) == len(samples) == 60
            np.testing.assert_array_equal(columns.distance_m, [s.distance_m for s in samples])
            np.testing.assert_array_equal(columns.time_seconds, [s.time_seconds for s in samples])
            np.testing.assert_array_equal(columns.throttle_pct, [s.throttle_pct for s in samples])
            np.testing.assert_array_equal(columns.brake_active, [s.brake_active for s in samples])
            assert lap_telemetry_stats(columns) == lap_telemetry_stats_from_samples(samples)


def test_lap_columns_are_none_where_get_telemetry_is_empty(tie_heavy_session: Path) -> None:
    repo = ParquetRepository(tie_heavy_session)

    assert repo.get_lap_telemetry_columns("2023_tie_race", "VER", 99) is None
    assert repo.get_lap_telemetry_columns("2023_tie_race", "HAM", 1) is None
    assert repo.get_lap_telemetry_columns("no_such_session", "VER", 1) is None


# --- The endpoints return what the original sample-based path returns -----


def _reference_driver_summaries(repo: ParquetRepository, session_id: str) -> list[object]:
    """The pre-optimization computation: every lap's TelemetrySample list
    through the sample-based summarize_driver."""
    return [
        summarize_driver(
            driver.driver_id,
            laps := repo.list_laps(session_id, driver_id=driver.driver_id),
            {
                lap.lap_number: repo.get_telemetry(session_id, driver.driver_id, lap.lap_number)
                for lap in laps
            },
        )
        for driver in repo.list_drivers(session_id)
    ]


def test_session_analytics_endpoint_matches_the_sample_based_computation(
    client: TestClient, session_cache_dir: Path
) -> None:
    from app.api.session_analytics import _fetch_driver_summary

    repo = ParquetRepository(session_cache_dir)
    reference = _reference_driver_summaries(repo, SESSION_ID)
    optimized = [
        _fetch_driver_summary(repo, SESSION_ID, driver.driver_id)
        for driver in repo.list_drivers(SESSION_ID)
    ]

    assert optimized == reference
    assert client.get(f"/sessions/{SESSION_ID}/analytics/drivers").status_code == 200
