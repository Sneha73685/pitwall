"""TelemetryRepository interface.

See docs/adr/0006-telemetry-repository-abstraction.md and docs/api-model.md.
Shaped around the API's actual read patterns, not a generic CRUD interface --
ParquetRepository is the sole V1 implementation, but nothing here may
reference Parquet, pandas, or a file path.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass

import numpy as np
import numpy.typing as npt

from app.models import Driver, Lap, Session, TelemetrySample, TrackPoint


@dataclass(frozen=True)
class LapTelemetryColumns:
    """One driver's one lap's telemetry as parallel numeric arrays: exactly
    the rows `get_telemetry` returns, in the same order, but without a
    `TelemetrySample` model per row. For bulk numeric work (session
    analytics) over thousands of laps, where building ~1M models per
    request cost seconds. Only the channels that work needs are included.
    """

    distance_m: npt.NDArray[np.float64]
    time_seconds: npt.NDArray[np.float64]
    throttle_pct: npt.NDArray[np.float64]
    brake_active: npt.NDArray[np.bool_]

    def __len__(self) -> int:
        return len(self.distance_m)


class TelemetryRepository(ABC):
    """Reads ingested session data for the API to serve."""

    @abstractmethod
    def list_sessions(self) -> list[Session]:
        """Return every ingested session in the cache."""
        raise NotImplementedError

    @abstractmethod
    def get_session(self, session_id: str) -> Session | None:
        """Return one session by ID, or None if it doesn't exist."""
        raise NotImplementedError

    @abstractmethod
    def list_drivers(self, session_id: str) -> list[Driver]:
        """Return every driver who competed in one session."""
        raise NotImplementedError

    @abstractmethod
    def list_laps(self, session_id: str, driver_id: str | None = None) -> list[Lap]:
        """Return laps for one session, optionally filtered to one driver."""
        raise NotImplementedError

    @abstractmethod
    def get_telemetry(
        self, session_id: str, driver_id: str, lap_number: int
    ) -> list[TelemetrySample]:
        """Return one driver's one lap's telemetry samples, ordered by distance."""
        raise NotImplementedError

    @abstractmethod
    def get_lap_telemetry_columns(
        self, session_id: str, driver_id: str, lap_number: int
    ) -> LapTelemetryColumns | None:
        """The same rows as `get_telemetry`, in the same order, as numeric
        columns (see `LapTelemetryColumns`). `None` where `get_telemetry`
        would return `[]` (unknown session, or no samples for that lap)."""
        raise NotImplementedError

    @abstractmethod
    def list_track_points(self, session_id: str) -> list[TrackPoint]:
        """Return one session's track geometry, ordered by distance."""
        raise NotImplementedError

    @abstractmethod
    def has_telemetry(self, session_id: str) -> bool:
        """Whether this session has any telemetry samples at all (M12
        Phase 4). Added because no existing method answers this cheaply --
        `get_telemetry` requires a specific driver/lap and reads the full
        matching rows; this needs only a row-count check, and a real
        consumer (`Session.has_telemetry`, docs/m12-design-review.md
        §19.2's 2018 finding) forces it, per ADR-0006's "grows when a real
        consumer forces it" principle. `False` for an unknown session_id,
        matching `list_laps`/`list_track_points`'s existing "unknown ->
        empty/false, not an exception" convention.
        """
        raise NotImplementedError
