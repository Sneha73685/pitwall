"""Tests for timing-line anchored progress alignment
(app/services/lap_comparison/alignment.py's align_laps(),
docs/adr/0012-lap-comparison-progress-alignment.md).

Every lap here comes from lap_comparison_fixtures.simulated_lap(), which
drives a car around a known speed profile and records what the telemetry
would report -- so each test checks the comparison against an independently
computed true delta (tB(s) - tA(s) at the same true track position s),
not against the algorithm's own assumptions.
"""

from collections.abc import Callable

import numpy as np
import pytest

from app.models.telemetry import Lap, TelemetrySample
from app.services.lap_comparison.alignment import (
    FloatArray,
    LapAlignment,
    align_lap,
    align_laps,
    build_distance_grid,
    max_distance,
    verified_lap_span,
)
from app.services.lap_comparison.delta import compute_delta_ms
from app.services.lap_comparison.sectors import compute_lap_sector_deltas
from tests.lap_comparison_fixtures import (
    SECTOR_LINES_M,
    TRACK_LENGTH_M,
    _default_speed_mps,
    lap,
    sample,
    simulated_lap,
    true_time_at,
)

RESOLUTION = 1000

# Linear interpolation between telemetry samples on a curved distance/time
# trace has its own error, independent of alignment (the pre-fix method
# shares it): ~1.5ms at the default ~8Hz sampling with this speed profile,
# shrinking toward zero as sampling gets denser. Ground-truth comparisons
# allow for that; endpoint and sector-line checks are exact.
INTERPOLATION_TOLERANCE_MS = 2.0


def _scaled_speed(
    factor_by_sector: tuple[float, float, float],
) -> Callable[[FloatArray], FloatArray]:
    """The default speed trace, multiplied by a per-sector factor."""

    def speed(position_m: FloatArray) -> FloatArray:
        factor = np.select(
            [position_m < SECTOR_LINES_M[0], position_m < SECTOR_LINES_M[1]],
            [factor_by_sector[0], factor_by_sector[1]],
            factor_by_sector[2],
        )
        return np.asarray(_default_speed_mps(position_m) * factor, dtype=np.float64)

    return speed


def _true_delta_ms(
    grid: FloatArray,
    distance_scale_a: float,
    speed_a: Callable[[FloatArray], FloatArray],
    speed_b: Callable[[FloatArray], FloatArray],
) -> FloatArray:
    """Ground truth: the grid is lap A's reported distance from its start,
    so grid point g is true track position g / distance_scale_a."""
    true_position = grid / distance_scale_a
    return np.asarray(
        (true_time_at(true_position, speed_b) - true_time_at(true_position, speed_a)) * 1000.0,
        dtype=np.float64,
    )


LapWithSamples = tuple[Lap, list[TelemetrySample]]


def _lap_time(lap_model: Lap) -> float:
    assert lap_model.lap_time_seconds is not None
    return lap_model.lap_time_seconds


def _compare(
    lap_a_and_samples: LapWithSamples, lap_b_and_samples: LapWithSamples
) -> tuple[LapAlignment, FloatArray]:
    lap_a, samples_a = lap_a_and_samples
    lap_b, samples_b = lap_b_and_samples
    alignment = align_laps(lap_a, samples_a, lap_b, samples_b, RESOLUTION)
    return alignment, compute_delta_ms(alignment.lap_a, alignment.lap_b)


def test_different_reconstructed_lap_distances_same_driving_gives_zero_delta() -> None:
    # Identical driving; lap B's integrated distance overshoots by 1% (30m
    # over a 3km lap -- the size of the real Monaco discrepancy).
    lap_a = simulated_lap()
    lap_b = simulated_lap(distance_scale=1.01, driver_id="LEC")

    alignment, delta_ms = _compare(lap_a, lap_b)

    assert alignment.progress_aligned
    np.testing.assert_allclose(delta_ms, 0.0, atol=1.0)

    # The pre-fix raw-distance method on the same input -- shows what this
    # test guards against: B is read ~30m short of its finish line.
    legacy_grid = build_distance_grid(max_distance(lap_a[1]), max_distance(lap_b[1]), RESOLUTION)
    legacy_delta = compute_delta_ms(
        align_lap(lap_a[1], legacy_grid), align_lap(lap_b[1], legacy_grid)
    )
    assert abs(legacy_delta[-1]) > 100.0


def test_equal_reconstructed_distances_matches_true_delta_everywhere() -> None:
    speed_b = _scaled_speed((0.98, 0.98, 0.98))
    alignment, delta_ms = _compare(simulated_lap(), simulated_lap(speed_mps=speed_b))

    assert alignment.progress_aligned
    truth = _true_delta_ms(alignment.grid, 1.0, _default_speed_mps, speed_b)
    np.testing.assert_allclose(delta_ms, truth, atol=INTERPOLATION_TOLERANCE_MS)


def test_drifted_distances_still_match_true_delta_everywhere() -> None:
    speed_b = _scaled_speed((1.01, 0.97, 1.0))
    lap_a = simulated_lap(distance_scale=0.995)
    lap_b = simulated_lap(speed_mps=speed_b, distance_scale=1.012)

    alignment, delta_ms = _compare(lap_a, lap_b)

    truth = _true_delta_ms(alignment.grid, 0.995, _default_speed_mps, speed_b)
    np.testing.assert_allclose(delta_ms, truth, atol=INTERPOLATION_TOLERANCE_MS)


def _sector_varying_drift(rates: tuple[float, float, float]) -> Callable[[FloatArray], FloatArray]:
    """Cumulative distance error that accumulates at a different rate in
    each sector (e.g. +2%, -1%, +3% of distance travelled) -- real
    integration drift is not uniform around a lap."""
    breakpoints = np.array([0.0, *SECTOR_LINES_M, TRACK_LENGTH_M])
    error_at_breaks = np.concatenate(([0.0], np.cumsum(np.diff(breakpoints) * np.array(rates))))

    def error(position_m: FloatArray) -> FloatArray:
        return np.asarray(np.interp(position_m, breakpoints, error_at_breaks), dtype=np.float64)

    return error


def test_sector_lines_absorb_drift_that_varies_from_sector_to_sector() -> None:
    speed_b = _scaled_speed((1.0, 0.99, 1.0))
    lap_a = simulated_lap()
    drift = _sector_varying_drift((0.02, -0.01, 0.03))
    lap_b = simulated_lap(speed_mps=speed_b, distance_error_m=drift)

    alignment, delta_ms = _compare(lap_a, lap_b)

    truth = _true_delta_ms(alignment.grid, 1.0, _default_speed_mps, speed_b)
    np.testing.assert_allclose(delta_ms, truth, atol=INTERPOLATION_TOLERANCE_MS)

    # Without sector times only start/finish can be anchored, and the
    # non-uniform drift shows up mid-lap -- which is why sector lines are
    # used whenever both laps have them.
    no_sectors = {"sector_1_seconds": None, "sector_2_seconds": None, "sector_3_seconds": None}
    endpoint_only, endpoint_delta = _compare(
        (lap_a[0].model_copy(update=no_sectors), lap_a[1]),
        (lap_b[0].model_copy(update=no_sectors), lap_b[1]),
    )
    endpoint_truth = _true_delta_ms(endpoint_only.grid, 1.0, _default_speed_mps, speed_b)
    assert np.abs(endpoint_delta - endpoint_truth).max() > 50.0


def test_different_sampling_rates_do_not_change_the_result() -> None:
    lap_a = simulated_lap(sample_interval_s=0.1)
    lap_b = simulated_lap(sample_interval_s=0.27, distance_scale=1.006)

    alignment, delta_ms = _compare(lap_a, lap_b)

    assert alignment.progress_aligned
    # Linear interpolation between 0.27s-spaced samples on a curved
    # distance/time trace costs a few ms mid-lap; the endpoints are exact.
    np.testing.assert_allclose(delta_ms, 0.0, atol=5.0)
    assert delta_ms[0] == pytest.approx(0.0, abs=1e-9)
    assert delta_ms[-1] == pytest.approx(0.0, abs=1e-9)


def test_endpoints_both_laps_start_at_zero_and_finish_at_their_own_lap_time() -> None:
    speed_b = _scaled_speed((1.0, 0.99, 0.99))
    # Non-zero, opposite-signed start distances, as seen in real data
    # (e.g. +0.027m / -0.027m at Monaco).
    lap_a = simulated_lap(start_distance_m=0.03)
    lap_b = simulated_lap(speed_mps=speed_b, start_distance_m=-0.03, distance_scale=1.008)

    alignment, delta_ms = _compare(lap_a, lap_b)

    assert alignment.grid[0] == 0.0
    # Grid ends at lap A's own covered distance -- no premature truncation.
    assert alignment.grid[-1] == pytest.approx(TRACK_LENGTH_M)
    assert alignment.lap_a.time_seconds[0] == pytest.approx(0.0, abs=1e-12)
    assert alignment.lap_b.time_seconds[0] == pytest.approx(0.0, abs=1e-12)
    assert alignment.lap_a.time_seconds[-1] == pytest.approx(lap_a[0].lap_time_seconds)
    assert alignment.lap_b.time_seconds[-1] == pytest.approx(lap_b[0].lap_time_seconds)
    lap_time_difference_ms = (_lap_time(lap_b[0]) - _lap_time(lap_a[0])) * 1000.0
    assert delta_ms[-1] == pytest.approx(lap_time_difference_ms, abs=1e-6)


def test_identical_laps_have_zero_delta_and_identical_channels() -> None:
    alignment, delta_ms = _compare(simulated_lap(), simulated_lap())

    np.testing.assert_allclose(delta_ms, 0.0, atol=1e-9)
    for channel, values in alignment.lap_a.channels.items():
        np.testing.assert_allclose(values, alignment.lap_b.channels[channel])


def test_consistently_faster_lap_a_gives_a_growing_positive_delta() -> None:
    speed_b = _scaled_speed((0.97, 0.97, 0.97))
    _, delta_ms = _compare(simulated_lap(), simulated_lap(speed_mps=speed_b, distance_scale=1.01))

    assert np.all(delta_ms[1:] > 0)
    assert np.all(np.diff(delta_ms) >= -1e-6)


def test_drivers_faster_in_different_sectors() -> None:
    # B faster in sector 1, slower in sectors 2 and 3, on a drifted lap.
    speed_b = _scaled_speed((1.03, 0.98, 0.99))
    lap_a = simulated_lap()
    lap_b = simulated_lap(speed_mps=speed_b, distance_scale=1.009)

    alignment, delta_ms = _compare(lap_a, lap_b)
    sectors = compute_lap_sector_deltas(lap_a[0], lap_b[0])

    assert [sector.faster for sector in sectors] == ["b", "a", "a"]
    # Each sector compares the time actually spent between the same two
    # timing lines (true crossing times from the speed profiles).
    truth_lines = [
        float(true_time_at(line, speed_b) - true_time_at(line, _default_speed_mps)) * 1000.0
        for line in (*SECTOR_LINES_M, TRACK_LENGTH_M)
    ]
    expected = np.diff([0.0, *truth_lines])
    assert [sector.delta_ms for sector in sectors] == pytest.approx(expected, abs=1e-6)
    # The sector table and the delta curve agree: the curve passes through
    # the cumulative truth at each sector line, and the sectors sum to the
    # overall lap delta.
    line_positions = np.array([*SECTOR_LINES_M, TRACK_LENGTH_M])
    curve_at_lines = np.interp(line_positions, alignment.grid, delta_ms)
    np.testing.assert_allclose(curve_at_lines, truth_lines, atol=INTERPOLATION_TOLERANCE_MS)
    assert sum(sector.delta_ms for sector in sectors) == pytest.approx(delta_ms[-1], abs=1e-6)


def test_duplicate_distance_samples_use_first_arrival_and_keep_exact_endpoints() -> None:
    lap_a = simulated_lap()
    lap_b_model, samples_b = simulated_lap(distance_scale=1.004)
    # Car B holds still for 0.6s halfway round: three extra samples at the
    # same distance, later in time (a real pattern near-stationary laps show).
    middle = samples_b[len(samples_b) // 2]
    stopped = [
        sample(distance_m=middle.distance_m, time_seconds=middle.time_seconds + offset)
        for offset in (0.0001, 0.0002, 0.0003)
    ]

    alignment, delta_ms = _compare(lap_a, (lap_b_model, samples_b + stopped))

    assert alignment.progress_aligned
    assert np.all(np.isfinite(delta_ms))
    np.testing.assert_allclose(delta_ms, 0.0, atol=1.0)


def test_unverified_lap_span_falls_back_to_the_raw_distance_grid() -> None:
    lap_a = simulated_lap()
    lap_b_model, samples_b = simulated_lap(distance_scale=1.01)
    # Telemetry that starts late (like a lap-1 out-lap): drop the first 2s.
    late_start = [s for s in samples_b if s.time_seconds >= 2.0]

    alignment, _ = _compare(lap_a, (lap_b_model, late_start))

    assert verified_lap_span(lap_b_model, late_start) is None
    assert not alignment.progress_aligned
    shorter = min(max_distance(lap_a[1]), max_distance(late_start))
    assert alignment.grid[-1] == pytest.approx(shorter)


def test_lap_without_an_official_time_falls_back() -> None:
    lap_a = simulated_lap()
    lap_b_model, samples_b = simulated_lap()
    untimed = lap_b_model.model_copy(update={"lap_time_seconds": None})

    alignment, _ = _compare(lap_a, (untimed, samples_b))

    assert verified_lap_span(untimed, samples_b) is None
    assert not alignment.progress_aligned


def test_missing_sector_times_still_align_on_start_and_finish() -> None:
    speed_b = _scaled_speed((0.99, 0.99, 0.99))
    lap_a = simulated_lap()
    lap_b_model, samples_b = simulated_lap(speed_mps=speed_b, distance_scale=1.01)
    no_sectors = lap_b_model.model_copy(
        update={"sector_1_seconds": None, "sector_2_seconds": None, "sector_3_seconds": None}
    )

    alignment, delta_ms = _compare(lap_a, (no_sectors, samples_b))

    assert alignment.progress_aligned
    lap_time_difference_ms = (_lap_time(no_sectors) - _lap_time(lap_a[0])) * 1000.0
    assert delta_ms[-1] == pytest.approx(lap_time_difference_ms, abs=1e-6)
    # Uniform drift: start/finish anchoring alone is already exact.
    truth = _true_delta_ms(alignment.grid, 1.0, _default_speed_mps, speed_b)
    np.testing.assert_allclose(delta_ms, truth, atol=INTERPOLATION_TOLERANCE_MS)
    assert compute_lap_sector_deltas(lap_a[0], no_sectors) == []


def test_verified_lap_span_tolerates_float_noise_but_not_a_missing_second() -> None:
    samples = [sample(distance_m=0.0, time_seconds=0.0), sample(distance_m=10.0, time_seconds=90.0)]

    assert verified_lap_span(lap(lap_time_seconds=90.0005), samples) == pytest.approx(90.0)
    assert verified_lap_span(lap(lap_time_seconds=91.0), samples) is None


def test_sector_anchor_outside_the_lap_is_ignored_not_extrapolated() -> None:
    lap_a = simulated_lap()
    lap_b_model, samples_b = simulated_lap(distance_scale=1.01)
    # Corrupt sector 1 so its boundary would fall after the finish line.
    corrupt = lap_b_model.model_copy(update={"sector_1_seconds": 999.0})

    alignment, delta_ms = _compare(lap_a, (corrupt, samples_b))

    assert alignment.progress_aligned
    assert delta_ms[-1] == pytest.approx(0.0, abs=1e-6)
    np.testing.assert_allclose(delta_ms, 0.0, atol=1.0)
