"""Shared synthetic Lap/TelemetrySample builders for the M6 domain-logic
test suite (test_lap_comparison_{validation,alignment,delta,sectors}.py).

Pure in-memory Pydantic objects -- no Parquet, no repository, no network,
matching this module's own pure-function scope (app/services/lap_comparison/
takes/returns plain objects, never touches the filesystem).
"""

from collections.abc import Callable

import numpy as np

from app.models.telemetry import Lap, TelemetrySample
from app.services.lap_comparison.alignment import FloatArray


def lap(**overrides: object) -> Lap:
    defaults: dict[str, object] = {
        "driver_id": "VER",
        "lap_number": 1,
        "lap_time_seconds": 90.0,
        "sector_1_seconds": 30.0,
        "sector_2_seconds": 30.0,
        "sector_3_seconds": 30.0,
        "is_personal_best": True,
        "is_accurate": True,
    }
    defaults.update(overrides)
    return Lap(**defaults)  # type: ignore[arg-type]


def sample(**overrides: object) -> TelemetrySample:
    defaults: dict[str, object] = {
        "distance_m": 0.0,
        "time_seconds": 0.0,
        "speed_kph": 250.0,
        "throttle_pct": 100.0,
        "brake_active": False,
        "rpm": 11000.0,
        "gear": 7,
        "drs_active": False,
        "x": 0.0,
        "y": 0.0,
        "z": 0.0,
    }
    defaults.update(overrides)
    return TelemetrySample(**defaults)  # type: ignore[arg-type]


def constant_speed_lap(
    *, distance_step: float, time_step: float, count: int
) -> list[TelemetrySample]:
    """A lap with a perfectly linear distance<->time relationship (constant
    speed), sorted ascending by distance -- matching ParquetRepository's
    actual return order, and the simplest possible input with an exactly
    known analytic interpolation result.
    """
    return [sample(distance_m=i * distance_step, time_seconds=i * time_step) for i in range(count)]


# --- Simulated laps with known ground truth (lap-delta correctness fix,
# docs/adr/0012-lap-comparison-progress-alignment.md) ---------------------

TRACK_LENGTH_M = 3000.0
SECTOR_LINES_M = (1000.0, 2000.0)


def _default_speed_mps(position_m: FloatArray) -> FloatArray:
    """A plausible circuit speed trace: fast straights and slow corners
    (roughly 22-78 m/s, i.e. 80-280 km/h)."""
    return np.asarray(
        50.0 + 28.0 * np.sin(2.0 * np.pi * 4.0 * position_m / TRACK_LENGTH_M), dtype=np.float64
    )


def true_time_at(
    position_m: FloatArray | float,
    speed_mps: Callable[[FloatArray], FloatArray] = _default_speed_mps,
) -> FloatArray:
    """Exact elapsed time at each true track position: t(s) = integral of ds/v(s),
    on a 0.1m quadrature grid."""
    fine = np.linspace(0.0, TRACK_LENGTH_M, 30001, dtype=np.float64)
    pace = 1.0 / speed_mps(fine)
    elapsed = np.concatenate(([0.0], np.cumsum((pace[1:] + pace[:-1]) / 2.0 * np.diff(fine))))
    return np.asarray(np.interp(position_m, fine, elapsed), dtype=np.float64)


def simulated_lap(
    *,
    speed_mps: Callable[[FloatArray], FloatArray] = _default_speed_mps,
    sample_interval_s: float = 0.125,
    distance_scale: float = 1.0,
    distance_error_m: Callable[[FloatArray], FloatArray] | None = None,
    start_distance_m: float = 0.0,
    lap_number: int = 1,
    driver_id: str = "VER",
) -> tuple[Lap, list[TelemetrySample]]:
    """One full timed lap of a TRACK_LENGTH_M circuit with known ground truth.

    The car's true position follows `speed_mps`; telemetry is sampled every
    `sample_interval_s` (default ~ the real data's median 0.128s) plus one
    final sample exactly at the finish line,
    like FastF1's lap slicing. Reported `distance_m` is the true position
    times `distance_scale`, plus `distance_error_m(position)` if given (a
    position-dependent drift), plus `start_distance_m` -- modelling the real
    integration drift that makes two laps of the same circuit report
    different total distances. Sector times are the exact true crossing
    times of SECTOR_LINES_M, and the lap time equals the telemetry span.
    """
    fine = np.linspace(0.0, TRACK_LENGTH_M, 30001, dtype=np.float64)
    elapsed = true_time_at(fine, speed_mps)
    lap_time = float(elapsed[-1])
    times = np.append(np.arange(0.0, lap_time, sample_interval_s), lap_time)
    positions = np.interp(times, elapsed, fine)
    reported = start_distance_m + distance_scale * positions
    if distance_error_m is not None:
        reported = reported + distance_error_m(positions)
    s1, s2 = (float(t) for t in true_time_at(np.array(SECTOR_LINES_M), speed_mps))

    samples = [
        sample(
            distance_m=float(distance),
            time_seconds=float(time),
            speed_kph=float(speed_mps(np.array([position]))[0] * 3.6),
        )
        for time, position, distance in zip(times, positions, reported, strict=True)
    ]
    lap_model = lap(
        driver_id=driver_id,
        lap_number=lap_number,
        lap_time_seconds=lap_time,
        sector_1_seconds=s1,
        sector_2_seconds=s2 - s1,
        sector_3_seconds=lap_time - s2,
    )
    # Return in distance order, like ParquetRepository.get_telemetry().
    return lap_model, sorted(samples, key=lambda item: item.distance_m)
