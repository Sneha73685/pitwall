"""The process-wide shared session index behind ParquetRepository.

One index per processed-data directory is shared by every request's
repository instance. These tests pin down what that must not break:
freshness (a change on disk is visible to the next request), one build
under concurrency, and a stable snapshot within one request.
"""

import os
import shutil
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.dependencies import get_telemetry_repository
from app.main import app
from app.repositories.parquet_repository import ParquetRepository, invalidate_session_indexes
from tests.fixtures import write_minimal_session


@pytest.fixture(autouse=True)
def _fresh_shared_indexes() -> Iterator[None]:
    invalidate_session_indexes()
    yield
    invalidate_session_indexes()


def _write(base: Path, n: int, *, round_number: int | None = None, telemetry: bool = True) -> Path:
    return write_minimal_session(
        base,
        session_id=f"2023_round_{n}_race",
        season=2023,
        event_slug=f"round_{n}",
        session_type="race",
        event_name=f"Round {n}",
        round_number=round_number if round_number is not None else n,
        location="Testville",
        country="Testland",
        session_date="2023-03-05T15:00:00+00:00",
        include_telemetry=telemetry,
    )


def _ids(repo: ParquetRepository) -> list[str]:
    return [s.session_id for s in repo.list_sessions()]


class _BuildCounter:
    """Counts index builds by wrapping `ParquetRepository._iter_session_dirs`
    at class level (every instance's build goes through it)."""

    def __init__(self, delay_s: float = 0.0) -> None:
        self.calls = 0
        self._delay_s = delay_s
        self._lock = threading.Lock()
        self._original = ParquetRepository._iter_session_dirs  # noqa: SLF001

    def __call__(self, repo: ParquetRepository) -> Any:
        with self._lock:
            self.calls += 1
        if self._delay_s:
            time.sleep(self._delay_s)  # widen the race window
        return list(self._original(repo))


@pytest.fixture
def build_counter() -> Iterator[_BuildCounter]:
    counter = _BuildCounter()
    with patch.object(ParquetRepository, "_iter_session_dirs", autospec=True, side_effect=counter):
        yield counter


def test_index_is_shared_across_repository_instances(
    tmp_path: Path, build_counter: _BuildCounter
) -> None:
    _write(tmp_path, 1)
    _write(tmp_path, 2)

    first = _ids(ParquetRepository(tmp_path))
    second = _ids(ParquetRepository(tmp_path))
    ParquetRepository(tmp_path).get_session("2023_round_1_race")

    assert first == second == ["2023_round_1_race", "2023_round_2_race"]
    assert build_counter.calls == 1


def test_a_new_session_is_visible_to_the_next_request(
    tmp_path: Path, build_counter: _BuildCounter
) -> None:
    _write(tmp_path, 1)
    assert _ids(ParquetRepository(tmp_path)) == ["2023_round_1_race"]

    _write(tmp_path, 2)

    assert _ids(ParquetRepository(tmp_path)) == ["2023_round_1_race", "2023_round_2_race"]
    assert build_counter.calls == 2


def test_a_removed_session_disappears_for_the_next_request(tmp_path: Path) -> None:
    _write(tmp_path, 1)
    session_dir = _write(tmp_path, 2)
    assert len(_ids(ParquetRepository(tmp_path))) == 2

    shutil.rmtree(session_dir)

    repo = ParquetRepository(tmp_path)
    assert _ids(repo) == ["2023_round_1_race"]
    assert repo.get_session("2023_round_2_race") is None


def test_session_metadata_rewritten_in_place_is_not_served_stale(tmp_path: Path) -> None:
    """Ingestion rewrites session.parquet in place (no new directory), so
    directory timestamps alone would miss this."""
    _write(tmp_path, 1, round_number=1)
    assert ParquetRepository(tmp_path).get_session("2023_round_1_race").round_number == 1  # type: ignore[union-attr]

    _write(tmp_path, 1, round_number=7)

    assert ParquetRepository(tmp_path).get_session("2023_round_1_race").round_number == 7  # type: ignore[union-attr]


def test_has_telemetry_follows_a_rewritten_telemetry_file(tmp_path: Path) -> None:
    _write(tmp_path, 1, telemetry=False)
    assert ParquetRepository(tmp_path).has_telemetry("2023_round_1_race") is False

    _write(tmp_path, 1, telemetry=True)

    assert ParquetRepository(tmp_path).has_telemetry("2023_round_1_race") is True


def test_one_request_keeps_one_snapshot_even_if_data_changes_mid_request(
    tmp_path: Path,
) -> None:
    _write(tmp_path, 1)
    in_flight = ParquetRepository(tmp_path)
    assert _ids(in_flight) == ["2023_round_1_race"]

    _write(tmp_path, 2)

    # The in-flight request's view is unchanged; the next request sees both.
    assert _ids(in_flight) == ["2023_round_1_race"]
    assert len(_ids(ParquetRepository(tmp_path))) == 2


def test_the_shared_index_is_read_only(tmp_path: Path) -> None:
    _write(tmp_path, 1)
    repo = ParquetRepository(tmp_path)
    repo.list_sessions()

    with pytest.raises(TypeError):
        repo._session_index["x"] = repo._session_index["2023_round_1_race"]  # type: ignore[index]  # noqa: SLF001


def test_explicit_invalidation_forces_a_rebuild(
    tmp_path: Path, build_counter: _BuildCounter
) -> None:
    _write(tmp_path, 1)
    ParquetRepository(tmp_path).list_sessions()

    invalidate_session_indexes()
    ParquetRepository(tmp_path).list_sessions()

    assert build_counter.calls == 2


def test_separate_data_directories_have_separate_indexes(tmp_path: Path) -> None:
    _write(tmp_path / "a", 1)
    _write(tmp_path / "b", 2)

    assert _ids(ParquetRepository(tmp_path / "a")) == ["2023_round_1_race"]
    assert _ids(ParquetRepository(tmp_path / "b")) == ["2023_round_2_race"]


def test_concurrent_first_requests_build_the_index_exactly_once(tmp_path: Path) -> None:
    for n in range(1, 6):
        _write(tmp_path, n)
    counter = _BuildCounter(delay_s=0.2)
    threads = 12
    start = threading.Barrier(threads)

    def request() -> list[str]:
        start.wait()  # all threads miss the (empty) index at the same moment
        return _ids(ParquetRepository(tmp_path))

    with (
        patch.object(ParquetRepository, "_iter_session_dirs", autospec=True, side_effect=counter),
        ThreadPoolExecutor(max_workers=threads) as pool,
    ):
        results = list(pool.map(lambda _: request(), range(threads)))

    assert counter.calls == 1
    assert all(result == results[0] for result in results)
    assert len(results[0]) == 5


def test_concurrent_requests_after_a_change_rebuild_exactly_once(tmp_path: Path) -> None:
    _write(tmp_path, 1)
    ParquetRepository(tmp_path).list_sessions()
    _write(tmp_path, 2)
    counter = _BuildCounter(delay_s=0.2)
    threads = 8
    start = threading.Barrier(threads)

    def request() -> list[str]:
        start.wait()
        return _ids(ParquetRepository(tmp_path))

    with (
        patch.object(ParquetRepository, "_iter_session_dirs", autospec=True, side_effect=counter),
        ThreadPoolExecutor(max_workers=threads) as pool,
    ):
        results = list(pool.map(lambda _: request(), range(threads)))

    assert counter.calls == 1
    assert all(result == ["2023_round_1_race", "2023_round_2_race"] for result in results)


def test_concurrent_http_requests_share_one_index_build(tmp_path: Path) -> None:
    for n in range(1, 4):
        _write(tmp_path, n)
    counter = _BuildCounter(delay_s=0.2)
    app.dependency_overrides[get_telemetry_repository] = lambda: ParquetRepository(tmp_path)
    try:
        with (
            patch.object(
                ParquetRepository, "_iter_session_dirs", autospec=True, side_effect=counter
            ),
            TestClient(app) as client,
            ThreadPoolExecutor(max_workers=8) as pool,
        ):
            paths = ["/sessions", "/seasons", "/sessions/2023_round_2_race"] * 3
            responses = list(pool.map(client.get, paths))
    finally:
        app.dependency_overrides.clear()

    assert [r.status_code for r in responses] == [200] * len(paths)
    assert counter.calls == 1
    assert {s["session_id"] for s in responses[0].json()} == {
        "2023_round_1_race",
        "2023_round_2_race",
        "2023_round_3_race",
    }


def test_same_size_rewrite_with_restored_mtime_is_detected_by_ctime(tmp_path: Path) -> None:
    """A tool that rewrites the session's files in place and puts their old
    mtimes back (cp -p, touch -r) leaves inode, size and mtime unchanged;
    the index must still notice, via ctime."""
    session_dir = _write(tmp_path, 1, round_number=1)
    files = [session_dir / "session.parquet", session_dir / "telemetry.parquet"]
    before = {f: f.stat() for f in files}
    assert ParquetRepository(tmp_path).get_session("2023_round_1_race").round_number == 1  # type: ignore[union-attr]

    _write(tmp_path, 1, round_number=7)  # same schema and width: same file sizes
    for f in files:
        os.utime(f, ns=(before[f].st_atime_ns, before[f].st_mtime_ns))
        after = f.stat()
        assert (after.st_ino, after.st_size, after.st_mtime_ns) == (
            before[f].st_ino,
            before[f].st_size,
            before[f].st_mtime_ns,
        )
        assert after.st_ctime_ns != before[f].st_ctime_ns

    assert ParquetRepository(tmp_path).get_session("2023_round_1_race").round_number == 7  # type: ignore[union-attr]
