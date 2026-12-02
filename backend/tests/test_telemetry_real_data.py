"""Opt-in check, on the real local dataset, that get_telemetry (served from
the shared telemetry cache) returns exactly what the original whole-file
read returned, for every driver and lap of several real sessions.

Skipped by default, and always in CI: it needs the locally ingested
Parquet data under $PITWALL_DATA_DIR/processed. Run it with:

    PITWALL_REAL_DATA_VALIDATION=1 uv run pytest tests/test_telemetry_real_data.py -v
"""

import math
import os
from typing import cast

import pandas as pd
import pytest

from app.config import get_settings
from app.models.telemetry import TelemetrySample
from app.repositories.parquet_repository import (
    ParquetRepository,
    _group_telemetry_by_driver_lap,
    _telemetry_sample_from_row,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("PITWALL_REAL_DATA_VALIDATION") != "1",
    reason="opt-in: set PITWALL_REAL_DATA_VALIDATION=1 with a local processed dataset",
)

SESSIONS = [
    "2024_monaco_grand_prix_race",
    "2024_chinese_grand_prix_sprint_qualifying",
    "2021_belgian_grand_prix_race",
]


def _key(samples: list[TelemetrySample]) -> list[tuple[object, ...]]:
    return [
        tuple(
            "nan" if isinstance(v, float) and math.isnan(v) else v
            for v in sample.model_dump().values()
        )
        for sample in samples
    ]


@pytest.mark.parametrize("session_id", SESSIONS)
def test_every_lap_matches_the_original_whole_file_read(session_id: str) -> None:
    processed_dir = get_settings().processed_dir
    if not processed_dir.is_dir():
        pytest.fail(f"PITWALL_REAL_DATA_VALIDATION=1 but no dataset at {processed_dir}")
    repository = ParquetRepository(processed_dir)
    found = repository._find_session(session_id)  # noqa: SLF001
    assert found is not None, f"{session_id} is not in the local dataset"
    session_dir, _ = found
    # The pre-cache implementation, verbatim: all columns, groupby positions,
    # iloc, sort_values, row conversion.
    full = pd.read_parquet(session_dir / "telemetry.parquet")
    positions = _group_telemetry_by_driver_lap(full)
    assert positions, f"{session_id} has no telemetry"

    for key, rows in positions.items():
        driver_id, lap_number = cast(tuple[str, int], key)
        expected = [
            _telemetry_sample_from_row(row)
            for row in full.iloc[rows].sort_values("distance_m").to_dict("records")
        ]
        actual = repository.get_telemetry(session_id, str(driver_id), int(lap_number))
        assert _key(actual) == _key(expected), (driver_id, lap_number)
