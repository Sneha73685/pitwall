"""The shared, bounded telemetry cache behind ParquetRepository.get_telemetry
and get_lap_telemetry_columns.

Two layers: `_TelemetryCache` itself (hits, misses, eviction, one load per
file under concurrency, failure handling, staleness), tested with a fake
loader so sizes and timings are controlled; and the repository on real
Parquet files, checked against an independent reference read so values,
order and missing values stay exactly as before.
"""

import math
import os
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from app.models.telemetry import TelemetrySample
from app.repositories import parquet_repository
from app.repositories.parquet_repository import (
    ParquetRepository,
    _file_stamp,
    _FileStamp,
    _SessionTelemetry,
    _telemetry_sample_from_row,
    _TelemetryCache,
    invalidate_session_indexes,
    invalidate_telemetry_cache,
)
from tests.fixtures import write_minimal_session

SESSION = "2023_cache_race"


@pytest.fixture(autouse=True)
def _fresh_caches() -> Iterator[None]:
    invalidate_session_indexes()
    invalidate_telemetry_cache()
    yield
    invalidate_session_indexes()
    invalidate_telemetry_cache()


# --- _TelemetryCache with a controlled loader ---------------------------------


class FakeLoader:
    """Returns empty entries of a chosen size; counts calls; can be slowed
    down or made to fail."""

    def __init__(self, nbytes: int = 100, delay_s: float = 0.0) -> None:
        self.nbytes = nbytes
        self.delay_s = delay_s
        self.fail = False
        self.calls: list[Path] = []
        self._lock = threading.Lock()

    def __call__(self, path: Path, stamp: _FileStamp) -> _SessionTelemetry:
        with self._lock:
            self.calls.append(path)
        if self.delay_s:
            time.sleep(self.delay_s)
        if self.fail:
            raise OSError(f"cannot read {path}")
        return _SessionTelemetry(
            stamp=stamp, frame=pd.DataFrame(), positions={}, columns={}, nbytes=self.nbytes
        )


def _files(tmp_path: Path, n: int) -> list[Path]:
    paths = []
    for i in range(n):
        path = tmp_path / f"s{i}" / "telemetry.parquet"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"x")
        paths.append(path)
    return paths


def test_second_lookup_is_a_hit_and_returns_the_same_entry(tmp_path: Path) -> None:
    loader = FakeLoader()
    cache = _TelemetryCache(max_bytes=1000, load=loader)
    [path] = _files(tmp_path, 1)

    first = cache.get(path)
    second = cache.get(path)

    assert second is first
    assert len(loader.calls) == 1
    assert (cache.hits, cache.misses) == (1, 1)


def test_least_recently_used_entry_is_evicted_first(tmp_path: Path) -> None:
    loader = FakeLoader(nbytes=100)
    cache = _TelemetryCache(max_bytes=250, load=loader)  # room for two entries
    a, b, c = _files(tmp_path, 3)

    cache.get(a)
    cache.get(b)
    cache.get(a)  # a is now the most recently used
    cache.get(c)  # over budget: evicts b, not a

    assert cache.total_bytes == 200
    assert cache.evictions == 1
    cache.get(a)
    assert loader.calls.count(a) == 1  # still cached
    cache.get(b)
    assert loader.calls.count(b) == 2  # was evicted, so read again


def test_total_size_never_exceeds_the_budget(tmp_path: Path) -> None:
    loader = FakeLoader(nbytes=100)
    cache = _TelemetryCache(max_bytes=350, load=loader)

    for path in _files(tmp_path, 10):
        cache.get(path)
        assert cache.total_bytes <= 350

    assert cache.total_bytes == 300
    assert cache.evictions == 7


def test_an_entry_larger_than_the_budget_is_served_but_not_kept(tmp_path: Path) -> None:
    loader = FakeLoader(nbytes=500)
    cache = _TelemetryCache(max_bytes=250, load=loader)
    [path] = _files(tmp_path, 1)

    assert cache.get(path).nbytes == 500
    assert cache.total_bytes == 0
    cache.get(path)
    assert len(loader.calls) == 2


def test_a_rewritten_file_is_reloaded_not_served_stale(tmp_path: Path) -> None:
    loader = FakeLoader(nbytes=100)
    cache = _TelemetryCache(max_bytes=1000, load=loader)
    [path] = _files(tmp_path, 1)
    old = cache.get(path)

    path.write_bytes(b"rewritten, different size")
    new = cache.get(path)

    assert new is not old
    assert new.stamp == _file_stamp(path)
    assert len(loader.calls) == 2
    assert cache.total_bytes == 100  # the old version's bytes were released


def test_concurrent_lookups_of_one_file_load_it_once(tmp_path: Path) -> None:
    loader = FakeLoader(delay_s=0.2)
    cache = _TelemetryCache(max_bytes=1000, load=loader)
    [path] = _files(tmp_path, 1)
    threads = 12
    start = threading.Barrier(threads)

    def lookup(_: int) -> _SessionTelemetry:
        start.wait()
        return cache.get(path)

    with ThreadPoolExecutor(max_workers=threads) as pool:
        results = list(pool.map(lookup, range(threads)))

    assert len(loader.calls) == 1
    assert all(result is results[0] for result in results)


def test_concurrent_lookups_of_different_files_each_load_once(tmp_path: Path) -> None:
    loader = FakeLoader(delay_s=0.1)
    cache = _TelemetryCache(max_bytes=10_000, load=loader)
    paths = _files(tmp_path, 4)

    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(cache.get, paths * 4))

    assert sorted(loader.calls) == sorted(paths)


def test_no_more_than_two_files_are_decoded_at_once(tmp_path: Path) -> None:
    in_flight = peak = 0
    lock = threading.Lock()

    def tracking_loader(path: Path, stamp: _FileStamp) -> _SessionTelemetry:
        nonlocal in_flight, peak
        with lock:
            in_flight += 1
            peak = max(peak, in_flight)
        time.sleep(0.05)
        with lock:
            in_flight -= 1
        return FakeLoader()(path, stamp)

    cache = _TelemetryCache(max_bytes=10_000, load=tracking_loader)
    paths = _files(tmp_path, 6)

    with ThreadPoolExecutor(max_workers=6) as pool:
        entries = list(pool.map(cache.get, paths))

    assert peak == 2
    assert len(entries) == 6


def test_a_failed_load_raises_for_every_waiter_and_does_not_hang(tmp_path: Path) -> None:
    loader = FakeLoader(delay_s=0.2)
    loader.fail = True
    cache = _TelemetryCache(max_bytes=1000, load=loader)
    [path] = _files(tmp_path, 1)
    threads = 6
    start = threading.Barrier(threads)

    def lookup(_: int) -> Any:
        start.wait()
        try:
            return cache.get(path)
        except OSError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=threads) as pool:
        results = list(pool.map(lookup, range(threads)))

    assert all(isinstance(result, OSError) for result in results)
    assert cache.total_bytes == 0
    loader.fail = False
    assert cache.get(path).nbytes == 100  # recovers once the file is readable


def test_a_file_rewritten_during_its_load_is_not_cached(tmp_path: Path) -> None:
    [path] = _files(tmp_path, 1)
    loads = 0

    def rewriting_loader(p: Path, stamp: _FileStamp) -> _SessionTelemetry:
        nonlocal loads
        loads += 1
        if loads == 1:
            p.write_bytes(b"written while being read")
        return FakeLoader()(p, stamp)

    cache = _TelemetryCache(max_bytes=1000, load=rewriting_loader)

    entry = cache.get(path)

    assert loads == 2  # the torn first read was discarded and redone
    assert entry.stamp == _file_stamp(path)
    assert cache.total_bytes == 100


def test_a_missing_file_raises_as_before(tmp_path: Path) -> None:
    cache = _TelemetryCache(max_bytes=1000, load=parquet_repository._load_session_telemetry)

    with pytest.raises(FileNotFoundError):
        cache.get(tmp_path / "nope" / "telemetry.parquet")


# --- The repository on real Parquet files --------------------------------------


def _row(driver: str, lap: int, distance: float, **overrides: Any) -> dict[str, Any]:
    row = {
        "session_id": SESSION,
        "driver_id": driver,
        "lap_number": lap,
        "distance_m": distance,
        "time_seconds": distance / 10,
        "speed_kph": 200.0 + distance,
        "throttle_pct": 100.0,
        "brake_active": False,
        "rpm": 11000.0,
        "gear": 7,
        "drs_active": False,
        "x": distance * 2,
        "y": -distance,
        "z": 0.5,
    }
    row.update(overrides)
    return row


def _write_session(base: Path, rows: list[dict[str, Any]]) -> Path:
    session_dir = write_minimal_session(
        base,
        session_id=SESSION,
        season=2023,
        event_slug="cache",
        session_type="race",
        event_name="Cache",
        round_number=1,
        location="Testville",
        country="Testland",
        session_date=None,
    )
    pd.DataFrame(rows).to_parquet(session_dir / "telemetry.parquet", index=False)
    return session_dir / "telemetry.parquet"


def _reference(path: Path, driver: str, lap: int) -> list[TelemetrySample]:
    """The pre-cache read, independently: the whole file, a boolean mask,
    the same sort and row conversion."""
    df = pd.read_parquet(path)
    matched = df[(df["driver_id"] == driver) & (df["lap_number"] == lap)]
    return [
        _telemetry_sample_from_row(row)
        for row in matched.sort_values("distance_m").to_dict("records")
    ]


def _same(a: list[TelemetrySample], b: list[TelemetrySample]) -> bool:
    """Exact equality where NaN equals NaN (a plain == treats NaN as unequal)."""

    def key(sample: TelemetrySample) -> tuple[object, ...]:
        return tuple(
            ("nan",) if isinstance(v, float) and math.isnan(v) else v
            for v in sample.model_dump().values()
        )

    return [key(s) for s in a] == [key(s) for s in b]


@pytest.fixture
def awkward_session(tmp_path: Path) -> Path:
    """Unsorted rows, tied and NaN distances, NaN channel values, laps
    interleaved across drivers."""
    rows = []
    for lap in (1, 2):
        for driver in ("VER", "LEC"):
            rows += [
                _row(driver, lap, 300.0),
                _row(driver, lap, 100.0, speed_kph=math.nan),
                _row(driver, lap, math.nan, x=math.nan),
                _row(driver, lap, 100.0, gear=3, time_seconds=99.0),  # tie on distance
                _row(driver, lap, 0.0, throttle_pct=math.nan, brake_active=True),
                _row(driver, lap, 200.0, z=math.nan, drs_active=True),
            ]
    _write_session(tmp_path, rows[::-1])
    return tmp_path


def test_samples_equal_the_whole_file_reference_exactly(awkward_session: Path) -> None:
    path = awkward_session / "2023" / "cache" / "race" / "telemetry.parquet"
    repo = ParquetRepository(awkward_session)

    for driver in ("VER", "LEC"):
        for lap in (1, 2):
            samples = repo.get_telemetry(SESSION, driver, lap)
            assert len(samples) == 6
            assert _same(samples, _reference(path, driver, lap))


def test_nan_values_are_preserved_and_nan_distance_sorts_last(awkward_session: Path) -> None:
    samples = ParquetRepository(awkward_session).get_telemetry(SESSION, "VER", 1)

    assert [s.distance_m for s in samples[:5]] == [0.0, 100.0, 100.0, 200.0, 300.0]
    assert math.isnan(samples[5].distance_m) and math.isnan(samples[5].x)
    assert math.isnan(samples[0].throttle_pct)
    assert any(math.isnan(s.speed_kph) for s in samples)


def test_lap_columns_and_samples_come_from_the_same_shared_entry(awkward_session: Path) -> None:
    misses_before = parquet_repository._telemetry_cache.misses
    repo = ParquetRepository(awkward_session)
    samples = repo.get_telemetry(SESSION, "LEC", 2)
    columns = repo.get_lap_telemetry_columns(SESSION, "LEC", 2)

    assert columns is not None
    np.testing.assert_array_equal(columns.distance_m, [s.distance_m for s in samples])
    np.testing.assert_array_equal(columns.throttle_pct, [s.throttle_pct for s in samples])
    # One load served both.
    assert parquet_repository._telemetry_cache.misses - misses_before == 1


def test_unknown_driver_lap_and_session_return_empty(awkward_session: Path) -> None:
    repo = ParquetRepository(awkward_session)

    assert repo.get_telemetry(SESSION, "HAM", 1) == []
    assert repo.get_telemetry(SESSION, "VER", 9) == []
    assert repo.get_telemetry("no_such_session", "VER", 1) == []
    assert repo.get_lap_telemetry_columns(SESSION, "HAM", 1) is None


def test_requests_share_one_load_of_a_session(awkward_session: Path) -> None:
    cache = parquet_repository._telemetry_cache
    misses, hits = cache.misses, cache.hits
    for _ in range(5):
        ParquetRepository(awkward_session).get_telemetry(SESSION, "VER", 1)

    assert (cache.misses - misses, cache.hits - hits) == (1, 4)


def test_only_the_needed_columns_are_held(awkward_session: Path) -> None:
    repo = ParquetRepository(awkward_session)
    repo.get_telemetry(SESSION, "VER", 1)

    frame = repo._session_telemetry[SESSION].frame  # noqa: SLF001
    assert "session_id" not in frame.columns
    assert set(frame.columns) == set(parquet_repository._TELEMETRY_COLUMNS)


def test_rewritten_telemetry_is_served_fresh_to_the_next_request(tmp_path: Path) -> None:
    path = _write_session(tmp_path, [_row("VER", 1, 10.0), _row("VER", 1, 20.0)])
    assert len(ParquetRepository(tmp_path).get_telemetry(SESSION, "VER", 1)) == 2

    _write_session(tmp_path, [_row("VER", 1, 10.0, speed_kph=1.0)])

    samples = ParquetRepository(tmp_path).get_telemetry(SESSION, "VER", 1)
    assert [s.speed_kph for s in samples] == [1.0]
    assert _same(samples, _reference(path, "VER", 1))


def test_concurrent_requests_for_one_session_load_it_once(awkward_session: Path) -> None:
    loads = 0
    original = parquet_repository._load_session_telemetry
    lock = threading.Lock()

    def counting_load(path: Path, stamp: _FileStamp) -> _SessionTelemetry:
        nonlocal loads
        with lock:
            loads += 1
        time.sleep(0.2)
        return original(path, stamp)

    cache = _TelemetryCache(max_bytes=10**9, load=counting_load)
    threads = 8
    start = threading.Barrier(threads)

    def request(i: int) -> list[TelemetrySample]:
        start.wait()
        return ParquetRepository(awkward_session).get_telemetry(SESSION, ("VER", "LEC")[i % 2], 1)

    original_cache = parquet_repository._telemetry_cache
    parquet_repository._telemetry_cache = cache
    try:
        with ThreadPoolExecutor(max_workers=threads) as pool:
            results = list(pool.map(request, range(threads)))
    finally:
        parquet_repository._telemetry_cache = original_cache

    assert loads == 1
    assert all(len(r) == 6 for r in results)


# --- Hardening: decode limit, shared failures, invalidation, deletion, ctime --


class _GatedLoader:
    """A loader that blocks inside the decode until `gate` is set, recording
    how many decodes run at once. `fail` makes every decode raise; `block`
    limits blocking to the first N calls (later calls return at once)."""

    def __init__(self, *, fail: bool = False, block: int | None = None) -> None:
        self.gate = threading.Event()
        self.entered = threading.Semaphore(0)
        self.fail = fail
        self.block = block
        self.calls = 0
        self.in_flight = 0
        self.peak = 0
        self._lock = threading.Lock()

    def __call__(self, path: Path, stamp: _FileStamp) -> _SessionTelemetry:
        with self._lock:
            self.calls += 1
            call = self.calls
            self.in_flight += 1
            self.peak = max(self.peak, self.in_flight)
        self.entered.release()
        try:
            if self.block is None or call <= self.block:
                assert self.gate.wait(timeout=10), "test gate never opened"
            if self.fail:
                raise OSError(f"cannot decode {path}")
            if not path.exists():
                raise FileNotFoundError(path)
            return FakeLoader()(path, stamp)
        finally:
            with self._lock:
                self.in_flight -= 1


class _CountingEvent(threading.Event):
    """A `threading.Event` that counts threads blocked in `wait()`."""

    waiting = 0
    changed = threading.Condition()

    def wait(self, timeout: float | None = None) -> bool:
        with _CountingEvent.changed:
            _CountingEvent.waiting += 1
            _CountingEvent.changed.notify_all()
        return super().wait(timeout)


@pytest.fixture
def counted_waiters(monkeypatch: pytest.MonkeyPatch) -> type[_CountingEvent]:
    """Make each shared load's `done` event count its waiters, so a test can
    release a load only once every caller is provably waiting on it."""
    _CountingEvent.waiting = 0
    original_init = parquet_repository._Loading.__init__

    def init(self: parquet_repository._Loading) -> None:
        original_init(self)
        self.done = _CountingEvent()

    monkeypatch.setattr(parquet_repository._Loading, "__init__", init)
    return _CountingEvent


def _wait_for(predicate: Any) -> None:
    with _CountingEvent.changed:
        assert _CountingEvent.changed.wait_for(predicate, timeout=10)


def test_concurrent_callers_share_one_failed_load_and_all_get_its_exception(
    tmp_path: Path, counted_waiters: type[_CountingEvent]
) -> None:
    loader = _GatedLoader(fail=True)
    cache = _TelemetryCache(max_bytes=10_000, load=loader)
    [path] = _files(tmp_path, 1)
    callers = 6

    def call(_: int) -> BaseException | None:
        try:
            cache.get(path)
        except OSError as exc:
            return exc
        return None

    with ThreadPoolExecutor(max_workers=callers) as pool:
        futures = [pool.submit(call, i) for i in range(callers)]
        loader.entered.acquire()  # the one shared decode has started
        _wait_for(lambda: counted_waiters.waiting == callers - 1)  # everyone else waits on it
        loader.gate.set()
        errors = [f.result() for f in futures]

    assert loader.calls == 1
    assert all(isinstance(e, OSError) for e in errors)
    assert len({id(e) for e in errors}) == 1  # the very same exception
    assert cache._loading == {} and cache.total_bytes == 0  # noqa: SLF001


def test_repeated_failures_never_exceed_two_simultaneous_decodes(tmp_path: Path) -> None:
    loader = _GatedLoader(fail=True)
    cache = _TelemetryCache(max_bytes=10_000, load=loader)
    paths = _files(tmp_path, 8)

    def call(path: Path) -> bool:
        with pytest.raises(OSError):
            cache.get(path)
        return True

    for _ in range(3):  # repeated waves: failures are never cached
        loader.gate.clear()
        loader.entered = threading.Semaphore(0)
        with ThreadPoolExecutor(max_workers=len(paths)) as pool:
            futures = [pool.submit(call, p) for p in paths]
            loader.entered.acquire()
            loader.entered.acquire()  # two decodes are running and blocked...
            assert not loader.entered.acquire(timeout=0.2)  # ...and no third starts
            loader.gate.set()
            assert all(f.result() for f in futures)

    assert loader.peak == 2
    assert loader.calls == 3 * len(paths)


def test_invalidation_during_a_load_prevents_inserting_its_result(tmp_path: Path) -> None:
    loader = _GatedLoader(block=1)
    cache = _TelemetryCache(max_bytes=10_000, load=loader)
    [path] = _files(tmp_path, 1)

    with ThreadPoolExecutor(max_workers=1) as pool:
        in_flight = pool.submit(cache.get, path)
        loader.entered.acquire()  # the load is running
        cache.invalidate()
        loader.gate.set()
        old = in_flight.result()  # the request still gets its own data

    assert old.nbytes == 100
    assert path not in cache._entries and cache.total_bytes == 0  # noqa: SLF001

    fresh = cache.get(path)  # the next request loads afresh
    assert fresh is not old
    assert loader.calls == 2
    assert cache._entries[path] is fresh and cache.total_bytes == 100  # noqa: SLF001


def test_a_request_after_invalidation_does_not_join_the_older_load(tmp_path: Path) -> None:
    loader = _GatedLoader(block=1)  # only the first (pre-invalidation) load blocks
    cache = _TelemetryCache(max_bytes=10_000, load=loader)
    [path] = _files(tmp_path, 1)

    with ThreadPoolExecutor(max_workers=1) as pool:
        stale = pool.submit(cache.get, path)
        loader.entered.acquire()
        cache.invalidate()

        fresh = cache.get(path)  # returns while the older load is still blocked

        assert loader.calls == 2 and not stale.done()
        loader.gate.set()
        old = stale.result()

    assert old is not fresh
    assert cache._entries[path] is fresh  # the older load didn't overwrite it  # noqa: SLF001
    assert cache.total_bytes == 100


def test_a_deleted_file_is_dropped_from_the_cache(tmp_path: Path) -> None:
    loader = _GatedLoader()
    loader.gate.set()
    cache = _TelemetryCache(max_bytes=10_000, load=loader)
    keep, gone = _files(tmp_path, 2)
    cache.get(keep)
    cache.get(gone)
    assert cache.total_bytes == 200

    gone.unlink()
    with pytest.raises(FileNotFoundError):
        cache.get(gone)

    assert gone not in cache._entries  # noqa: SLF001
    assert keep in cache._entries  # noqa: SLF001
    assert cache.total_bytes == 100


def test_a_file_deleted_during_its_load_is_never_inserted(tmp_path: Path) -> None:
    loader = _GatedLoader(block=1)
    cache = _TelemetryCache(max_bytes=10_000, load=loader)
    [path] = _files(tmp_path, 1)

    with ThreadPoolExecutor(max_workers=1) as pool:
        in_flight = pool.submit(cache.get, path)
        loader.entered.acquire()  # mid-decode...
        path.unlink()  # ...the file disappears
        loader.gate.set()
        with pytest.raises(FileNotFoundError):
            in_flight.result()

    assert path not in cache._entries and cache.total_bytes == 0  # noqa: SLF001
    assert cache._loading == {}  # noqa: SLF001


def test_same_size_rewrite_with_restored_mtime_is_detected_by_ctime(tmp_path: Path) -> None:
    loader = _GatedLoader()
    loader.gate.set()
    cache = _TelemetryCache(max_bytes=10_000, load=loader)
    [path] = _files(tmp_path, 1)
    path.write_bytes(b"AAAA")
    before = path.stat()
    first = cache.get(path)

    with path.open("r+b") as f:  # rewrite in place: same inode, same size
        f.write(b"BBBB")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))  # restore mtime (cp -p style)
    after = path.stat()
    assert (after.st_ino, after.st_size, after.st_mtime_ns) == (
        before.st_ino,
        before.st_size,
        before.st_mtime_ns,
    )
    assert after.st_ctime_ns != before.st_ctime_ns

    second = cache.get(path)

    assert second is not first
    assert loader.calls == 2


def test_cached_arrays_reject_writes(awkward_session: Path) -> None:
    repo = ParquetRepository(awkward_session)
    repo.get_lap_telemetry_columns(SESSION, "VER", 1)
    entry = repo._session_telemetry[SESSION]  # noqa: SLF001

    for array in (*entry.columns.values(), *entry.positions.values()):
        with pytest.raises(ValueError, match="read-only"):
            array[0] = array[0]

    # What callers receive are their own, writable copies.
    columns = repo.get_lap_telemetry_columns(SESSION, "VER", 1)
    assert columns is not None
    columns.distance_m[0] = -1.0
    assert repo.get_lap_telemetry_columns(SESSION, "VER", 1).distance_m[0] != -1.0  # type: ignore[union-attr]
