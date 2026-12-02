"""ParquetRepository: the sole V1 TelemetryRepository implementation.

Reads the Parquet cache written by the pipeline (docs/data-model.md,
pipeline/pitwall_pipeline/cache_writer.py). This is the only module allowed
to know the on-disk cache layout -- routes only ever see the interface in
base.py. See docs/api-model.md for the session-lookup and data-directory
resolution design.
"""

import threading
from collections import OrderedDict
from collections.abc import Callable, Hashable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

import numpy as np
import numpy.typing as npt
import pandas as pd

# pyarrow ships no type stubs/py.typed marker (unlike pandas, covered by the
# pandas-stubs dev dependency) -- used only for Parquet metadata (row counts,
# schemas) and to release Arrow's allocator memory after a telemetry load,
# not for any typed data manipulation.
import pyarrow as pa  # type: ignore[import-untyped]
import pyarrow.parquet as pq  # type: ignore[import-untyped]

from app.models import Driver, Lap, Session, SessionType, TelemetrySample, TrackPoint
from app.repositories.base import LapTelemetryColumns, TelemetryRepository
from app.utils.ids import make_event_id

_SessionIndex = Mapping[str, tuple[Path, Session]]

# One file's identity for change detection: (inode, mtime_ns, ctime_ns, size).
_FileStamp = tuple[int, int, int, int]
# Per indexed session: (session.parquet path, its stamp, telemetry.parquet's stamp or None).
_CacheFingerprint = tuple[tuple[str, _FileStamp, _FileStamp | None], ...]


def _file_stamp(path: Path) -> _FileStamp | None:
    """A file's identity for change detection, or None if it doesn't exist.

    - mtime and size: change on ingestion's in-place rewrites;
    - inode: changes when a file or directory is swapped in by rename (the
      M38 backfill), even if mtime and size were copied;
    - ctime: changes on any write or metadata change and, unlike mtime,
      can't be set back by tools (`cp -p`, `touch -r`, `os.utime`), so a
      same-size rewrite with a restored mtime is still detected."""
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return (stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)


def _cache_fingerprint(base_dir: Path) -> _CacheFingerprint:
    """What the session index depends on, without reading any file: every
    `session.parquet` (same glob as `_iter_session_dirs`) and, per session,
    `telemetry.parquet` (it decides `has_telemetry`), each by its
    `_file_stamp`. ~6 ms for 704 sessions, against ~340 ms to rebuild the
    index."""
    entries = []
    for session_file in sorted(base_dir.glob("*/*/*/session.parquet")):
        stamp = _file_stamp(session_file)
        if stamp is None:  # removed since the glob listed it
            continue
        telemetry_stamp = _file_stamp(session_file.parent / "telemetry.parquet")
        entries.append((str(session_file), stamp, telemetry_stamp))
    return tuple(entries)


@dataclass(frozen=True)
class _IndexSnapshot:
    fingerprint: _CacheFingerprint
    sessions: _SessionIndex


class _SharedSessionIndex:
    """One processed-data directory's session index, shared by every
    request (`ParquetRepository` instances are still created per request).

    - Fresh: every `current()` call first re-checks the cache fingerprint,
      so a session added, removed or rewritten by ingestion is picked up by
      the very next request, as before this was shared.
    - Built once: concurrent callers that find it missing or out of date
      wait on one lock while a single thread rebuilds, then all reuse that
      result (re-checked inside the lock).
    - Immutable: a snapshot is a read-only mapping of frozen `Session`
      models, replaced wholesale on rebuild, never edited, so a request
      holding one is unaffected by a rebuild for a later request.
    """

    def __init__(self, base_dir: Path) -> None:
        self._base_dir = base_dir
        self._lock = threading.Lock()
        self._snapshot: _IndexSnapshot | None = None

    def current(self, build: Callable[[], Iterable[tuple[Path, Session]]]) -> _SessionIndex:
        snapshot = self._snapshot
        if snapshot is not None and snapshot.fingerprint == _cache_fingerprint(self._base_dir):
            return snapshot.sessions
        with self._lock:
            # Re-check with a fingerprint taken now: another thread may have
            # rebuilt while this one waited for the lock.
            fingerprint = _cache_fingerprint(self._base_dir)
            snapshot = self._snapshot
            if snapshot is not None and snapshot.fingerprint == fingerprint:
                return snapshot.sessions
            # Taken before the build: anything written during the build
            # changes the fingerprint, so the next request rebuilds again.
            sessions = MappingProxyType(
                {session.session_id: (session_dir, session) for session_dir, session in build()}
            )
            self._snapshot = _IndexSnapshot(fingerprint=fingerprint, sessions=sessions)
            return sessions

    def invalidate(self) -> None:
        with self._lock:
            self._snapshot = None


_shared_indexes: dict[Path, _SharedSessionIndex] = {}
_shared_indexes_lock = threading.Lock()


def _shared_index_for(base_dir: Path) -> _SharedSessionIndex:
    key = base_dir.resolve()
    with _shared_indexes_lock:
        if key not in _shared_indexes:
            _shared_indexes[key] = _SharedSessionIndex(key)
        return _shared_indexes[key]


def invalidate_session_indexes() -> None:
    """Drop every shared session index, so the next request rebuilds it.
    Never needed for correctness (each request re-checks for changes); for
    callers that want an explicit refresh, and for test isolation."""
    with _shared_indexes_lock:
        indexes = list(_shared_indexes.values())
    for index in indexes:
        index.invalidate()


def _distance_order(distance_m: npt.NDArray[np.float64]) -> npt.NDArray[np.intp]:
    """The row order `DataFrame.sort_values("distance_m")` produces, which
    `get_telemetry` uses: pandas' default (unstable) quicksort over the
    non-NaN values, NaN rows last in their original order (pandas'
    `nargsort`). Reproduced exactly so `get_lap_telemetry_columns` returns
    rows in the same order even where distances tie."""
    is_nan = np.isnan(distance_m)
    if not is_nan.any():
        return np.argsort(distance_m, kind="quicksort")
    valid = np.flatnonzero(~is_nan)
    return np.concatenate(
        [valid[np.argsort(distance_m[valid], kind="quicksort")], np.flatnonzero(is_nan)]
    )


# `DataFrameGroupBy.indices` (pandas-stubs 2.3.3.260113) types its values as
# `Index | np_ndarray_int64 | list[int]` -- a union covering pandas' several
# possible internal representations, not a single concrete type. Normalizing
# every value to a plain int64 ndarray via np.asarray() at build time (once,
# not per lookup -- see _telemetry_positions) collapses that union into one
# concrete type this module owns, instead of importing pandas-stubs' private
# _typing aliases or weakening this file's mypy --strict typing with Any.
_TelemetryPositions = dict[Hashable, npt.NDArray[np.int64]]


def _group_telemetry_by_driver_lap(df: pd.DataFrame) -> _TelemetryPositions:
    """(driver_id, lap_number) -> row positions into `df`, via one groupby
    pass over the already-cached, unfiltered telemetry frame. A plain
    module-level function -- like every other row/frame helper in this
    file (`_telemetry_row_count`, `_driver_from_row`, etc.) -- rather than
    inlined into `ParquetRepository._telemetry_positions`, specifically so
    it can be spied on directly in tests (`patch.object(parquet_repository,
    "_group_telemetry_by_driver_lap", wraps=...)`), the same way
    `pd.read_parquet` is spied on for M18's read-count tests. Patching
    `pd.DataFrame.groupby` itself doesn't work for this: `unittest.mock`
    replaces the class attribute with a plain `MagicMock`, which isn't a
    descriptor, so `df.groupby(...)` stops auto-binding `self` to `df` and
    the call fails with "You have to supply one of 'by' and 'level'"
    (verified during M19 implementation, docs/m19-design-review.md §12).
    `sort=False`: this function only ever looks up by exact key, never
    iterates groups in key order, so sorting group keys buys nothing.
    """
    return {
        key: np.asarray(positions, dtype=np.int64)
        for key, positions in df.groupby(["driver_id", "lap_number"], sort=False).indices.items()
    }


# --- Shared, bounded telemetry cache -----------------------------------------

# What telemetry reads load: the lookup keys plus the channels a
# TelemetrySample carries. `session_id` (one repeated value) is never needed.
_TELEMETRY_COLUMNS = (
    "driver_id",
    "lap_number",
    "distance_m",
    "time_seconds",
    "speed_kph",
    "throttle_pct",
    "brake_active",
    "rpm",
    "gear",
    "drs_active",
    "x",
    "y",
    "z",
)

TELEMETRY_CACHE_MAX_BYTES = 512 * 1024 * 1024
"""Limit on the telemetry the cache *retains* between requests: ~4-5 of the
largest race sessions (~105 MB each) or ~9 typical ones. A session bigger
than the whole budget is still served, just not kept.

This is not a limit on total process memory. On top of it the process also
holds: entries already evicted but still used by in-flight requests; up to
two files being decoded (each briefly ~2x its final size); per-request
copies and responses; and memory the allocators keep after freeing it. A
cold burst across six different race sessions measured ~1.2 GB RSS."""


@dataclass(frozen=True)
class _SessionTelemetry:
    """One session's telemetry as held in the shared cache. Read-only after
    construction: requests only take copies (`iloc`, fancy indexing) of
    `frame` and `columns`, never write to them."""

    stamp: _FileStamp
    frame: pd.DataFrame
    positions: _TelemetryPositions
    # The arrays `get_lap_telemetry_columns` slices, converted once here.
    columns: Mapping[str, npt.NDArray[Any]]
    nbytes: int


def _load_session_telemetry(path: Path, stamp: _FileStamp) -> _SessionTelemetry:
    """Read one telemetry.parquet: the same `pd.read_parquet` conversion as
    always (so every value, dtype and missing value is unchanged), limited to
    `_TELEMETRY_COLUMNS`, plus the (driver_id, lap_number) row index.

    No Parquet predicate pushdown: these files have one row group holding
    almost every row and no page index, so a filtered read still decodes
    the whole file (measured: same work, no memory saved)."""
    available = set(pq.read_schema(path).names)
    frame = pd.read_parquet(path, columns=[c for c in _TELEMETRY_COLUMNS if c in available])
    positions = _group_telemetry_by_driver_lap(frame)
    columns = {
        "distance_m": frame["distance_m"].to_numpy(dtype=np.float64),
        "time_seconds": frame["time_seconds"].to_numpy(dtype=np.float64),
        "throttle_pct": frame["throttle_pct"].to_numpy(dtype=np.float64),
        "brake_active": frame["brake_active"].to_numpy(dtype=np.bool_),
    }
    nbytes = int(frame.memory_usage(index=True, deep=False).sum())
    nbytes += sum(int(p.nbytes) for p in positions.values())
    # These are views of the frame's own arrays unless a dtype had to be
    # converted (then they are copies, and count separately).
    nbytes += sum(
        int(array.nbytes)
        for name, array in columns.items()
        if not np.may_share_memory(array, frame[name].to_numpy())
    )
    # Shared by every request from here on: make accidental writes fail
    # loudly. (Requests only ever take copies -- fancy indexing, iloc.)
    for array in (*columns.values(), *positions.values()):
        array.flags.writeable = False
    # Decoding briefly needs ~2x the result in Arrow buffers; hand that back
    # to the OS now rather than leaving it in the allocator's free lists.
    pa.default_memory_pool().release_unused()
    return _SessionTelemetry(
        stamp=stamp, frame=frame, positions=positions, columns=columns, nbytes=nbytes
    )


class _Loading:
    """One shared load of one version of a file: the first request to need
    it performs the load; others needing the same version wait for it and
    get its result, or its exception."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: _SessionTelemetry | None = None
        self.error: Exception | None = None


# Key of a shared load: (file, the stamp the requests observed, cache generation).
_LoadKey = tuple[Path, _FileStamp | None, int]


class _TelemetryCache:
    """Least-recently-used session telemetry, shared by all requests.

    - Bounded: entries are evicted, least recently used first, until the
      total is within `max_bytes`. Requests still using an evicted entry
      keep it alive until they finish, so memory can exceed the budget by
      what in-flight requests hold, never by retained entries.
    - One load per file version: concurrent requests that observed the same
      file stamp (and cache generation) share a single load, including its
      failure -- every one of them gets the same exception, rather than each
      retrying on its own.
    - Never stale: an entry is tied to its file's `_file_stamp`, re-checked
      on every lookup; a changed file is reloaded and a missing one is
      dropped. A load is inserted only if, under the lock, the file still
      has the stamp the load read and the cache hasn't been invalidated
      since the load started (`_generation`).
    - Few decodes at once: every physical read of a file -- first attempts
      and retries alike -- holds one of `max_concurrent_loads` slots, so a
      burst of requests can't multiply the ~2x transient decode memory.
    """

    def __init__(
        self,
        max_bytes: int,
        load: Callable[[Path, _FileStamp], _SessionTelemetry],
        max_concurrent_loads: int = 2,
        max_attempts: int = 3,
    ):
        self.max_bytes = max_bytes
        self._load = load
        self._load_slots = threading.BoundedSemaphore(max_concurrent_loads)
        self._max_attempts = max_attempts
        self._lock = threading.Lock()
        self._entries: OrderedDict[Path, _SessionTelemetry] = OrderedDict()
        self._loading: dict[_LoadKey, _Loading] = {}
        self._generation = 0
        self.total_bytes = 0
        self.hits = 0
        self.misses = 0
        self.evictions = 0

    def get(self, path: Path) -> _SessionTelemetry:
        stamp = _file_stamp(path)
        with self._lock:
            entry = self._entries.get(path)
            if entry is not None and stamp is not None and entry.stamp == stamp:
                self._entries.move_to_end(path)
                self.hits += 1
                return entry
            if entry is not None:  # the file changed or is gone
                self._remove(path)
            key = (path, stamp, self._generation)
            loading = self._loading.get(key)
            owner = loading is None
            if loading is None:
                loading = self._loading[key] = _Loading()
        if owner:
            self._run_load(key, loading)
        else:
            loading.done.wait()
        if loading.error is not None:
            raise loading.error
        if loading.result is None:  # the loading thread was interrupted (BaseException)
            raise RuntimeError(f"loading {path} was interrupted")
        return loading.result

    def _run_load(self, key: _LoadKey, loading: _Loading) -> None:
        """Perform a shared load and publish its outcome. Retries (when the
        file changes while being read) stay inside this one load, each read
        holding a decode slot; the last attempt's data is served even if the
        file changed again, but never cached."""
        path, stamp, generation = key
        try:
            for attempt in range(self._max_attempts):
                with self._load_slots:
                    loaded = self._load(path, stamp or (0, 0, 0, 0))
                current = _file_stamp(path)
                if current == loaded.stamp or attempt == self._max_attempts - 1:
                    loading.result = loaded
                    break
                # Rewritten while being read: read the new version instead.
                stamp = current
        except Exception as exc:  # shared with every waiter
            loading.error = exc
        finally:
            with self._lock:
                del self._loading[key]
                result = loading.result
                if (
                    result is not None
                    and generation == self._generation
                    and _file_stamp(path) == result.stamp
                ):
                    self.misses += 1
                    self._store(path, result)
            loading.done.set()  # always, so waiters are released

    def _store(self, path: Path, entry: _SessionTelemetry) -> None:
        if path in self._entries:
            self._remove(path)
        if entry.nbytes > self.max_bytes:
            return  # served to this request, but never worth evicting everything for
        self._entries[path] = entry
        self.total_bytes += entry.nbytes
        while self.total_bytes > self.max_bytes:
            oldest = next(iter(self._entries))
            self._remove(oldest)
            self.evictions += 1

    def _remove(self, path: Path) -> None:
        self.total_bytes -= self._entries.pop(path).nbytes

    def invalidate(self) -> None:
        """Drop every entry. Loads already running finish for the requests
        waiting on them but are not inserted; later requests load afresh."""
        with self._lock:
            self._generation += 1
            self._entries.clear()
            self.total_bytes = 0


_telemetry_cache = _TelemetryCache(TELEMETRY_CACHE_MAX_BYTES, _load_session_telemetry)


def invalidate_telemetry_cache() -> None:
    """Drop all cached telemetry. Never needed for correctness (each lookup
    re-checks the file), but available for an explicit refresh and tests."""
    _telemetry_cache.invalidate()


def _optional_str(value: Any) -> str | None:
    return None if pd.isna(value) else str(value)


def _optional_float(value: Any) -> float | None:
    return None if pd.isna(value) else float(value)


def _optional_int(value: Any) -> int | None:
    return None if pd.isna(value) else int(value)


def _optional_bool(value: Any) -> bool | None:
    return None if pd.isna(value) else bool(value)


def _session_from_row(row: Mapping[Hashable, Any], *, has_telemetry: bool) -> Session:
    season = int(row["season"])
    event_name = str(row["event_name"])
    return Session(
        session_id=str(row["session_id"]),
        season=season,
        event_name=event_name,
        event_id=make_event_id(season, event_name),
        round_number=int(row["round_number"]),
        location=str(row["location"]),
        country=str(row["country"]),
        session_type=SessionType(row["session_type"]),
        session_date=_optional_str(row["session_date"]),
        has_telemetry=has_telemetry,
    )


def _telemetry_row_count(session_dir: Path) -> int:
    """Parquet footer metadata only -- no data read (M12 Phase 4). Cheap
    even for a full race's telemetry.parquet (hundreds of thousands of
    rows), since only the file's row-group counts are inspected."""
    telemetry_file = session_dir / "telemetry.parquet"
    if not telemetry_file.exists():
        return 0
    return int(pq.ParquetFile(telemetry_file).metadata.num_rows)


def _driver_from_row(row: Mapping[Hashable, Any]) -> Driver:
    return Driver(
        driver_id=str(row["driver_id"]),
        driver_number=int(row["driver_number"]),
        full_name=str(row["full_name"]),
        team_name=str(row["team_name"]),
        # .get(), not row[...]: a pre-M34 drivers.parquet has none of these
        # four columns at all, and must deserialize to None, not raise
        # (docs/m34-design-review.md §5 -- same pattern as Lap's `compound`).
        classified_position=_optional_str(row.get("classified_position")),
        grid_position=_optional_int(row.get("grid_position")),
        status=_optional_str(row.get("status")),
        points=_optional_float(row.get("points")),
        # Same reasoning for M42's qualifying segment times (docs/m42-design-review.md §18).
        q1_seconds=_optional_float(row.get("q1_seconds")),
        q2_seconds=_optional_float(row.get("q2_seconds")),
        q3_seconds=_optional_float(row.get("q3_seconds")),
    )


def _lap_from_row(row: Mapping[Hashable, Any]) -> Lap:
    return Lap(
        driver_id=str(row["driver_id"]),
        lap_number=int(row["lap_number"]),
        lap_time_seconds=_optional_float(row["lap_time_seconds"]),
        sector_1_seconds=_optional_float(row["sector_1_seconds"]),
        sector_2_seconds=_optional_float(row["sector_2_seconds"]),
        sector_3_seconds=_optional_float(row["sector_3_seconds"]),
        is_personal_best=bool(row["is_personal_best"]),
        is_accurate=bool(row["is_accurate"]),
        # .get(), not row["compound"]: a pre-M10 laps.parquet has no
        # compound column at all, and must deserialize to None, not raise.
        compound=_optional_str(row.get("compound")),
        # Same reasoning for M35's position: a pre-M35 laps.parquet has no
        # position column at all (docs/m35-design-review.md §5).
        position=_optional_int(row.get("position")),
        # Same reasoning for M36's track_status (docs/m36-design-review.md §4).
        track_status=_optional_str(row.get("track_status")),
        # Same reasoning for M40's deleted/deleted_reason (docs/m40-design-review.md §20).
        deleted=_optional_bool(row.get("deleted")),
        deleted_reason=_optional_str(row.get("deleted_reason")),
    )


def _telemetry_sample_from_row(row: Mapping[Hashable, Any]) -> TelemetrySample:
    return TelemetrySample(
        distance_m=float(row["distance_m"]),
        time_seconds=float(row["time_seconds"]),
        speed_kph=float(row["speed_kph"]),
        throttle_pct=float(row["throttle_pct"]),
        brake_active=bool(row["brake_active"]),
        rpm=float(row["rpm"]),
        gear=int(row["gear"]),
        drs_active=bool(row["drs_active"]),
        x=float(row["x"]),
        y=float(row["y"]),
        z=float(row["z"]),
    )


def _track_point_from_row(row: Mapping[Hashable, Any]) -> TrackPoint:
    return TrackPoint(
        distance_m=float(row["distance_m"]),
        x=float(row["x"]),
        y=float(row["y"]),
    )


class ParquetRepository(TelemetryRepository):
    """Reads ingested sessions from `{base_dir}/{season}/{event_slug}/{session_type}/`.

    `_index()` (M17, docs/m17-design-review.md §3) resolves the
    `session_id -> (session_dir, Session)` index lazily on first use and keeps it
    for this instance's lifetime, so one request sees one consistent snapshot.
    Every session_id-keyed method funnels through the single `_find_session`
    choke point.

    The index itself is shared across requests (`_SharedSessionIndex`):
    `app/dependencies.py` still constructs a fresh `ParquetRepository` per
    request, but building the index means reading all ~700 `session.parquet`
    files (~340 ms), so it is built once per process and rebuilt only when the
    on-disk cache changes. Each instance's first `_index()` call re-checks a
    cheap file-stamp fingerprint (~6 ms, no file contents read), so a session
    added or rewritten by ingestion is visible to the next request, exactly as
    when each request built its own index. Concurrent first requests build it
    once, under a lock.

    `_cached_read()` (M18, docs/m18-design-review.md §4) extends the same lifecycle
    to each session's small data files: `drivers.parquet`, `laps.parquet` and
    `track.parquet` are each read at most once per session, per instance, and
    cached *unfiltered* -- callers filter/sort a value derived from the cached
    frame, never the cached frame itself.

    Telemetry, the one large file (~1.1M rows for a race), is shared across
    requests instead, in a bounded least-recently-used cache
    (`_TelemetryCache`): read once (`_load_session_telemetry`), with the
    `(driver_id, lap_number) -> row positions` index (M19,
    docs/m19-design-review.md §4) built once alongside it, then reused by every
    request until evicted or the file changes. Each instance remembers the entry
    it first got (`_session_telemetry`), so one request sees one version of a
    session's telemetry and checks the cache once, not once per lap.
    """

    def __init__(self, base_dir: Path) -> None:
        self._base_dir = base_dir
        self._session_index: _SessionIndex | None = None
        self._drivers_cache: dict[str, pd.DataFrame] = {}
        self._laps_cache: dict[str, pd.DataFrame] = {}
        self._track_points_cache: dict[str, pd.DataFrame] = {}
        self._session_telemetry: dict[str, _SessionTelemetry] = {}

    def _iter_session_dirs(self) -> Iterator[tuple[Path, Session]]:
        for session_file in sorted(self._base_dir.glob("*/*/*/session.parquet")):
            df = pd.read_parquet(session_file)
            if df.empty:
                continue
            session_dir = session_file.parent
            has_telemetry = _telemetry_row_count(session_dir) > 0
            yield session_dir, _session_from_row(df.iloc[0].to_dict(), has_telemetry=has_telemetry)

    def _index(self) -> _SessionIndex:
        if self._session_index is None:
            self._session_index = _shared_index_for(self._base_dir).current(self._iter_session_dirs)
        return self._session_index

    def _find_session(self, session_id: str) -> tuple[Path, Session] | None:
        return self._index().get(session_id)

    def _cached_read(
        self, cache: dict[str, pd.DataFrame], session_id: str, session_dir: Path, filename: str
    ) -> pd.DataFrame:
        """Read `session_dir / filename` at most once per `session_id`, per cache,
        per instance. Always the unfiltered file contents -- callers filter/sort
        the returned frame themselves; nothing filtered is ever written back here
        (docs/m18-design-review.md §4.1)."""
        if session_id not in cache:
            cache[session_id] = pd.read_parquet(session_dir / filename)
        return cache[session_id]

    def _telemetry(self, session_id: str, session_dir: Path) -> _SessionTelemetry:
        if session_id not in self._session_telemetry:
            self._session_telemetry[session_id] = _telemetry_cache.get(
                session_dir / "telemetry.parquet"
            )
        return self._session_telemetry[session_id]

    def list_sessions(self) -> list[Session]:
        # dict preserves insertion order (3.7+), and the index is built by
        # materializing _iter_session_dirs() once in its own sorted-glob
        # order -- .values() therefore yields sessions in exactly the same
        # order list_sessions() always has, indexed or not.
        return [session for _, session in self._index().values()]

    def get_session(self, session_id: str) -> Session | None:
        found = self._find_session(session_id)
        return found[1] if found else None

    def has_telemetry(self, session_id: str) -> bool:
        found = self._find_session(session_id)
        if found is None:
            return False
        # found[1].has_telemetry was already computed once while building
        # the index (the same _telemetry_row_count check below) -- reuse it
        # instead of re-reading telemetry.parquet's footer a second time.
        return found[1].has_telemetry

    def list_drivers(self, session_id: str) -> list[Driver]:
        found = self._find_session(session_id)
        if found is None:
            return []
        session_dir, _ = found
        df = self._cached_read(self._drivers_cache, session_id, session_dir, "drivers.parquet")
        return [_driver_from_row(row) for row in df.to_dict("records")]

    def list_laps(self, session_id: str, driver_id: str | None = None) -> list[Lap]:
        found = self._find_session(session_id)
        if found is None:
            return []
        session_dir, _ = found
        df = self._cached_read(self._laps_cache, session_id, session_dir, "laps.parquet")
        if driver_id is not None:
            df = df[df["driver_id"] == driver_id]
        return [_lap_from_row(row) for row in df.to_dict("records")]

    def get_telemetry(
        self, session_id: str, driver_id: str, lap_number: int
    ) -> list[TelemetrySample]:
        found = self._find_session(session_id)
        if found is None:
            return []
        session_dir, _ = found
        telemetry = self._telemetry(session_id, session_dir)
        df = telemetry.frame
        positions = telemetry.positions.get((driver_id, lap_number))
        if positions is None:
            return []
        # Fancy (non-contiguous) integer indexing -- df.iloc[positions] always
        # returns a new DataFrame, never a view, so the cached (and shared)
        # frame is never mutated by this or the sort_values() below (docs/m19-
        # design-review.md §7). Row order from `positions` follows the cached frame's
        # own row order, not distance_m -- sort_values() is still required, not
        # redundant (two other modules depend on this ordering by name: see
        # app/services/lap_comparison/validation.py and
        # app/services/session_analytics/driving_style.py).
        matched = df.iloc[positions].sort_values("distance_m")
        return [_telemetry_sample_from_row(row) for row in matched.to_dict("records")]

    def get_lap_telemetry_columns(
        self, session_id: str, driver_id: str, lap_number: int
    ) -> LapTelemetryColumns | None:
        found = self._find_session(session_id)
        if found is None:
            return None
        session_dir, _ = found
        telemetry = self._telemetry(session_id, session_dir)
        positions = telemetry.positions.get((driver_id, lap_number))
        if positions is None:
            return None
        # Same rows as get_telemetry (same positions), put in the same order
        # (_distance_order mirrors its sort_values), with the same per-value
        # conversions _telemetry_sample_from_row applies (float(), bool()),
        # done once at load time (_load_session_telemetry).
        columns = telemetry.columns
        distance_m = columns["distance_m"][positions]
        order = _distance_order(distance_m)
        return LapTelemetryColumns(
            distance_m=distance_m[order],
            time_seconds=columns["time_seconds"][positions][order],
            throttle_pct=columns["throttle_pct"][positions][order],
            brake_active=columns["brake_active"][positions][order],
        )

    def list_track_points(self, session_id: str) -> list[TrackPoint]:
        found = self._find_session(session_id)
        if found is None:
            return []
        session_dir, _ = found
        df = self._cached_read(self._track_points_cache, session_id, session_dir, "track.parquet")
        df = df.sort_values("distance_m")
        return [_track_point_from_row(row) for row in df.to_dict("records")]
