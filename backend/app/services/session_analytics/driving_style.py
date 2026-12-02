"""Per-lap and pooled-per-driver driving-style metrics (M8 §8.3):
full-throttle percentage and brake-event (rising-edge) counting.
"""

from dataclasses import dataclass

import numpy as np

from app.models.telemetry import TelemetrySample
from app.repositories.base import LapTelemetryColumns

FULL_THROTTLE_THRESHOLD_PCT = 99.0
"""`throttle_pct >= 99`, not `== 100`: absorbs sensor noise near full
throttle without a fitted/learned threshold (design doc §8.3's explicit
"threshold-based, not modeled" decision). A fixed, documented constant,
not a magic number re-typed elsewhere.
"""


def _full_throttle_sample_counts(samples: list[TelemetrySample]) -> tuple[int, int]:
    """`(full_throttle_sample_count, total_sample_count)` for one lap's
    telemetry -- the raw counts pooled aggregation needs (see
    `pooled_full_throttle_pct`), not an already-divided per-lap percentage.
    """
    total = len(samples)
    full_throttle = sum(
        1 for sample in samples if sample.throttle_pct >= FULL_THROTTLE_THRESHOLD_PCT
    )
    return full_throttle, total


def full_throttle_pct(samples: list[TelemetrySample]) -> float | None:
    """One lap's full-throttle percentage. `None` (not `0.0`) if the lap
    has no telemetry samples at all -- "no data" and "never at full
    throttle" are different things.
    """
    full_throttle, total = _full_throttle_sample_counts(samples)
    if total == 0:
        return None
    return full_throttle / total * 100.0


def pooled_full_throttle_pct(samples_by_lap: list[list[TelemetrySample]]) -> float | None:
    """Driver/session-level full-throttle percentage, pooled across laps:
    `(total full-throttle samples across all given laps) / (total samples
    across all given laps) * 100` -- NOT a mean of each lap's own
    percentage (plan §0.5's explicit decision), since an unweighted
    mean-of-means would over/under-weight laps with different sample
    counts.
    """
    total_full_throttle = 0
    total_samples = 0
    for samples in samples_by_lap:
        full_throttle, total = _full_throttle_sample_counts(samples)
        total_full_throttle += full_throttle
        total_samples += total
    if total_samples == 0:
        return None
    return total_full_throttle / total_samples * 100.0


def brake_event_count(samples: list[TelemetrySample]) -> int:
    """Count of `brake_active` rising edges (`False -> True` transitions)
    over one lap, in chronological order.

    No threshold or debounce window is needed: `brake_active` is already a
    clean boolean signal (Phase 0 finding, plan §0.2 Q2 -- confirmed
    against `TelemetrySample.brake_active: bool`), unlike the continuous/
    pressure channel the design doc's §8.3 treated as a live possibility.

    Samples are re-sorted by `time_seconds` before counting:
    `ParquetRepository.get_telemetry()` returns samples sorted by
    `distance_m`, and a "rising edge" is only a meaningful concept in
    chronological order -- the same caveat `validate_monotonic` and
    `compute_sector_deltas` already document elsewhere in this codebase.
    """
    ordered = sorted(samples, key=lambda sample: sample.time_seconds)
    count = 0
    was_braking = False
    for sample in ordered:
        if sample.brake_active and not was_braking:
            count += 1
        was_braking = sample.brake_active
    return count


@dataclass(frozen=True)
class LapTelemetryStats:
    """Everything the session analytics need from one lap's telemetry:
    the raw counts behind `full_throttle_pct`/`pooled_full_throttle_pct`
    and the lap's `brake_event_count`. Built either from `TelemetrySample`
    lists (`lap_telemetry_stats_from_samples`, the reference definitions
    above) or, for the full-session endpoint, straight from numeric columns
    (`lap_telemetry_stats`), which must give identical numbers."""

    sample_count: int
    full_throttle_sample_count: int
    brake_event_count: int

    @property
    def full_throttle_pct(self) -> float | None:
        """Same arithmetic as `full_throttle_pct(samples)`."""
        if self.sample_count == 0:
            return None
        return self.full_throttle_sample_count / self.sample_count * 100.0


def lap_telemetry_stats_from_samples(samples: list[TelemetrySample]) -> LapTelemetryStats:
    full_throttle, total = _full_throttle_sample_counts(samples)
    return LapTelemetryStats(
        sample_count=total,
        full_throttle_sample_count=full_throttle,
        brake_event_count=brake_event_count(samples),
    )


def lap_telemetry_stats(columns: LapTelemetryColumns) -> LapTelemetryStats:
    """`lap_telemetry_stats_from_samples` computed on arrays, for the rows
    and row order `get_telemetry` would return (which `columns` carries).

    Brake events: `brake_event_count` re-sorts by `time_seconds` with
    Python's stable sort, so ties keep their distance order; a stable numpy
    argsort matches that exactly. Python's sort has no defined order for
    NaN keys, so a lap with any NaN time uses the very same `sorted()` call
    instead of approximating it."""
    throttle = columns.throttle_pct
    brake = columns.brake_active
    time_seconds = columns.time_seconds
    if np.isnan(time_seconds).any():
        order = sorted(range(len(time_seconds)), key=lambda i: float(time_seconds[i]))
        chronological = brake[np.asarray(order, dtype=np.intp)]
    else:
        chronological = brake[np.argsort(time_seconds, kind="stable")]
    # Rising edges, starting from "not braking" (as in brake_event_count).
    if len(chronological) == 0:
        brake_events = 0
    else:
        brake_events = int(chronological[0]) + int(
            np.count_nonzero(chronological[1:] & ~chronological[:-1])
        )
    return LapTelemetryStats(
        sample_count=len(columns),
        full_throttle_sample_count=int(np.count_nonzero(throttle >= FULL_THROTTLE_THRESHOLD_PCT)),
        brake_event_count=brake_events,
    )
