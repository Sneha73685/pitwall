"""Opt-in check, on the real local dataset, that the session-analytics
endpoints return exactly what the original computation returns.

Skipped by default, and always in CI: it needs the locally ingested
Parquet data under $PITWALL_DATA_DIR/processed, which is never committed.
Run it with:

    PITWALL_REAL_DATA_VALIDATION=1 uv run pytest tests/test_session_analytics_real_data.py -v

The reference is the pre-optimization path: every lap's telemetry as
TelemetrySample models (`get_telemetry`) through the sample-based
`summarize_driver`. Equality is exact, not approximate.
"""

import os
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from app.api.session_analytics import _fetch_driver_summary
from app.config import get_settings
from app.dependencies import get_telemetry_repository
from app.main import app
from app.repositories.parquet_repository import ParquetRepository
from app.services.session_analytics.aggregation import summarize_driver

pytestmark = pytest.mark.skipif(
    os.environ.get("PITWALL_REAL_DATA_VALIDATION") != "1",
    reason="opt-in: set PITWALL_REAL_DATA_VALIDATION=1 with a local processed dataset",
)

# One of every session type; Monaco 2024 and Belgium 2021 races are both
# red-flagged (Belgium: no green-flag racing laps at all).
SESSIONS = [
    "2024_monaco_grand_prix_race",
    "2024_monaco_grand_prix_qualifying",
    "2024_monaco_grand_prix_practice_1",
    "2024_chinese_grand_prix_sprint",
    "2024_chinese_grand_prix_sprint_qualifying",
    "2021_belgian_grand_prix_race",
]


@pytest.fixture(scope="module")
def repository() -> ParquetRepository:
    processed_dir = get_settings().processed_dir
    if not processed_dir.is_dir():
        pytest.fail(f"PITWALL_REAL_DATA_VALIDATION=1 but no dataset at {processed_dir}")
    return ParquetRepository(processed_dir)


@pytest.fixture(scope="module")
def client(repository: ParquetRepository) -> Iterator[TestClient]:
    app.dependency_overrides[get_telemetry_repository] = lambda: repository
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.mark.parametrize("session_id", SESSIONS)
def test_driver_summaries_equal_the_sample_based_computation(
    repository: ParquetRepository, session_id: str
) -> None:
    drivers = repository.list_drivers(session_id)
    assert drivers, f"{session_id} has no drivers in the local dataset"
    for driver in drivers:
        laps = repository.list_laps(session_id, driver_id=driver.driver_id)
        reference = summarize_driver(
            driver.driver_id,
            laps,
            {
                lap.lap_number: repository.get_telemetry(
                    session_id, driver.driver_id, lap.lap_number
                )
                for lap in laps
            },
        )

        assert _fetch_driver_summary(repository, session_id, driver.driver_id) == reference


def test_monaco_2024_race_endpoint_values(client: TestClient) -> None:
    """Spot values from the live endpoint, recorded before the optimization
    (2026-12-02 runtime audit)."""
    body = client.get("/sessions/2024_monaco_grand_prix_race/analytics/drivers").json()
    lec = next(d for d in body["drivers"] if d["driver"] == "LEC")

    assert body["session_lap_count"] == 78
    assert len(body["drivers"]) == 20
    assert body["warnings"] == []
    assert lec["valid_lap_count"] == 76
    assert lec["best_lap_ms"] == 75162.0
    assert lec["median_lap_ms"] == 78506.0
    assert lec["outlier_lap_count"] == 2
    assert lec["full_throttle_pct"] == pytest.approx(27.17388892586922, abs=0)
