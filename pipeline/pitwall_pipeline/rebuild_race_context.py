"""Database-only rebuild of the PostgreSQL race-context tables (`stints`,
`pit_stops`) from the local FastF1 cache, for every session already present
in `data/processed/`.

Why this exists: the `pitwall` database was lost with its Docker volume. Its
two tables cannot be rebuilt from Parquet -- `laps.parquet` has no FastF1
`Stint`/`TyreLife`/`PitInTime`/`PitOutTime` columns -- but they can be from
the FastF1 timing pickles every processed session still has in the cache.
`ingest_session()` is NOT usable for this: it rewrites all five Parquet files
before touching PostgreSQL (`ingest.py`) and swallows PostgreSQL errors as
warnings. This module never writes Parquet, and fails loudly on any database
error.

What it reuses, unchanged:
  - `normalize_stints()` and the H1 red-flag pit-stop glue
    (`FastF1Provider._normalize_pit_stops()` -> `suspension_windows()` +
    `normalize_pit_stops()`), including the provider's warning when no
    status data exists;
  - the SQL statements in `postgres_writer.py` and the schema from
    `migrations/` (this module never creates or migrates anything).

What it adds:

  - **Copy-out cache access.** FastF1 is never pointed at the source cache.
    `fastf1.Cache.enable_cache(dir)` opens (or creates) `dir`'s
    `fastf1_http_cache.sqlite`, and FastF1's pickle layer rewrites a pickle
    whose version doesn't match, creates missing directories, and calls
    `exit()` when offline data is missing (fastf1/req.py, 3.8.3). So each
    session's small timing pickles are *copied* into a private, temporary
    work cache and FastF1 loads from there in offline mode. The source cache
    is only ever read by file copies; the source HTTP-cache SQLite is never
    opened. The work cache is deleted when the run ends.

  - **Lap-key reconciliation.** Without the Ergast results the production
    load path had, FastF1 keeps one phantom lap-1 row for each driver who
    did not start (19 such rows across the corpus: e.g. SAI 2020 Belgian GP,
    LEC 2023 Sao Paulo GP). Each such row would become a spurious one-lap
    stint. FastF1's (driver, lap_number) keys must equal the session's
    Parquet lap keys exactly, except for rows that are *provably* non-starter
    rows: lap 1, no lap time, no pit-in/pit-out time, and a driver with no
    laps at all in that session's Parquet. Anything else rejects the session
    -- rows are never dropped to make counts match.

  - **Atomic per-session replacement.** Each session's stints AND pit stops
    are deleted and re-inserted in one transaction: a failure in either
    table rolls back both. This also fixes `write_stints()`'s upsert-only
    behaviour (which would leave stale higher-numbered stints behind) for
    this tool -- `postgres_writer.py` itself is unchanged. Only the
    selected sessions' rows are ever touched; there is no table-wide delete.

  - **Validate everything before writing anything.** Every selected session
    is loaded and validated in memory first. A single rejected session, or
    a missed target count, aborts the run before any connection is opened.

Modes:
    --dry-run   load + normalize + validate + report. Never imports a
                connection, never writes outside the temporary work cache.
    --write     the same, then -- only if validation passed -- writes, after
                checking the target database's identity and schema. Requires
                --database-url and --confirm-database <name>, and the URL's
                database, the server's current_database() and the confirmed
                name must all agree.

Run as (NOT to be run without explicit approval -- see docs):
    python -m pitwall_pipeline.rebuild_race_context --dry-run \\
        --fastf1-cache-dir ../data/fastf1_cache --session-id 2024_monaco_grand_prix_race
    python -m pitwall_pipeline.rebuild_race_context --dry-run \\
        --fastf1-cache-dir ../data/fastf1_cache --all-seasons
    python -m pitwall_pipeline.rebuild_race_context --write --all-seasons \\
        --fastf1-cache-dir ../data/fastf1_cache \\
        --database-url postgresql://pitwall:pitwall@localhost:5432/pitwall \\
        --confirm-database pitwall

Session-type note: H1's suspension handling applies identically to every
session type (practice, qualifying, sprint qualifying, sprint, race) -- it
keys only on session/track status evidence. In practice and qualifying a
red flag sends the field back to the garage, so most H1-removed entries come
from those sessions (3,726 of 4,169). A car already in the garage when a red
flag comes out and leaving after the restart is kept as a genuine stop with
an unknown (null) duration, exactly as for a race.
"""

import argparse
import logging
import shutil
import sys
import tempfile
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import fastf1
import pandas as pd
import psycopg
from fastf1.events import Event
from psycopg.conninfo import conninfo_to_dict

from pitwall_pipeline.ingest import DEFAULT_PROCESSED_DIR
from pitwall_pipeline.migrate import MIGRATIONS_DIR
from pitwall_pipeline.models import PitStop, SessionType, Stint, make_session_id
from pitwall_pipeline.normalize import normalize_pit_stops, normalize_stints, suspension_windows
from pitwall_pipeline.postgres_writer import (
    _DELETE_SESSION_PIT_STOPS,
    _INSERT_PIT_STOP,
    _UPSERT_STINT,
)
from pitwall_pipeline.providers.fastf1_provider import FastF1Provider, _optional_status
from pitwall_pipeline.utils.ids import slugify

logger = logging.getLogger(__name__)

# --- Validation targets ------------------------------------------------------
#
# Established by the read-only recovery investigation (Dec 2026) against the
# real corpus: pre-H1 pit stops reproduce the lost database exactly
# (50,842 + the 2 known `2023_monza_race` test-fixture rows = 50,844), and
# stints reproduce its 54,148 exactly once the 19 non-starter rows are
# excluded. These are checked, never enforced: a mismatch fails the run.

EXPECTED_SESSIONS_BY_SEASON: dict[int, int] = {
    2020: 80, 2021: 109, 2022: 110, 2023: 110, 2024: 120, 2025: 120, 2026: 55,
}  # fmt: skip
EXPECTED_STINTS_BY_SEASON: dict[int, int] = {
    2020: 6728, 2021: 8398, 2022: 8102, 2023: 8071, 2024: 8904, 2025: 9495, 2026: 4450,
}  # fmt: skip
EXPECTED_PIT_STOPS_BY_SEASON: dict[int, int] = {  # H1-corrected
    2020: 5978, 2021: 7318, 2022: 7055, 2023: 6737, 2024: 7678, 2025: 8098, 2026: 3809,
}  # fmt: skip
EXPECTED_PRE_H1_PIT_STOPS_BY_SEASON: dict[int, int] = {
    2020: 6407, 2021: 7943, 2022: 7667, 2023: 7508, 2024: 8300, 2025: 8874, 2026: 4143,
}  # fmt: skip
EXPECTED_NON_STARTER_ROWS_BY_SEASON: dict[int, int] = {
    2020: 2, 2021: 2, 2022: 0, 2023: 2, 2024: 2, 2025: 3, 2026: 8,
}  # fmt: skip
EXPECTED_TOTALS: dict[str, int] = {
    "sessions": 704,
    "stints": 54_148,
    "pit_stops": 46_673,
    "pre_h1_pit_stops": 50_842,
    "non_starter_rows": 19,
    "zero_pit_stop_sessions": 6,
    "null_pit_stop_durations": 10_965,
    "sessions_without_status_data": 0,
}


@dataclass(frozen=True)
class Expectations:
    """Expected counts, per season (checked for each fully selected season)
    and overall (checked only when the whole inventory is selected). Keys
    are RebuildReport counter names."""

    by_season: Mapping[str, Mapping[int, int]]
    totals: Mapping[str, int]


DEFAULT_EXPECTATIONS = Expectations(
    by_season={
        "sessions": EXPECTED_SESSIONS_BY_SEASON,
        "stints": EXPECTED_STINTS_BY_SEASON,
        "pit_stops": EXPECTED_PIT_STOPS_BY_SEASON,
        "pre_h1_pit_stops": EXPECTED_PRE_H1_PIT_STOPS_BY_SEASON,
        "non_starter_rows": EXPECTED_NON_STARTER_ROWS_BY_SEASON,
    },
    totals=EXPECTED_TOTALS,
)

# --- FastF1 cache layout ------------------------------------------------------

# Cache session-directory names (after the `YYYY-MM-DD_` prefix) -> SessionType.
# 2023 called Sprint Qualifying "Sprint Shootout".
_CACHE_SESSION_NAMES: dict[str, SessionType] = {
    "Practice_1": SessionType.PRACTICE_1,
    "Practice_2": SessionType.PRACTICE_2,
    "Practice_3": SessionType.PRACTICE_3,
    "Qualifying": SessionType.QUALIFYING,
    "Sprint_Shootout": SessionType.SPRINT_QUALIFYING,
    "Sprint_Qualifying": SessionType.SPRINT_QUALIFYING,
    "Sprint": SessionType.SPRINT,
    "Race": SessionType.RACE,
}

# Everything Session.load(laps=True, telemetry=False, weather=False,
# messages=True) reads; the large car/position telemetry pickles are never
# copied. Same list as tests/test_pit_stops_real_data.py.
_TIMING_PICKLES: tuple[str, ...] = (
    "_extended_timing_data",
    "timing_app_data",
    "session_status_data",
    "track_status_data",
    "lap_count",
    "driver_info",
    "session_info",
    "race_control_messages",
)

_DATA_DIR = DEFAULT_PROCESSED_DIR.parent

# --- SQL (the inserts/deletes for pit stops are postgres_writer.py's own) -----

_DELETE_SESSION_STINTS = "DELETE FROM stints WHERE session_id = %(session_id)s"
_SELECT_CURRENT_DATABASE = "SELECT current_database()"
_SELECT_TABLE_COLUMNS = """
    SELECT table_name, column_name
    FROM information_schema.columns
    WHERE table_schema = current_schema() AND table_name IN ('stints', 'pit_stops')
"""
_SELECT_APPLIED_MIGRATIONS = "SELECT filename FROM schema_migrations"
_COUNT_STINTS_BY_SESSION = """
    SELECT session_id, count(*) FROM stints
    WHERE session_id = ANY(%(session_ids)s) GROUP BY session_id
"""
_COUNT_PIT_STOPS_BY_SESSION = """
    SELECT session_id, count(*) FROM pit_stops
    WHERE session_id = ANY(%(session_ids)s) GROUP BY session_id
"""
_EXPECTED_COLUMNS: dict[str, frozenset[str]] = {
    "stints": frozenset(Stint.model_fields),
    "pit_stops": frozenset(PitStop.model_fields),
}

LapKey = tuple[str, int]


# --- Errors -------------------------------------------------------------------


class InventoryError(RuntimeError):
    """`data/processed` does not look like the session inventory it should be."""


class SessionRejectedError(ValueError):
    """One session failed loading or validation; it must not be written."""


class SafetyError(RuntimeError):
    """A safety precondition (paths, offline mode, database identity) failed."""


# --- Session inventory ----------------------------------------------------------


@dataclass(frozen=True)
class RebuildTarget:
    """One already-processed session, identified from its own session.parquet."""

    season: int
    event_name: str
    round_number: int
    session_type: SessionType
    session_id: str
    processed_dir: Path


def discover_sessions(processed_dir: Path) -> list[RebuildTarget]:
    """Every `<season>/<event>/<session_type>/` directory under
    `processed_dir`, read-only. Each must hold a one-row session.parquet
    whose session_id matches both its directory path and the id recomputed
    from its own fields -- otherwise the inventory is not trustworthy and
    this raises rather than guessing."""
    if not processed_dir.is_dir():
        raise InventoryError(f"Processed directory {processed_dir} does not exist")
    targets: list[RebuildTarget] = []
    for season_dir in sorted(p for p in processed_dir.iterdir() if p.is_dir()):
        if not season_dir.name.isdigit():
            continue
        for event_dir in sorted(p for p in season_dir.iterdir() if p.is_dir()):
            for session_dir in sorted(p for p in event_dir.iterdir() if p.is_dir()):
                targets.append(_read_target(session_dir))
    session_ids = Counter(t.session_id for t in targets)
    duplicates = sorted(sid for sid, n in session_ids.items() if n > 1)
    if duplicates:
        raise InventoryError(f"Duplicate session_ids in {processed_dir}: {duplicates}")
    targets.sort(key=lambda t: (t.season, t.round_number, t.session_type.value))
    return targets


def _read_target(session_dir: Path) -> RebuildTarget:
    session_file = session_dir / "session.parquet"
    if not session_file.is_file() or not (session_dir / "laps.parquet").is_file():
        raise InventoryError(f"{session_dir} lacks session.parquet or laps.parquet")
    session_df = pd.read_parquet(session_file)
    if len(session_df) != 1:
        raise InventoryError(f"{session_file} has {len(session_df)} rows, expected 1")
    row = session_df.iloc[0]
    season = int(row["season"])
    event_name = str(row["event_name"])
    session_type = SessionType(str(row["session_type"]))
    session_id = make_session_id(season, event_name, session_type)
    path_id = f"{session_dir.parent.parent.name}_{session_dir.parent.name}_{session_dir.name}"
    if session_id != str(row["session_id"]) or session_id != path_id:
        raise InventoryError(
            f"{session_dir}: stored session_id {row['session_id']!r}, recomputed "
            f"{session_id!r} and directory-derived {path_id!r} must all agree"
        )
    return RebuildTarget(
        season=season,
        event_name=event_name,
        round_number=int(row["round_number"]),
        session_type=session_type,
        session_id=session_id,
        processed_dir=session_dir,
    )


def select_targets(
    targets: Sequence[RebuildTarget],
    *,
    seasons: Sequence[int] | None = None,
    session_id: str | None = None,
) -> list[RebuildTarget]:
    """All targets (no filter), the given seasons, or exactly one session."""
    selected = list(targets)
    if seasons:
        unknown = sorted(set(seasons) - {t.season for t in targets})
        if unknown:
            raise InventoryError(f"No processed sessions for season(s) {unknown}")
        selected = [t for t in selected if t.season in set(seasons)]
    if session_id is not None:
        selected = [t for t in selected if t.session_id == session_id]
        if not selected:
            raise InventoryError(f"No processed session with session_id {session_id!r}")
    return selected


# --- Lap-key reconciliation -------------------------------------------------------


def read_parquet_lap_keys(processed_session_dir: Path) -> set[LapKey]:
    laps = pd.read_parquet(
        processed_session_dir / "laps.parquet", columns=["driver_id", "lap_number"]
    )
    keys = [(str(d), int(n)) for d, n in zip(laps["driver_id"], laps["lap_number"], strict=True)]
    if len(keys) != len(set(keys)):
        raise SessionRejectedError("laps.parquet has duplicate (driver_id, lap_number) keys")
    return set(keys)


def _is_missing(value: Any) -> bool:
    return value is None or bool(pd.isna(value))


def reconcile_lap_keys(
    ff1_laps: pd.DataFrame, parquet_keys: set[LapKey]
) -> tuple[pd.DataFrame, list[LapKey]]:
    """Return (FastF1 laps restricted to the Parquet lap keys, the non-starter
    keys removed). Raises SessionRejectedError for any other difference.

    The only FastF1 rows allowed to be absent from Parquet are non-starter
    rows: lap 1, no LapTime, no PitInTime, no PitOutTime, for a driver with
    no laps at all in Parquet (verified against the real corpus: each such
    driver is classified "W"/did not start)."""
    for column in ("Driver", "LapNumber", "LapTime", "PitInTime", "PitOutTime"):
        if column not in ff1_laps.columns:
            raise SessionRejectedError(f"FastF1 laps lack the {column!r} column")
    if ff1_laps["LapNumber"].isna().any():
        raise SessionRejectedError("FastF1 laps contain rows with no LapNumber")

    ff1_keys = [
        (str(d), int(n)) for d, n in zip(ff1_laps["Driver"], ff1_laps["LapNumber"], strict=True)
    ]
    duplicated = sorted(k for k, n in Counter(ff1_keys).items() if n > 1)
    if duplicated:
        raise SessionRejectedError(f"FastF1 laps have duplicate keys: {duplicated[:5]}")

    missing = sorted(parquet_keys - set(ff1_keys))
    if missing:
        raise SessionRejectedError(
            f"{len(missing)} Parquet lap key(s) absent from FastF1 laps: {missing[:5]}"
        )

    parquet_drivers = {driver for driver, _ in parquet_keys}
    keep: list[bool] = []
    non_starters: list[LapKey] = []
    unexplained: list[LapKey] = []
    for key, (_, row) in zip(ff1_keys, ff1_laps.iterrows(), strict=True):
        if key in parquet_keys:
            keep.append(True)
            continue
        keep.append(False)
        driver, lap_number = key
        if (
            lap_number == 1
            and driver not in parquet_drivers
            and _is_missing(row["LapTime"])
            and _is_missing(row["PitInTime"])
            and _is_missing(row["PitOutTime"])
        ):
            non_starters.append(key)
        else:
            unexplained.append(key)
    if unexplained:
        raise SessionRejectedError(
            f"{len(unexplained)} FastF1 lap key(s) absent from Parquet that are not "
            f"non-starter lap-1 rows: {unexplained[:5]}"
        )
    return ff1_laps[keep], non_starters


# --- Per-session computation ---------------------------------------------------------


class _SessionWithLaps:
    """A FastF1 session whose `.laps` is replaced (by the reconciled laps)
    while every other attribute -- notably `session_status`/`track_status`,
    including FastF1's DataNotLoadedError when absent -- passes through, so
    the provider's own H1 glue runs unchanged on the reconciled laps."""

    def __init__(self, session: Any, laps: pd.DataFrame) -> None:
        self._session = session
        self.laps = laps

    def __getattr__(self, name: str) -> Any:
        return getattr(self._session, name)


@dataclass(frozen=True)
class SessionResult:
    target: RebuildTarget
    stints: list[Stint]
    pit_stops: list[PitStop]
    pre_h1_pit_stop_count: int
    non_starter_keys: list[LapKey]
    status_data_available: bool


def compute_session(target: RebuildTarget, ff1_session: Any) -> SessionResult:
    """Reconcile lap keys, then build stints and H1-corrected pit stops in
    memory and check their invariants. Raises SessionRejectedError."""
    parquet_keys = read_parquet_lap_keys(target.processed_dir)
    laps, non_starters = reconcile_lap_keys(ff1_session.laps, parquet_keys)
    view = _SessionWithLaps(ff1_session, laps)

    stints = normalize_stints(laps, session_id=target.session_id)
    pit_stops = FastF1Provider._normalize_pit_stops(view, session_id=target.session_id)
    pre_h1 = normalize_pit_stops(laps, session_id=target.session_id, suspensions=None)
    status_available = (
        suspension_windows(
            _optional_status(view, "session_status"), _optional_status(view, "track_status")
        )
        is not None
    )
    _check_invariants(stints, pit_stops)
    return SessionResult(
        target=target,
        stints=stints,
        pit_stops=pit_stops,
        pre_h1_pit_stop_count=len(pre_h1),
        non_starter_keys=non_starters,
        status_data_available=status_available,
    )


def _check_invariants(stints: list[Stint], pit_stops: list[PitStop]) -> None:
    stint_keys = Counter((s.driver_id, s.stint_number) for s in stints)
    if any(n > 1 for n in stint_keys.values()):
        raise SessionRejectedError("duplicate (driver_id, stint_number) in computed stints")
    bad_ranges = [s for s in stints if s.start_lap > s.end_lap]
    if bad_ranges:
        raise SessionRejectedError(f"{len(bad_ranges)} stint(s) with start_lap > end_lap")
    stops_by_driver: dict[str, list[int]] = defaultdict(list)
    for stop in pit_stops:
        stops_by_driver[stop.driver_id].append(stop.stop_number)
    for driver, numbers in stops_by_driver.items():
        if sorted(numbers) != list(range(1, len(numbers) + 1)):
            raise SessionRejectedError(f"{driver}'s stop numbers are not 1..n: {sorted(numbers)}")


# --- Offline, copy-out FastF1 loading -----------------------------------------------------


class SessionLoader(Protocol):
    def load(self, target: RebuildTarget) -> Any: ...


def _is_within(path: Path, root: Path) -> bool:
    path, root = path.resolve(), root.resolve()
    return path == root or path.is_relative_to(root)


def find_cache_session_dir(source_cache_dir: Path, target: RebuildTarget) -> Path:
    """The one `<season>/<date>_<Event>/<date>_<Session>` directory for
    `target`. Directory names only -- nothing inside is opened."""
    season_dir = source_cache_dir / str(target.season)
    event_slug = slugify(target.event_name)
    matches = []
    if season_dir.is_dir():
        for event_dir in season_dir.iterdir():
            if not event_dir.is_dir() or slugify(event_dir.name[11:]) != event_slug:
                continue
            for session_dir in event_dir.iterdir():
                if _CACHE_SESSION_NAMES.get(session_dir.name[11:]) is target.session_type:
                    matches.append(session_dir)
    if len(matches) != 1:
        raise SessionRejectedError(
            f"expected exactly one cached FastF1 session directory, found {len(matches)}: "
            f"{sorted(str(m) for m in matches)}"
        )
    return matches[0]


def _offline_event(season: int, event_dir_name: str, session_dir_name: str) -> tuple[Any, str]:
    """A FastF1 Event built from the cache directory names (as in
    tests/test_pit_stops_real_data.py) so no schedule lookup -- and so no
    HTTP-cache access -- is needed. FastF1 derives the cache path from the
    event name and session date, which those names encode exactly."""
    event_date, event_name = event_dir_name.split("_", 1)
    session_date, session_name = session_dir_name.split("_", 1)
    session_name = session_name.replace("_", " ")
    fields: dict[str, Any] = {
        "RoundNumber": 1,
        "Country": "",
        "Location": "",
        "OfficialEventName": event_name.replace("_", " "),
        "EventDate": pd.Timestamp(event_date),
        "EventName": event_name.replace("_", " "),
        "EventFormat": "conventional",
        "F1ApiSupport": True,
    }
    for slot in range(1, 6):
        fields[f"Session{slot}"] = None
        fields[f"Session{slot}Date"] = pd.NaT
        fields[f"Session{slot}DateUtc"] = pd.NaT
    fields["Session5"] = session_name
    fields["Session5Date"] = pd.Timestamp(f"{session_date} 12:00")
    fields["Session5DateUtc"] = pd.Timestamp(f"{session_date} 12:00")
    return Event(pd.Series(fields), year=season), session_name


def _assert_offline_mode() -> None:
    cached_session = getattr(fastf1.Cache, "_requests_session_cached", None)
    settings = getattr(cached_session, "settings", None)
    if getattr(settings, "only_if_cached", None) is not True:
        raise SafetyError("FastF1 offline mode is not active; refusing to load anything")


class OfflineCacheCopyLoader:
    """Loads sessions from private copies of their timing pickles, offline.

    Use as a context manager. On entry: validates paths, creates a fresh
    temporary work cache (never inside data/ or the source cache), points
    FastF1 at it and enables offline mode. Each `load()` copies one session's
    timing pickles in, loads it, and removes the copies. On exit the whole
    work cache (including the HTTP-cache SQLite FastF1 creates there) is
    deleted. The source directory is never created, written, or handed to
    FastF1."""

    def __init__(self, source_cache_dir: Path, *, work_parent: Path | None = None) -> None:
        self._source = source_cache_dir
        self._work_parent = work_parent
        self._work_dir: Path | None = None

    @property
    def work_dir(self) -> Path:
        if self._work_dir is None:
            raise SafetyError("loader used outside its context manager")
        return self._work_dir

    def __enter__(self) -> "OfflineCacheCopyLoader":
        if not self._source.is_dir():
            raise SafetyError(f"FastF1 cache directory {self._source} does not exist")
        parent = (self._work_parent or Path(tempfile.gettempdir())).resolve()
        for forbidden in (self._source, _DATA_DIR):
            if _is_within(parent, forbidden):
                raise SafetyError(f"work directory parent {parent} must be outside {forbidden}")
        self._work_dir = Path(tempfile.mkdtemp(prefix="pitwall-rebuild-", dir=parent))
        try:
            fastf1.Cache.enable_cache(str(self._work_dir))
            # Must follow enable_cache(), which rebuilds the requests session.
            fastf1.Cache.offline_mode(True)
            _assert_offline_mode()
        except BaseException:
            self.__exit__()
            raise
        logger.info("FastF1 offline work cache: %s (source %s, read by copy only)",
                    self._work_dir, self._source)  # fmt: skip
        return self

    def __exit__(self, *exc_info: object) -> None:
        if self._work_dir is not None:
            shutil.rmtree(self._work_dir, ignore_errors=True)
            self._work_dir = None

    def load(self, target: RebuildTarget) -> Any:
        _assert_offline_mode()
        source_session = find_cache_session_dir(self._source, target)
        relative = source_session.relative_to(self._source)
        work_session = self.work_dir / relative
        work_session.mkdir(parents=True)
        try:
            for name in _TIMING_PICKLES:
                source_file = source_session / f"{name}.ff1pkl"
                if source_file.is_file():
                    shutil.copy2(source_file, work_session / source_file.name)
            event, session_name = _offline_event(
                target.season, source_session.parent.name, source_session.name
            )
            session = fastf1.core.Session(event, session_name, f1_api_support=True)
            try:
                session.load(laps=True, telemetry=False, weather=False, messages=True)
            except SystemExit as exc:
                # FastF1 calls exit() when offline data is missing or stale.
                raise SessionRejectedError(f"FastF1 could not load offline data ({exc})") from exc
            return session
        finally:
            shutil.rmtree(self.work_dir / relative.parts[0], ignore_errors=True)


# --- Running and reporting --------------------------------------------------------------


@dataclass(frozen=True)
class Check:
    name: str
    expected: int
    actual: int

    @property
    def ok(self) -> bool:
        return self.expected == self.actual


@dataclass
class RebuildReport:
    results: list[SessionResult] = field(default_factory=list)
    rejected: list[tuple[str, str]] = field(default_factory=list)
    checks: list[Check] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.rejected and all(check.ok for check in self.checks)

    def by_season(self) -> dict[int, Counter[str]]:
        seasons: dict[int, Counter[str]] = defaultdict(Counter)
        for r in self.results:
            c = seasons[r.target.season]
            c["sessions"] += 1
            c["stints"] += len(r.stints)
            c["pit_stops"] += len(r.pit_stops)
            c["pre_h1_pit_stops"] += r.pre_h1_pit_stop_count
            c["non_starter_rows"] += len(r.non_starter_keys)
            c["zero_pit_stop_sessions"] += int(not r.pit_stops)
            c["null_pit_stop_durations"] += sum(
                p.pit_lane_time_seconds is None for p in r.pit_stops
            )
            c["null_tyre_life_at_start"] += sum(s.tyre_life_at_start is None for s in r.stints)
            c["sessions_without_status_data"] += int(not r.status_data_available)
        return dict(sorted(seasons.items()))

    def totals(self) -> Counter[str]:
        total: Counter[str] = Counter()
        for counts in self.by_season().values():
            total.update(counts)
        return total


def compute_all(targets: Sequence[RebuildTarget], loader: SessionLoader) -> RebuildReport:
    """Load and validate every target in memory. A failure rejects that
    session (recorded with its reason) and never counts as a success."""
    report = RebuildReport()
    for i, target in enumerate(targets, start=1):
        try:
            result = compute_session(target, loader.load(target))
        except Exception as exc:  # noqa: BLE001 -- recorded as a rejection, never hidden
            reason = f"{type(exc).__name__}: {exc}"
            report.rejected.append((target.session_id, reason))
            logger.error("[%d/%d] REJECTED %s: %s", i, len(targets), target.session_id, reason)
            continue
        report.results.append(result)
        logger.info(
            "[%d/%d] %s: %d stints, %d pit stops (pre-H1 %d), %d non-starter row(s)",
            i, len(targets), target.session_id, len(result.stints), len(result.pit_stops),
            result.pre_h1_pit_stop_count, len(result.non_starter_keys),
        )  # fmt: skip
    return report


def add_target_checks(
    report: RebuildReport,
    all_targets: Sequence[RebuildTarget],
    selected: Sequence[RebuildTarget],
    expectations: Expectations = DEFAULT_EXPECTATIONS,
) -> None:
    """Attach the expected-count checks that apply to this selection: per
    season for every season selected in full, overall only when the whole
    inventory is selected. A single-session run gets no count checks. A
    season with no expectation recorded fails its checks (expected -1)
    rather than being skipped."""
    selected_ids = {t.session_id for t in selected}
    by_season = report.by_season()
    for season in sorted({t.season for t in selected}):
        season_ids = {t.session_id for t in all_targets if t.season == season}
        if not season_ids <= selected_ids:
            continue
        actual = by_season.get(season, Counter())
        for name, expected in expectations.by_season.items():
            report.checks.append(Check(f"{season} {name}", expected.get(season, -1), actual[name]))
    if {t.session_id for t in all_targets} <= selected_ids:
        total = report.totals()
        for name, expected_total in expectations.totals.items():
            report.checks.append(Check(f"total {name}", expected_total, total[name]))


def format_report(report: RebuildReport) -> str:
    columns = ("sessions", "stints", "pit_stops", "pre_h1_pit_stops", "non_starter_rows",
               "zero_pit_stop_sessions", "null_pit_stop_durations", "null_tyre_life_at_start",
               "sessions_without_status_data")  # fmt: skip
    lines = ["season  " + "  ".join(columns)]
    for season, counts in report.by_season().items():
        lines.append(f"{season:<6}  " + "  ".join(f"{counts[c]:>{len(c)}}" for c in columns))
    total = report.totals()
    lines.append("total   " + "  ".join(f"{total[c]:>{len(c)}}" for c in columns))
    lines.append(f"sessions processed: {len(report.results)}, rejected: {len(report.rejected)}")
    for session_id, reason in report.rejected:
        lines.append(f"  REJECTED {session_id}: {reason}")
    for check in report.checks:
        status = "ok  " if check.ok else "FAIL"
        lines.append(f"  [{status}] {check.name}: expected {check.expected}, got {check.actual}")
    if not report.checks:
        lines.append("  (no expected-count checks apply to this selection)")
    lines.append(f"VERDICT: {'PASS' if report.passed else 'FAIL'}")
    return "\n".join(lines)


# --- Database writes (write mode only) ------------------------------------------------------


def verify_database_identity(conn: psycopg.Connection[Any], confirm_database: str) -> None:
    """Refuse to write unless the connected database is the confirmed one
    and already has exactly the migrated race-context schema. Read-only."""
    with conn.cursor() as cur:
        cur.execute(_SELECT_CURRENT_DATABASE)
        row = cur.fetchone()
        current = None if row is None else row[0]
        if current != confirm_database:
            raise SafetyError(
                f"connected to database {current!r}, but --confirm-database is "
                f"{confirm_database!r}; refusing to write"
            )
        cur.execute(_SELECT_TABLE_COLUMNS)
        columns: dict[str, set[str]] = defaultdict(set)
        for table, column in cur.fetchall():
            columns[str(table)].add(str(column))
        for table, expected in _EXPECTED_COLUMNS.items():
            if columns.get(table) != set(expected):
                raise SafetyError(
                    f"table {table!r} has columns {sorted(columns.get(table, set()))}, "
                    f"expected {sorted(expected)}; run migrations first (not done by this tool)"
                )
        cur.execute(_SELECT_APPLIED_MIGRATIONS)
        applied = {str(r[0]) for r in cur.fetchall()}
    required = {p.name for p in MIGRATIONS_DIR.glob("*.sql")}
    if not required <= applied:
        raise SafetyError(f"migrations not applied: {sorted(required - applied)}")


def replace_session_rows(conn: psycopg.Connection[Any], result: SessionResult) -> None:
    """Replace one session's stints and pit stops in ONE transaction:
    delete both tables' rows for this session_id, insert the new ones. Any
    error rolls back both tables and propagates -- never swallowed. Only
    this session's rows are touched."""
    session_id = result.target.session_id
    row_session_ids = {s.session_id for s in result.stints} | {
        p.session_id for p in result.pit_stops
    }
    foreign = row_session_ids - {session_id}
    if foreign:
        raise ValueError(f"rows for other sessions in {session_id}'s result: {sorted(foreign)}")
    if not conn.autocommit:
        raise SafetyError("connection must be in autocommit mode so transaction() is the boundary")
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(_DELETE_SESSION_STINTS, {"session_id": session_id})
        for stint in result.stints:
            cur.execute(_UPSERT_STINT, stint.model_dump())
        cur.execute(_DELETE_SESSION_PIT_STOPS, {"session_id": session_id})
        for pit_stop in result.pit_stops:
            cur.execute(_INSERT_PIT_STOP, pit_stop.model_dump())


def verify_written_counts(conn: psycopg.Connection[Any], results: Sequence[SessionResult]) -> None:
    """Read back per-session row counts and compare with what was written."""
    session_ids = [r.target.session_id for r in results]
    with conn.cursor() as cur:
        cur.execute(_COUNT_STINTS_BY_SESSION, {"session_ids": session_ids})
        stints = {str(sid): int(n) for sid, n in cur.fetchall()}
        cur.execute(_COUNT_PIT_STOPS_BY_SESSION, {"session_ids": session_ids})
        pit_stops = {str(sid): int(n) for sid, n in cur.fetchall()}
    mismatches = [
        r.target.session_id
        for r in results
        if stints.get(r.target.session_id, 0) != len(r.stints)
        or pit_stops.get(r.target.session_id, 0) != len(r.pit_stops)
    ]
    if mismatches:
        raise SafetyError(
            f"read-back counts differ for {len(mismatches)} session(s): {mismatches[:5]}"
        )


def write_all(conn: psycopg.Connection[Any], results: Sequence[SessionResult]) -> None:
    """Write every session (each atomically), stopping at the first error.
    Sessions committed before a failure stay committed and are simply
    replaced again on a retry."""
    for i, result in enumerate(results, start=1):
        try:
            replace_session_rows(conn, result)
        except Exception:
            logger.error(
                "Write FAILED for %s after %d of %d session(s) committed; this session was "
                "rolled back. Re-running is safe (per-session replacement).",
                result.target.session_id, i - 1, len(results),
            )  # fmt: skip
            raise
    verify_written_counts(conn, results)


@contextmanager
def _connect(database_url: str) -> Iterator[psycopg.Connection[Any]]:
    with psycopg.connect(database_url, autocommit=True) as conn:
        yield conn


# --- CLI ----------------------------------------------------------------------------


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Rebuild PostgreSQL stints/pit_stops from the FastF1 cache, never "
        "touching Parquet. Validates everything in memory before any write."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="Validate and report; no database.")
    mode.add_argument("--write", action="store_true", help="Validate, then write.")
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--all-seasons", action="store_true")
    scope.add_argument("--season", type=int, action="append", dest="seasons")
    scope.add_argument("--session-id")
    parser.add_argument(
        "--fastf1-cache-dir",
        type=Path,
        required=True,
        help="Source FastF1 cache. Only read, by copying timing pickles; never given to FastF1.",
    )
    parser.add_argument("--processed-dir", type=Path, default=DEFAULT_PROCESSED_DIR)
    parser.add_argument(
        "--work-dir-parent",
        type=Path,
        default=None,
        help="Where the temporary offline work cache is created (default: system temp).",
    )
    parser.add_argument("--database-url", help="Write mode only: target database URL.")
    parser.add_argument(
        "--confirm-database", help="Write mode only: the target database's name, typed out."
    )
    args = parser.parse_args(argv)
    if args.write and not (args.database_url and args.confirm_database):
        parser.error("--write requires both --database-url and --confirm-database")
    if args.dry_run and (args.database_url or args.confirm_database):
        parser.error("--dry-run never connects; do not pass --database-url/--confirm-database")
    if args.write:
        url_database = conninfo_to_dict(args.database_url).get("dbname")
        if url_database != args.confirm_database:
            parser.error(
                f"--database-url names database {url_database!r} but --confirm-database "
                f"is {args.confirm_database!r}"
            )
    return args


def run(
    argv: list[str] | None = None,
    *,
    loader: SessionLoader | None = None,
    expectations: Expectations = DEFAULT_EXPECTATIONS,
) -> int:
    """CLI body. Returns the process exit code (0 only on a full PASS).
    `loader`/`expectations` are injectable for tests; by default the offline
    copy-out loader and the investigation's validation targets."""
    args = _parse_args(argv)
    all_targets = discover_sessions(args.processed_dir)
    selected = select_targets(
        all_targets,
        seasons=None if args.all_seasons else args.seasons,
        session_id=args.session_id,
    )
    mode = "DRY RUN" if args.dry_run else "WRITE"
    logger.info("%s: %d of %d processed session(s) selected", mode, len(selected), len(all_targets))

    if loader is None:
        with OfflineCacheCopyLoader(args.fastf1_cache_dir, work_parent=args.work_dir_parent) as ldr:
            report = compute_all(selected, ldr)
    else:
        report = compute_all(selected, loader)
    add_target_checks(report, all_targets, selected, expectations)
    print(format_report(report))

    if not report.passed:
        logger.error("Validation FAILED%s.", "" if args.dry_run else "; nothing was written")
        return 1
    if args.dry_run:
        logger.info("Dry run complete: no database connection was opened, nothing was written.")
        return 0

    with _connect(args.database_url) as conn:
        verify_database_identity(conn, args.confirm_database)
        write_all(conn, report.results)
    logger.info("Wrote %d session(s) to %r and verified read-back counts.",
                len(report.results), args.confirm_database)  # fmt: skip
    return 0


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("fastf1").setLevel(logging.WARNING)
    sys.exit(run(argv))


if __name__ == "__main__":
    main()
