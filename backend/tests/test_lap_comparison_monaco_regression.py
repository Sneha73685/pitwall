"""Regression test for the lap-comparison delta defect, on a deterministic
synthetic reconstruction of the case that exposed it
(docs/adr/0012-lap-comparison-progress-alignment.md).

The real case: 2024 Monaco GP qualifying, LEC lap 25 (70.270s) vs PIA lap
23 (70.424s) -- official timing has LEC faster by 154ms, sectors
-83/+206/+31ms (PIA minus LEC). Before the fix the comparison reported
"252ms, B faster", every sector as B's, and a delta curve dipping to about
-1390ms: LEC's telemetry distance integrated to 3265.0m and PIA's to
3295.7m, and the raw-distance grid stopped at the shorter one, reading PIA
~30m before the finish line.

No F1-derived telemetry is committed. Instead, _synthetic_lap() drives two
cars round a 3265m circuit with their own (different) speed traces,
rescaled within each sector so the official lap and sector times above
come out exactly, samples them at slightly different rates, and corrupts
PIA's reported distance with ~32m of drift that accumulates at a
different rate in each sector -- the same failure shape as the real data.
Because the true motion is known, the whole delta curve is checked
against ground truth, not just the endpoints.

The equivalent check on the real local dataset (Monaco plus all 24 2024
qualifying sessions) is test_lap_comparison_real_data.py, opt-in and
skipped in CI.
"""

from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app.dependencies import get_telemetry_repository
from app.main import app
from app.models.telemetry import Lap, TelemetrySample
from app.repositories.parquet_repository import ParquetRepository
from app.services.lap_comparison.alignment import (
    FloatArray,
    align_lap,
    align_laps,
    build_distance_grid,
    max_distance,
)
from app.services.lap_comparison.delta import compute_delta_ms
from app.services.lap_comparison.sectors import compute_lap_sector_deltas
from tests.lap_comparison_fixtures import lap, sample

SESSION_ID = "2024_monaco_grand_prix_qualifying"
TRACK_LENGTH_M = 3265.0
SECTOR_LINES_M = (860.0, 2390.0)  # true positions of the S1/S2 timing lines
FINE = np.linspace(0.0, TRACK_LENGTH_M, 32651, dtype=np.float64)  # 0.1m quadrature grid

# Official timing (PIA minus LEC; positive == lap A/LEC faster).
LEC_SECTORS = (18.386, 33.174, 18.710)
PIA_SECTORS = (18.303, 33.380, 18.741)
OFFICIAL_LAP_DELTA_MS = 154.0
OFFICIAL_SECTOR_DELTAS_MS = [-83.0, 206.0, 31.0]
OFFICIAL_CUMULATIVE_AT_LINES_MS = [-83.0, 123.0, 154.0]

# Linear interpolation between ~8Hz samples on a curved distance/time trace
# costs a couple of ms mid-lap regardless of alignment method.
INTERPOLATION_TOLERANCE_MS = 3.0


@dataclass(frozen=True)
class SyntheticLap:
    lap: Lap
    samples: list[TelemetrySample]
    elapsed_at_fine: FloatArray  # exact elapsed time at each FINE true position
    reported_at_fine: FloatArray  # reported distance_m at each FINE true position


def _base_speed_mps(position: FloatArray, shape_phase: float, shape_harmonic: int) -> FloatArray:
    """A Monaco-like trace (~70-260 km/h) with a driver-specific variation,
    so the two laps differ in shape within sectors, not just in scale."""
    circuit = 46.0 + 26.0 * np.sin(2.0 * np.pi * 7.0 * position / TRACK_LENGTH_M)
    driver = 1.0 + 0.025 * np.sin(
        2.0 * np.pi * shape_harmonic * position / TRACK_LENGTH_M + shape_phase
    )
    return np.asarray(circuit * driver, dtype=np.float64)


def _synthetic_lap(
    *,
    driver_id: str,
    lap_number: int,
    sector_times: tuple[float, float, float],
    shape_phase: float,
    shape_harmonic: int,
    sample_interval_s: float,
    start_distance_m: float,
    drift_rates: tuple[float, float, float],
) -> SyntheticLap:
    pace = 1.0 / _base_speed_mps(FINE, shape_phase, shape_harmonic)
    base_elapsed = np.concatenate(([0.0], np.cumsum((pace[1:] + pace[:-1]) / 2.0 * np.diff(FINE))))

    # Rescale time within each sector so the sector times come out exactly.
    boundaries = np.array([0.0, *SECTOR_LINES_M, TRACK_LENGTH_M])
    sector_index = np.clip(np.searchsorted(boundaries, FINE, side="right") - 1, 0, 2)
    base_at_lines = np.interp(boundaries, FINE, base_elapsed)
    target_at_lines = np.concatenate(([0.0], np.cumsum(sector_times)))
    scale = np.diff(target_at_lines) / np.diff(base_at_lines)
    elapsed = (
        target_at_lines[sector_index]
        + (base_elapsed - base_at_lines[sector_index]) * scale[sector_index]
    )
    speed_kph = 3.6 / (pace * scale[sector_index])

    # Reported distance = true position + drift accumulating per sector.
    drift_at_lines = np.concatenate(([0.0], np.cumsum(np.diff(boundaries) * drift_rates)))
    reported = start_distance_m + FINE + np.interp(FINE, boundaries, drift_at_lines)

    lap_time = float(elapsed[-1])
    times = np.append(np.arange(0.0, lap_time, sample_interval_s), lap_time)
    positions = np.interp(times, elapsed, FINE)
    speeds = np.interp(positions, FINE, speed_kph)
    braking = np.gradient(speeds) < 0
    samples = [
        sample(
            distance_m=float(np.interp(position, FINE, reported)),
            time_seconds=float(time),
            speed_kph=float(speed),
            throttle_pct=0.0 if brake else 100.0,
            brake_active=bool(brake),
            rpm=float(9000.0 + 10.0 * speed),
            gear=int(min(8, 1 + speed // 40)),
        )
        for time, position, speed, brake in zip(times, positions, speeds, braking, strict=True)
    ]
    lap_model = lap(
        driver_id=driver_id,
        lap_number=lap_number,
        lap_time_seconds=round(sum(sector_times), 3),
        sector_1_seconds=sector_times[0],
        sector_2_seconds=sector_times[1],
        sector_3_seconds=sector_times[2],
    )
    return SyntheticLap(
        lap=lap_model,
        samples=sorted(samples, key=lambda item: item.distance_m),
        elapsed_at_fine=np.asarray(elapsed, dtype=np.float64),
        reported_at_fine=np.asarray(reported, dtype=np.float64),
    )


LEC = _synthetic_lap(
    driver_id="LEC",
    lap_number=25,
    sector_times=LEC_SECTORS,
    shape_phase=0.0,
    shape_harmonic=3,
    sample_interval_s=0.128,
    start_distance_m=0.027,
    drift_rates=(0.0005, -0.0003, 0.0002),
)
PIA = _synthetic_lap(
    driver_id="PIA",
    lap_number=23,
    sector_times=PIA_SECTORS,
    shape_phase=1.0,
    shape_harmonic=5,
    sample_interval_s=0.131,
    start_distance_m=-0.027,
    drift_rates=(0.011, 0.009, 0.0105),
)


def _true_delta_ms(grid: FloatArray) -> FloatArray:
    """Ground truth on the comparison grid: grid is LEC's reported distance
    from its start, so map it back to true track position first."""
    lec_covered = LEC.reported_at_fine - LEC.reported_at_fine[0]
    true_position = np.interp(grid, lec_covered, FINE)
    pia_time = np.interp(true_position, FINE, PIA.elapsed_at_fine)
    lec_time = np.interp(true_position, FINE, LEC.elapsed_at_fine)
    return np.asarray((pia_time - lec_time) * 1000.0, dtype=np.float64)


def test_fixture_reproduces_the_real_failure_shape() -> None:
    lec_covered = LEC.samples[-1].distance_m - LEC.samples[0].distance_m
    pia_covered = PIA.samples[-1].distance_m - PIA.samples[0].distance_m
    assert pia_covered - lec_covered == pytest.approx(32.3, abs=0.1)  # real: 30.8m
    assert max(s.time_seconds for s in LEC.samples) == pytest.approx(70.270)
    assert max(s.time_seconds for s in PIA.samples) == pytest.approx(70.424)
    assert len(LEC.samples) != len(PIA.samples)  # different sampling

    # The pre-fix raw-distance method gets this fixture wrong the same way
    # it got real Monaco wrong: it names PIA (B) faster.
    grid = build_distance_grid(max_distance(LEC.samples), max_distance(PIA.samples), 1000)
    legacy = compute_delta_ms(align_lap(LEC.samples, grid), align_lap(PIA.samples, grid))
    assert legacy[-1] < 0


def test_overall_delta_matches_official_timing_and_names_lap_a_faster() -> None:
    alignment = align_laps(LEC.lap, LEC.samples, PIA.lap, PIA.samples, 1000)
    delta_ms = compute_delta_ms(alignment.lap_a, alignment.lap_b)

    assert alignment.progress_aligned
    assert delta_ms[-1] == pytest.approx(OFFICIAL_LAP_DELTA_MS, abs=0.5)
    assert delta_ms[-1] > 0  # lap A (LEC) faster


def test_both_laps_reach_their_own_finish_without_truncation() -> None:
    alignment = align_laps(LEC.lap, LEC.samples, PIA.lap, PIA.samples, 1000)

    # The grid spans LEC's whole lap (the reference axis), not the old
    # min(max_distance) cutoff measured from raw distance.
    assert alignment.grid[0] == 0.0
    lec_covered = LEC.samples[-1].distance_m - LEC.samples[0].distance_m
    assert alignment.grid[-1] == pytest.approx(lec_covered)
    assert alignment.lap_a.time_seconds[0] == pytest.approx(0.0)
    assert alignment.lap_b.time_seconds[0] == pytest.approx(0.0)
    assert alignment.lap_a.time_seconds[-1] == pytest.approx(70.270)
    assert alignment.lap_b.time_seconds[-1] == pytest.approx(70.424)


def test_whole_delta_curve_matches_ground_truth_without_spikes() -> None:
    alignment = align_laps(LEC.lap, LEC.samples, PIA.lap, PIA.samples, 1000)
    delta_ms = compute_delta_ms(alignment.lap_a, alignment.lap_b)
    truth = _true_delta_ms(alignment.grid)

    assert np.all(np.isfinite(delta_ms))
    np.testing.assert_allclose(delta_ms, truth, atol=INTERPOLATION_TOLERANCE_MS)
    # No artificial spikes: step-to-step movement tracks the true curve's.
    true_max_step = np.abs(np.diff(truth)).max()
    assert np.abs(np.diff(delta_ms)).max() < true_max_step + INTERPOLATION_TOLERANCE_MS


def test_channels_line_up_by_track_position() -> None:
    alignment = align_laps(LEC.lap, LEC.samples, PIA.lap, PIA.samples, 1000)
    # Both cars' speeds follow the same circuit shape, so once aligned by
    # position the two speed traces must stay close everywhere; with 30m of
    # uncorrected drift they would be visibly out of phase.
    speed_gap = np.abs(
        alignment.lap_a.channels["speed_kph"] - alignment.lap_b.channels["speed_kph"]
    )
    assert np.median(speed_gap) < 10.0


def test_sector_comparisons_match_official_sector_times() -> None:
    alignment = align_laps(LEC.lap, LEC.samples, PIA.lap, PIA.samples, 1000)
    delta_ms = compute_delta_ms(alignment.lap_a, alignment.lap_b)
    sectors = compute_lap_sector_deltas(LEC.lap, PIA.lap)

    assert [s.sector for s in sectors] == [1, 2, 3]
    assert [s.delta_ms for s in sectors] == pytest.approx(OFFICIAL_SECTOR_DELTAS_MS, abs=0.5)
    assert [s.faster for s in sectors] == ["b", "a", "a"]  # PIA S1, LEC S2 and S3
    assert sum(s.delta_ms for s in sectors) == pytest.approx(delta_ms[-1], abs=0.5)

    # The delta curve itself (not just the table) passes through the
    # official cumulative difference where LEC crosses each timing line.
    lec_line_times = np.cumsum(LEC_SECTORS)
    line_positions = np.interp(lec_line_times, alignment.lap_a.time_seconds, alignment.grid)
    curve_at_lines = np.interp(line_positions, alignment.grid, delta_ms)
    np.testing.assert_allclose(
        curve_at_lines, OFFICIAL_CUMULATIVE_AT_LINES_MS, atol=INTERPOLATION_TOLERANCE_MS
    )


def _write_session(base_dir: Path) -> None:
    session_dir = base_dir / "2024" / "monaco_grand_prix" / "qualifying"
    session_dir.mkdir(parents=True)
    pd.DataFrame(
        [
            {
                "session_id": SESSION_ID,
                "season": 2024,
                "event_name": "Monaco Grand Prix",
                "round_number": 8,
                "location": "Monaco",
                "country": "Monaco",
                "session_type": "qualifying",
                "session_date": None,
            }
        ]
    ).to_parquet(session_dir / "session.parquet", index=False)
    pd.DataFrame(
        [
            {
                "session_id": SESSION_ID,
                "driver_id": driver_id,
                "driver_number": number,
                "full_name": name,
                "team_name": team,
            }
            for driver_id, number, name, team in (
                ("LEC", 16, "Charles Leclerc", "Ferrari"),
                ("PIA", 81, "Oscar Piastri", "McLaren"),
            )
        ]
    ).to_parquet(session_dir / "drivers.parquet", index=False)
    pd.DataFrame(
        [{"session_id": SESSION_ID, **synthetic.lap.model_dump()} for synthetic in (LEC, PIA)]
    ).to_parquet(session_dir / "laps.parquet", index=False)
    pd.DataFrame(
        [
            {
                "session_id": SESSION_ID,
                "driver_id": synthetic.lap.driver_id,
                "lap_number": synthetic.lap.lap_number,
                **telemetry.model_dump(),
            }
            for synthetic in (LEC, PIA)
            for telemetry in synthetic.samples
        ]
    ).to_parquet(session_dir / "telemetry.parquet", index=False)


def _compare(client: TestClient, a: SyntheticLap, b: SyntheticLap) -> dict[str, object]:
    response = client.get(
        "/laps/compare",
        params={
            "session_id_a": SESSION_ID,
            "driver_a": a.lap.driver_id,
            "lap_a": a.lap.lap_number,
            "session_id_b": SESSION_ID,
            "driver_b": b.lap.driver_id,
            "lap_b": b.lap.lap_number,
        },
    )
    assert response.status_code == 200
    body: dict[str, object] = response.json()
    return body


def test_compare_endpoint_end_to_end_including_swap(tmp_path: Path) -> None:
    _write_session(tmp_path)
    app.dependency_overrides[get_telemetry_repository] = lambda: ParquetRepository(tmp_path)
    try:
        client = TestClient(app)
        body = _compare(client, LEC, PIA)
        swapped = _compare(client, PIA, LEC)
    finally:
        app.dependency_overrides.clear()

    delta = body["delta_ms"]
    sectors = body["sectors"]
    assert isinstance(delta, list) and isinstance(sectors, list)
    assert delta[-1] == pytest.approx(OFFICIAL_LAP_DELTA_MS, abs=0.5)
    assert body["compared_distance_m"] == pytest.approx(
        LEC.samples[-1].distance_m - LEC.samples[0].distance_m
    )
    assert [s["faster"] for s in sectors] == ["b", "a", "a"]
    assert [s["delta_ms"] for s in sectors] == pytest.approx(OFFICIAL_SECTOR_DELTAS_MS, abs=0.5)

    # Swapping A/B flips the sign and the faster labels, and the reference
    # axis becomes PIA's own (longer, drifted) lap distance.
    swapped_delta = swapped["delta_ms"]
    swapped_sectors = swapped["sectors"]
    assert isinstance(swapped_delta, list) and isinstance(swapped_sectors, list)
    assert swapped_delta[-1] == pytest.approx(-OFFICIAL_LAP_DELTA_MS, abs=0.5)
    assert [s["faster"] for s in swapped_sectors] == ["a", "b", "b"]
    assert [s["delta_ms"] for s in swapped_sectors] == pytest.approx(
        [-value for value in OFFICIAL_SECTOR_DELTAS_MS], abs=0.5
    )
    assert swapped["compared_distance_m"] == pytest.approx(
        PIA.samples[-1].distance_m - PIA.samples[0].distance_m
    )
