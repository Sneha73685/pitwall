"""Opt-in validation of lap comparison against the real local dataset
(docs/adr/0012-lap-comparison-progress-alignment.md).

Skipped by default, and always in CI: it needs the locally ingested
FastF1-derived Parquet data under $PITWALL_DATA_DIR/processed (default
<repo>/data/processed), which is never committed. Nothing is downloaded.
Run it explicitly with:

    PITWALL_REAL_DATA_VALIDATION=1 uv run pytest tests/test_lap_comparison_real_data.py -v

For every 2024 qualifying session it compares pole against P2 (each
driver's session-best lap) through the real /laps/compare route and checks
the result against official timing: the overall delta, the faster driver,
and every sector.
"""

import os
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.dependencies import get_telemetry_repository
from app.main import app
from app.models.telemetry import Lap
from app.repositories.parquet_repository import ParquetRepository

pytestmark = pytest.mark.skipif(
    os.environ.get("PITWALL_REAL_DATA_VALIDATION") != "1",
    reason="opt-in: set PITWALL_REAL_DATA_VALIDATION=1 with a local processed dataset",
)

SEASON = 2024
SESSION_TYPE = "qualifying"
EXPECTED_SESSIONS = 24
SECTOR_FIELDS = ("sector_1_seconds", "sector_2_seconds", "sector_3_seconds")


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


def _pole_and_p2(repository: ParquetRepository, session_id: str) -> tuple[Lap, Lap]:
    best: dict[str, Lap] = {}
    for lap in repository.list_laps(session_id):
        if lap.lap_time_seconds is None:
            continue
        current = best.get(lap.driver_id)
        if current is None or lap.lap_time_seconds < (current.lap_time_seconds or 0.0):
            best[lap.driver_id] = lap
    pole, p2 = sorted(best.values(), key=lambda lap: lap.lap_time_seconds or 0.0)[:2]
    return pole, p2


def _sessions(repository: ParquetRepository) -> list[str]:
    return [
        session.session_id
        for session in repository.list_sessions()
        if session.season == SEASON and session.session_type == SESSION_TYPE
    ]


def test_dataset_has_every_2024_qualifying_session(repository: ParquetRepository) -> None:
    assert len(_sessions(repository)) == EXPECTED_SESSIONS


def test_pole_vs_p2_matches_official_timing_in_every_session(
    repository: ParquetRepository, client: TestClient
) -> None:
    failures: list[str] = []
    for session_id in _sessions(repository):
        a, b = _pole_and_p2(repository, session_id)
        response = client.get(
            "/laps/compare",
            params={
                "session_id_a": session_id,
                "driver_a": a.driver_id,
                "lap_a": a.lap_number,
                "session_id_b": session_id,
                "driver_b": b.driver_id,
                "lap_b": b.lap_number,
            },
        )
        if response.status_code != 200:
            failures.append(f"{session_id}: HTTP {response.status_code}")
            continue
        body = response.json()
        assert a.lap_time_seconds is not None and b.lap_time_seconds is not None
        official_ms = (b.lap_time_seconds - a.lap_time_seconds) * 1000.0
        if abs(body["delta_ms"][-1] - official_ms) > 0.5:
            failures.append(f"{session_id}: delta {body['delta_ms'][-1]:.1f} vs {official_ms:.1f}")
        if official_ms != 0 and (body["delta_ms"][-1] > 0) != (official_ms > 0):
            failures.append(f"{session_id}: wrong faster driver")
        for sector, field in zip(body["sectors"], SECTOR_FIELDS, strict=False):
            sector_a, sector_b = getattr(a, field), getattr(b, field)
            if sector_a is None or sector_b is None:
                continue
            official_sector_ms = (sector_b - sector_a) * 1000.0
            if abs(sector["delta_ms"] - official_sector_ms) > 0.5:
                failures.append(f"{session_id}: S{sector['sector']} {sector['delta_ms']:.1f}")
            if official_sector_ms != 0 and (sector["faster"] == "a") != (official_sector_ms > 0):
                failures.append(f"{session_id}: S{sector['sector']} wrong faster driver")

    assert failures == []


def test_monaco_leclerc_vs_piastri(client: TestClient) -> None:
    response = client.get(
        "/laps/compare",
        params={
            "session_id_a": "2024_monaco_grand_prix_qualifying",
            "driver_a": "LEC",
            "lap_a": 25,
            "session_id_b": "2024_monaco_grand_prix_qualifying",
            "driver_b": "PIA",
            "lap_b": 23,
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["delta_ms"][-1] == pytest.approx(154.0, abs=0.5)
    assert [s["delta_ms"] for s in body["sectors"]] == pytest.approx([-83.0, 206.0, 31.0], abs=0.5)
    assert [s["faster"] for s in body["sectors"]] == ["b", "a", "a"]
    assert max(abs(value) for value in body["delta_ms"]) < 400.0
