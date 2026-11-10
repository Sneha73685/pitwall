"""Per-sector delta aggregation for two-lap comparison (M6; per-lap
sector boundaries added by the lap-delta correctness fix,
docs/adr/0012-lap-comparison-progress-alignment.md).

Only sector *times* exist anywhere in the current schema (Phase 0
finding: sector_1_seconds/sector_2_seconds/sector_3_seconds on Lap) --
there is no sector-boundary *distance* in either the backend or pipeline
models.

compute_lap_sector_deltas() is used whenever alignment.align_laps()
produced a timing-line anchored alignment. Each lap's sector boundaries
are that lap's own cumulative sector times -- the moments that car
crossed the physical sector lines -- so each sector compares the time
each driver actually spent between the same two lines. The anchored
delta curve passes through exactly these values at the sector lines, so
the table and the chart agree, and the three sectors sum to the
lap-time difference.

compute_sector_deltas() is the original M6 method, kept only for the
raw-distance fallback alignment (laps whose telemetry span can't be
verified against an official lap time). It derives boundary distances
from lap A's telemetry alone and reads both laps' delta at those raw
distances -- which is only meaningful when both laps' distance axes
agree, and is why it is no longer used for verified laps.
"""

from typing import Literal

import numpy as np

from app.models.lap_comparison import SectorDelta
from app.models.telemetry import Lap, TelemetrySample
from app.services.lap_comparison.alignment import FloatArray

_SECTOR_NUMBERS: tuple[Literal[1, 2, 3], ...] = (1, 2, 3)


def _cumulative_sector_boundaries(lap: Lap) -> list[float]:
    """Cumulative elapsed time (seconds) at the end of sectors 1, 2, and 3.

    A missing sector time (an incomplete/partial lap) stops accumulation
    at that point rather than guessing a value for it -- callers get
    fewer boundaries, not a fabricated one.
    """
    boundaries: list[float] = []
    cumulative = 0.0
    for sector_seconds in (lap.sector_1_seconds, lap.sector_2_seconds, lap.sector_3_seconds):
        if sector_seconds is None:
            break
        cumulative += sector_seconds
        boundaries.append(cumulative)
    return boundaries


def compute_sector_deltas(
    lap_a: Lap,
    samples_a: list[TelemetrySample],
    grid: FloatArray,
    delta_ms: FloatArray,
) -> list[SectorDelta]:
    """Per-sector delta_ms, diffing delta_ms at consecutive sector-boundary
    distances (derived from lap A's sector times). Returns fewer than 3
    entries if lap A's sector times are incomplete, and [] if none exist.
    """
    boundary_times = _cumulative_sector_boundaries(lap_a)
    if not boundary_times:
        return []

    # Re-sort by time (not the repository's default distance order) before
    # inverting time->distance, for the same reason validation.py does --
    # np.interp's x-array (here, time) must be ascending to mean anything.
    ordered = sorted(samples_a, key=lambda sample: sample.time_seconds)
    time = np.array([sample.time_seconds for sample in ordered], dtype=float)
    distance = np.array([sample.distance_m for sample in ordered], dtype=float)

    boundary_distances = np.interp(boundary_times, time, distance)
    # Sector boundaries can't extend past the common grid (the shorter of
    # the two laps' max distance, per alignment.build_distance_grid) --
    # clip rather than extrapolate past what was actually compared.
    boundary_distances = np.clip(boundary_distances, grid[0], grid[-1])
    delta_at_boundaries = np.interp(boundary_distances, grid, delta_ms)

    sectors: list[SectorDelta] = []
    previous_delta = 0.0  # delta_ms(0) is always ~0 -- see test_delta_at_distance_zero_is_...
    for sector_number, boundary_delta in zip(_SECTOR_NUMBERS, delta_at_boundaries, strict=False):
        segment_delta = float(boundary_delta - previous_delta)
        sectors.append(
            SectorDelta(
                sector=sector_number,
                delta_ms=segment_delta,
                faster="a" if segment_delta >= 0 else "b",
            )
        )
        previous_delta = float(boundary_delta)
    return sectors


def _faster(delta_ms: float) -> Literal["a", "b"]:
    """Sign convention shared with delta.compute_delta_ms: positive (or
    zero) delta_ms means lap A was faster over that segment."""
    return "a" if delta_ms >= 0 else "b"


def compute_lap_sector_deltas(lap_a: Lap, lap_b: Lap) -> list[SectorDelta]:
    """Per-sector delta_ms from each lap's own sector boundaries.

    delta_ms for sector k = (lap B's time in sector k - lap A's) * 1000,
    the same sign convention as the cumulative delta. Only sectors both
    laps have a time for are returned (stopping at the first sector either
    lap is missing), so nothing is guessed.
    """
    boundaries_a = _cumulative_sector_boundaries(lap_a)
    boundaries_b = _cumulative_sector_boundaries(lap_b)

    sectors: list[SectorDelta] = []
    previous_a = previous_b = 0.0
    for sector_number, boundary_a, boundary_b in zip(
        _SECTOR_NUMBERS, boundaries_a, boundaries_b, strict=False
    ):
        segment_delta = ((boundary_b - previous_b) - (boundary_a - previous_a)) * 1000.0
        sectors.append(
            SectorDelta(sector=sector_number, delta_ms=segment_delta, faster=_faster(segment_delta))
        )
        previous_a, previous_b = boundary_a, boundary_b
    return sectors
