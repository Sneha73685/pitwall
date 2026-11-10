"""Distance-grid alignment for two-lap comparison (M6; timing-line
anchored progress alignment added by the lap-delta correctness fix,
docs/adr/0012-lap-comparison-progress-alignment.md).

Two alignment strategies live here, chosen per comparison by align_laps():

1. Timing-line anchored progress alignment (the default whenever both
   laps' telemetry provably covers the whole timed lap). distance_m is
   reconstructed by integrating speed over time, so two laps around the
   same circuit routinely disagree about the total lap length by tens of
   metres (2024 Monaco Q: LEC lap 25 integrates to 3265.0m, PIA lap 23 to
   3295.7m). Comparing raw distance values therefore compares one car at
   the finish line with the other one still short of it. Instead, each
   lap's own distance is mapped onto a shared reference axis (lap A's
   distance, measured from lap A's own start) piecewise-linearly between
   physical timing lines whose crossing times are known exactly for every
   lap: the start line (t=0), the sector 1 and sector 2 lines (cumulative
   official sector times), and the finish line (the end of the lap). Each
   lap's distance drift is thereby absorbed within each segment, both laps
   reach their own finish line at the same reference position, and the
   delta at every timing line equals the official timing difference.
   Original distance_m values are never modified -- the mapping only
   produces a comparison coordinate.

2. The original M6 raw-distance grid (docs/m6-design-review.md §8.2),
   truncated at the shorter lap's max distance. Kept only as the fallback
   for laps whose telemetry span cannot be verified against an official
   lap time (out-laps, in-laps, laps with no lap time) -- for those there
   is no trustworthy finish-line anchor to align on.

Interpolation is linear (np.interp) in both cases -- the approved M6
interpolation implementation; spline overshoot near hard-braking
transients is a real correctness risk (docs/m6-design-review.md §8.3).

Callers must run validation.validate_monotonic() on each lap's samples
before calling anything here -- np.interp silently produces meaningless
results if its x-array isn't ascending, and this module does not re-check
that itself.
"""

from dataclasses import dataclass

import numpy as np
import numpy.typing as npt

from app.models.lap_comparison import COMPARE_CHANNELS
from app.models.telemetry import Lap, TelemetrySample

FloatArray = npt.NDArray[np.float64]

# How far a lap's telemetry time span may differ from its official lap
# time and still count as covering the whole timed lap. Across all 704
# processed sessions (2020-2026), 327,162 timed laps have a span equal to
# their lap time (FastF1 slices telemetry on the lap's own start/end
# timestamps), 4,899 differ by more than 50ms (4,067 of them lap 1, whose
# telemetry starts late), and none fall in between -- so a timing-
# resolution tolerance (1ms, plus float headroom) separates them cleanly.
LAP_SPAN_TOLERANCE_SECONDS = 0.0015


@dataclass(frozen=True)
class AlignedLap:
    """One lap's time and telemetry channels, interpolated onto a shared distance grid."""

    time_seconds: FloatArray
    channels: dict[str, FloatArray]


def _channel_value(sample: TelemetrySample, channel: str) -> float:
    """Read one channel's numeric value off a sample, converting booleans to
    0.0/1.0 -- matching the M5 frontend's own boolean-channel convention
    (frontend/src/features/telemetry-charts/chartOptions.ts's channelValue()),
    so a distance-realigned boolean trace behaves the same way on both sides
    of the API boundary.
    """
    raw = getattr(sample, channel)
    if isinstance(raw, bool):
        return 1.0 if raw else 0.0
    return float(raw)


def max_distance(samples: list[TelemetrySample]) -> float:
    """The furthest distance_m reached in a lap's telemetry."""
    return max(sample.distance_m for sample in samples)


def build_distance_grid(
    max_distance_a: float, max_distance_b: float, resolution: int
) -> FloatArray:
    """`resolution` evenly-spaced points from 0 to the shorter of the two
    laps' max distance (docs/m6-design-review.md §8.2 step 2) -- e.g. one
    lap's telemetry being truncated (an out-lap/in-lap) doesn't extrapolate
    the other lap past what it actually covers.
    """
    shorter_max_distance = min(max_distance_a, max_distance_b)
    return np.linspace(0.0, shorter_max_distance, resolution).astype(np.float64)


def align_lap(samples: list[TelemetrySample], grid: FloatArray) -> AlignedLap:
    """Interpolate one lap's time and telemetry channels onto `grid`.

    `samples` must be sorted ascending by distance_m (ParquetRepository's
    default return order already satisfies this) and must have already
    passed validate_monotonic() -- see module docstring.
    """
    distance = np.array([sample.distance_m for sample in samples], dtype=np.float64)
    time = np.array([sample.time_seconds for sample in samples], dtype=np.float64)

    aligned_time = np.interp(grid, distance, time)
    aligned_channels = {
        channel: np.interp(
            grid,
            distance,
            np.array([_channel_value(sample, channel) for sample in samples], dtype=np.float64),
        )
        for channel in COMPARE_CHANNELS
    }
    return AlignedLap(time_seconds=aligned_time, channels=aligned_channels)


@dataclass(frozen=True)
class LapAlignment:
    """Both laps aligned onto one shared grid.

    `grid` is in metres along lap A's own distance from its start line.
    `progress_aligned` is True when the timing-line anchored strategy was
    used, False when the raw-distance fallback was (see module docstring).
    """

    grid: FloatArray
    lap_a: AlignedLap
    lap_b: AlignedLap
    progress_aligned: bool


@dataclass(frozen=True)
class _Chronological:
    """One lap's samples in time order, with time measured from the first sample."""

    time: FloatArray
    distance: FloatArray
    samples: list[TelemetrySample]


def _chronological(samples: list[TelemetrySample]) -> _Chronological:
    ordered = sorted(samples, key=lambda sample: sample.time_seconds)
    time = np.array([sample.time_seconds for sample in ordered], dtype=np.float64)
    distance = np.array([sample.distance_m for sample in ordered], dtype=np.float64)
    return _Chronological(time=time - time[0], distance=distance, samples=ordered)


def verified_lap_span(lap: Lap, samples: list[TelemetrySample]) -> float | None:
    """The lap's telemetry time span, if it matches the official lap time.

    A match means the first sample is the start-line crossing and the last
    sample is the finish-line crossing -- the precondition for anchoring
    on them. Returns None when the lap has no official time or its
    telemetry covers a different interval (e.g. an out-lap whose telemetry
    starts after the timed lap did).
    """
    if lap.lap_time_seconds is None or not samples:
        return None
    times = [sample.time_seconds for sample in samples]
    span = max(times) - min(times)
    if abs(span - lap.lap_time_seconds) > LAP_SPAN_TOLERANCE_SECONDS:
        return None
    return span


def _interior_anchor_times(lap: Lap, span: float) -> list[float]:
    """Elapsed time at the sector 1 and sector 2 timing lines.

    Stops at the first missing sector time (never guesses one), and drops
    any boundary not strictly inside the lap. The sector 3 line is the
    finish line, which the span itself already anchors.
    """
    anchors: list[float] = []
    cumulative = 0.0
    for sector_seconds in (lap.sector_1_seconds, lap.sector_2_seconds):
        if sector_seconds is None:
            break
        cumulative += sector_seconds
        if not LAP_SPAN_TOLERANCE_SECONDS < cumulative < span - LAP_SPAN_TOLERANCE_SECONDS:
            break
        anchors.append(cumulative)
    return anchors


def _strictly_increasing(values: FloatArray) -> bool:
    return bool(np.all(np.diff(values) > 0))


def _align_on_reference(
    lap: _Chronological, anchor_distances: FloatArray, reference: FloatArray, grid: FloatArray
) -> AlignedLap:
    """Map one lap's distances onto the reference axis piecewise-linearly
    between its own timing-line distances, then interpolate its time and
    channels onto `grid`.

    Where the car didn't move between samples (duplicate positions --
    typically a near-stationary car), the first sample at that position is
    kept: the time a lap *first reaches* a point is what a time delta
    compares.
    """
    position = np.interp(lap.distance, anchor_distances, reference)
    unique_position, first_index = np.unique(position, return_index=True)

    aligned_time = np.interp(grid, unique_position, lap.time[first_index])
    aligned_channels = {
        channel: np.interp(
            grid,
            unique_position,
            np.array(
                [_channel_value(lap.samples[index], channel) for index in first_index],
                dtype=np.float64,
            ),
        )
        for channel in COMPARE_CHANNELS
    }
    return AlignedLap(time_seconds=aligned_time, channels=aligned_channels)


def align_laps(
    lap_a: Lap,
    samples_a: list[TelemetrySample],
    lap_b: Lap,
    samples_b: list[TelemetrySample],
    resolution: int,
) -> LapAlignment:
    """Align two laps onto one grid -- timing-line anchored when both laps'
    telemetry spans are verified against their official lap times, the
    original raw-distance grid otherwise (see module docstring).
    """
    span_a = verified_lap_span(lap_a, samples_a)
    span_b = verified_lap_span(lap_b, samples_b)

    if span_a is not None and span_b is not None:
        chrono_a = _chronological(samples_a)
        chrono_b = _chronological(samples_b)
        interior_a = _interior_anchor_times(lap_a, span_a)
        interior_b = _interior_anchor_times(lap_b, span_b)
        shared = min(len(interior_a), len(interior_b))
        # Prefer every timing line both laps share; if any of them doesn't
        # land at a strictly increasing distance (a degenerate lap), fall
        # back to start/finish anchors only rather than fold the axis.
        for interior_count in dict.fromkeys((shared, 0)):
            times_a = np.array([0.0, *interior_a[:interior_count], span_a], dtype=np.float64)
            times_b = np.array([0.0, *interior_b[:interior_count], span_b], dtype=np.float64)
            distances_a = np.interp(times_a, chrono_a.time, chrono_a.distance)
            distances_b = np.interp(times_b, chrono_b.time, chrono_b.distance)
            if _strictly_increasing(distances_a) and _strictly_increasing(distances_b):
                reference = distances_a - distances_a[0]
                grid = np.linspace(0.0, reference[-1], resolution).astype(np.float64)
                return LapAlignment(
                    grid=grid,
                    lap_a=_align_on_reference(chrono_a, distances_a, reference, grid),
                    lap_b=_align_on_reference(chrono_b, distances_b, reference, grid),
                    progress_aligned=True,
                )

    grid = build_distance_grid(max_distance(samples_a), max_distance(samples_b), resolution)
    return LapAlignment(
        grid=grid,
        lap_a=align_lap(samples_a, grid),
        lap_b=align_lap(samples_b, grid),
        progress_aligned=False,
    )
