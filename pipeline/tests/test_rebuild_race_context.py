"""Tests for the database-only race-context rebuild
(pitwall_pipeline.rebuild_race_context).

Entirely local: no PostgreSQL (an in-memory fake connection that models
per-transaction rollback stands in for it), no network, no real FastF1 cache
or processed data -- every file lives under pytest's `tmp_path`, and FastF1
loading is faked except in the offline-mode test, which points FastF1 only at
a temporary directory.
"""

import hashlib
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import fastf1
import pandas as pd
import psycopg
import pytest

from pitwall_pipeline import rebuild_race_context as rrc
from pitwall_pipeline.models import PitStop, SessionType, Stint, make_session_id
from pitwall_pipeline.postgres_writer import (
    _DELETE_SESSION_PIT_STOPS,
    _INSERT_PIT_STOP,
    _UPSERT_STINT,
)
from pitwall_pipeline.rebuild_race_context import (
    Expectations,
    OfflineCacheCopyLoader,
    RebuildTarget,
    SafetyError,
    SessionRejectedError,
    compute_all,
    compute_session,
    discover_sessions,
    reconcile_lap_keys,
    replace_session_rows,
    verify_database_identity,
    write_all,
)

SEASON = 2024
EVENT = "Monaco Grand Prix"

# --- Fixture builders -----------------------------------------------------------------------


def _t(seconds: float) -> pd.Timedelta:
    return pd.Timedelta(seconds=seconds)


def _laps(*rows: tuple[Any, ...]) -> pd.DataFrame:
    """(driver, lap, stint, compound, pit_in_s, pit_out_s[, lap_time_s]) rows,
    in FastF1's Laps column names. lap_time defaults to 90s."""
    records = []
    for row in rows:
        driver, lap, stint, compound, pit_in, pit_out = row[:6]
        lap_time = row[6] if len(row) > 6 else 90.0
        records.append(
            {
                "Driver": driver,
                "LapNumber": float(lap),
                "Stint": float(stint),
                "Compound": compound,
                "TyreLife": float(lap),
                "LapTime": pd.NaT if lap_time is None else _t(lap_time),
                "PitInTime": pd.NaT if pit_in is None else _t(pit_in),
                "PitOutTime": pd.NaT if pit_out is None else _t(pit_out),
            }
        )
    return pd.DataFrame(records)


def _status(*rows: tuple[float, str]) -> pd.DataFrame:
    return pd.DataFrame([{"Time": _t(t), "Status": s} for t, s in rows])


# A lap-1 red flag shaped like 2024 Monaco (docs: normalize_pit_stops):
# session Aborted 3362 -> Started 5754; track Red 3362 -> AllClear 5258.
RED_FLAG_SESSION_STATUS = _status((3305.0, "Started"), (3362.0, "Aborted"), (5754.0, "Started"))
RED_FLAG_TRACK_STATUS = _status((49.0, "1"), (3362.0, "5"), (5258.0, "1"))
NO_RED_FLAG_STATUS = _status((0.0, "Started"))
NO_RED_FLAG_TRACK = _status((0.0, "1"))

# LEC: entered under the red flag (not a stop), then one genuine stop on lap 10.
# BOT: genuine stop on lap 1 whose pit-lane interval spans the red flag's
# start (interrupted -> kept, null duration), then a genuine stop on lap 10.
RED_FLAG_LAPS = _laps(
    ("LEC", 1, 1, "MEDIUM", 3405.0, None),
    ("LEC", 2, 2, "HARD", None, 5763.0),
    ("LEC", 10, 2, "HARD", 6500.0, None),
    ("LEC", 11, 3, "HARD", None, 6522.0),
    ("BOT", 1, 1, "MEDIUM", 3350.0, None),
    ("BOT", 2, 2, "HARD", None, 5800.0),
    ("BOT", 10, 2, "HARD", 6510.0, None),
    ("BOT", 11, 3, "MEDIUM", None, 6533.0),
)


class _UnloadedStatusSession:
    """A FastF1-like session whose status attributes raise, as FastF1's
    DataNotLoadedError does."""

    def __init__(self, laps: pd.DataFrame) -> None:
        self.laps = laps

    @property
    def session_status(self) -> pd.DataFrame:
        raise RuntimeError("DataNotLoadedError: session_status")

    @property
    def track_status(self) -> pd.DataFrame:
        raise RuntimeError("DataNotLoadedError: track_status")


def _ff1_session(
    laps: pd.DataFrame,
    session_status: pd.DataFrame = NO_RED_FLAG_STATUS,
    track_status: pd.DataFrame = NO_RED_FLAG_TRACK,
) -> SimpleNamespace:
    return SimpleNamespace(laps=laps, session_status=session_status, track_status=track_status)


def _write_session_dir(
    processed: Path,
    lap_keys: list[tuple[str, int]],
    *,
    season: int = SEASON,
    event_name: str = EVENT,
    session_type: SessionType = SessionType.RACE,
    round_number: int = 8,
) -> RebuildTarget:
    session_id = make_session_id(season, event_name, session_type)
    event_slug = session_id[len(str(season)) + 1 : -(len(session_type.value) + 1)]
    session_dir = processed / str(season) / event_slug / session_type.value
    session_dir.mkdir(parents=True)
    pd.DataFrame(
        [
            {
                "session_id": session_id,
                "season": season,
                "event_name": event_name,
                "round_number": round_number,
                "location": "",
                "country": "",
                "session_type": session_type.value,
                "session_date": None,
            }
        ]
    ).to_parquet(session_dir / "session.parquet", index=False)
    pd.DataFrame(
        {"driver_id": [d for d, _ in lap_keys], "lap_number": [n for _, n in lap_keys]}
    ).to_parquet(session_dir / "laps.parquet", index=False)
    return RebuildTarget(
        season=season,
        event_name=event_name,
        round_number=round_number,
        session_type=session_type,
        session_id=session_id,
        processed_dir=session_dir,
    )


def _keys(laps: pd.DataFrame) -> list[tuple[str, int]]:
    return [(str(d), int(n)) for d, n in zip(laps["Driver"], laps["LapNumber"], strict=True)]


class FakeLoader:
    def __init__(self, sessions: dict[str, Any]) -> None:
        self.sessions = sessions
        self.loaded: list[str] = []

    def load(self, target: RebuildTarget) -> Any:
        self.loaded.append(target.session_id)
        value = self.sessions[target.session_id]
        if isinstance(value, BaseException):
            raise value
        return value


# --- In-memory stand-in for PostgreSQL -------------------------------------------------------


class FakeDatabase:
    """Models exactly the statements the rebuild issues, keyed on the real
    primary keys, with a transaction that restores both tables on error."""

    def __init__(self, name: str = "pitwall") -> None:
        self.name = name
        self.stints: dict[tuple[str, str, int], dict[str, Any]] = {}
        self.pit_stops: dict[tuple[str, str, int], dict[str, Any]] = {}
        self.columns = {
            "stints": set(Stint.model_fields),
            "pit_stops": set(PitStop.model_fields),
        }
        self.migrations = {"0001_create_stints.sql", "0002_create_pit_stops.sql"}
        self.fail_on: Callable[[str, dict[str, Any]], bool] | None = None
        self.statements: list[str] = []


class FakeCursor:
    def __init__(self, db: FakeDatabase) -> None:
        self.db = db
        self._rows: list[tuple[Any, ...]] = []

    def __enter__(self) -> "FakeCursor":
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        db, p = self.db, params or {}
        db.statements.append(sql)
        if db.fail_on is not None and db.fail_on(sql, p):
            raise psycopg.OperationalError("injected failure")
        if sql == rrc._DELETE_SESSION_STINTS:
            db.stints = {k: v for k, v in db.stints.items() if k[0] != p["session_id"]}
        elif sql == _UPSERT_STINT:
            db.stints[(p["session_id"], p["driver_id"], p["stint_number"])] = dict(p)
        elif sql == _DELETE_SESSION_PIT_STOPS:
            db.pit_stops = {k: v for k, v in db.pit_stops.items() if k[0] != p["session_id"]}
        elif sql == _INSERT_PIT_STOP:
            key = (p["session_id"], p["driver_id"], p["stop_number"])
            if key in db.pit_stops:
                raise psycopg.IntegrityError(f"duplicate key {key}")
            db.pit_stops[key] = dict(p)
        elif sql == rrc._SELECT_CURRENT_DATABASE:
            self._rows = [(db.name,)]
        elif sql == rrc._SELECT_TABLE_COLUMNS:
            self._rows = [(t, c) for t, cols in db.columns.items() for c in cols]
        elif sql == rrc._SELECT_APPLIED_MIGRATIONS:
            self._rows = [(m,) for m in db.migrations]
        elif sql in (rrc._COUNT_STINTS_BY_SESSION, rrc._COUNT_PIT_STOPS_BY_SESSION):
            table = db.stints if sql == rrc._COUNT_STINTS_BY_SESSION else db.pit_stops
            counts: dict[str, int] = {}
            for session_id, _, _ in table:
                if session_id in p["session_ids"]:
                    counts[session_id] = counts.get(session_id, 0) + 1
            self._rows = list(counts.items())
        else:
            raise AssertionError(f"unexpected SQL: {sql}")

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)


class FakeConnection:
    def __init__(self, db: FakeDatabase) -> None:
        self.db = db
        self.autocommit = True
        self.transactions = 0

    @contextmanager
    def transaction(self) -> Iterator[None]:
        self.transactions += 1
        snapshot = (dict(self.db.stints), dict(self.db.pit_stops))
        try:
            yield
        except BaseException:
            self.db.stints, self.db.pit_stops = snapshot
            raise

    def cursor(self, **_: Any) -> FakeCursor:
        return FakeCursor(self.db)


def _conn(db: FakeDatabase) -> Any:
    return FakeConnection(db)


def _fake_connect(db: FakeDatabase) -> Callable[[str], Any]:
    @contextmanager
    def connect(_url: str) -> Iterator[Any]:
        yield _conn(db)

    return connect


def _result(
    session_id: str, n_stints: int, n_stops: int, *, null_durations: int = 0
) -> rrc.SessionResult:
    target = RebuildTarget(SEASON, EVENT, 8, SessionType.RACE, session_id, Path("/nonexistent"))
    stints = [
        Stint(
            session_id=session_id,
            driver_id="VER",
            stint_number=i,
            compound="HARD",
            start_lap=i * 10,
            end_lap=i * 10 + 9,
            tyre_life_at_start=0,
        )
        for i in range(1, n_stints + 1)
    ]
    stops = [
        PitStop(
            session_id=session_id,
            driver_id="VER",
            stop_number=i,
            lap_number=i * 10 + 9,
            pit_lane_time_seconds=None if i <= null_durations else 22.0,
        )
        for i in range(1, n_stops + 1)
    ]
    return rrc.SessionResult(target, stints, stops, n_stops, [], True)


def _rows_for(table: dict[tuple[str, str, int], dict[str, Any]], session_id: str) -> list[Any]:
    return sorted(k for k in table if k[0] == session_id)


# --- Fixtures ------------------------------------------------------------------------------


@pytest.fixture
def processed(tmp_path: Path) -> Path:
    path = tmp_path / "processed"
    path.mkdir()
    return path


@pytest.fixture
def source_cache(tmp_path: Path) -> Path:
    path = tmp_path / "source_cache"
    path.mkdir()
    return path


def _tree_digest(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _one_session_inventory(processed: Path) -> tuple[RebuildTarget, FakeLoader]:
    target = _write_session_dir(processed, _keys(RED_FLAG_LAPS))
    session = _ff1_session(RED_FLAG_LAPS, RED_FLAG_SESSION_STATUS, RED_FLAG_TRACK_STATUS)
    return target, FakeLoader({target.session_id: session})


def _matching_expectations(stints: int, pit_stops: int, pre_h1: int) -> Expectations:
    return Expectations(
        by_season={
            "sessions": {SEASON: 1},
            "stints": {SEASON: stints},
            "pit_stops": {SEASON: pit_stops},
            "pre_h1_pit_stops": {SEASON: pre_h1},
            "non_starter_rows": {SEASON: 0},
        },
        totals={"sessions": 1, "stints": stints, "pit_stops": pit_stops},
    )


# The RED_FLAG_LAPS session: 6 stints (LEC 1-3, BOT 1-3), 3 genuine stops
# (LEC lap 10, BOT laps 1 and 10), 4 pit-lane entries before H1.
RED_FLAG_EXPECTATIONS = _matching_expectations(stints=6, pit_stops=3, pre_h1=4)


WRITE_ARGS = (
    "--write",
    "--database-url",
    "postgresql://u:p@localhost:5432/pitwall",
    "--confirm-database",
    "pitwall",
)


def _cli(processed: Path, source_cache: Path, *extra: str) -> list[str]:
    return [
        "--all-seasons",
        "--fastf1-cache-dir",
        str(source_cache),
        "--processed-dir",
        str(processed),
        *extra,
    ]


# --- 1, 2: dry run ---------------------------------------------------------------------------


def test_dry_run_never_connects_to_a_database(
    processed: Path, source_cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _forbidden(*_: Any, **__: Any) -> Any:
        raise AssertionError("dry run attempted a database connection")

    monkeypatch.setattr(psycopg, "connect", _forbidden)
    monkeypatch.setattr(rrc, "_connect", _forbidden)
    _, loader = _one_session_inventory(processed)

    code = rrc.run(
        _cli(processed, source_cache, "--dry-run"),
        loader=loader,
        expectations=RED_FLAG_EXPECTATIONS,
    )

    assert code == 0


def test_dry_run_writes_no_files(
    processed: Path, source_cache: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, loader = _one_session_inventory(processed)
    (source_cache / "marker.ff1pkl").write_bytes(b"cache")
    monkeypatch.chdir(tmp_path)
    before = _tree_digest(tmp_path)

    rrc.run(
        _cli(processed, source_cache, "--dry-run"),
        loader=loader,
        expectations=RED_FLAG_EXPECTATIONS,
    )

    assert _tree_digest(tmp_path) == before


def test_dry_run_reports_counts_and_pass_verdict(
    processed: Path, source_cache: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, loader = _one_session_inventory(processed)

    code = rrc.run(
        _cli(processed, source_cache, "--dry-run"),
        loader=loader,
        expectations=RED_FLAG_EXPECTATIONS,
    )

    out = capsys.readouterr().out
    assert code == 0
    assert "[ok  ] 2024 stints: expected 6, got 6" in out
    assert "[ok  ] 2024 pit_stops: expected 3, got 3" in out
    assert "[ok  ] total pit_stops: expected 3, got 3" in out
    assert "VERDICT: PASS" in out


def test_dry_run_fails_when_a_target_count_is_missed(
    processed: Path, source_cache: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, loader = _one_session_inventory(processed)

    code = rrc.run(
        _cli(processed, source_cache, "--dry-run"),
        loader=loader,
        expectations=_matching_expectations(stints=6, pit_stops=4, pre_h1=4),
    )

    out = capsys.readouterr().out
    assert code == 1
    assert "[FAIL] 2024 pit_stops: expected 4, got 3" in out
    assert "VERDICT: FAIL" in out


def test_default_expectations_carry_the_investigation_targets() -> None:
    by_season = rrc.DEFAULT_EXPECTATIONS.by_season
    assert sum(by_season["stints"].values()) == rrc.EXPECTED_TOTALS["stints"] == 54_148
    assert sum(by_season["pit_stops"].values()) == rrc.EXPECTED_TOTALS["pit_stops"] == 46_673
    assert sum(by_season["pre_h1_pit_stops"].values()) == 50_842
    assert sum(by_season["sessions"].values()) == 704
    assert sum(by_season["non_starter_rows"].values()) == 19


def test_single_session_selection_gets_no_count_checks(processed: Path) -> None:
    target, loader = _one_session_inventory(processed)
    _write_session_dir(processed, [("VER", 1)], session_type=SessionType.QUALIFYING)
    all_targets = discover_sessions(processed)

    report = compute_all([target], loader)
    rrc.add_target_checks(report, all_targets, [target], RED_FLAG_EXPECTATIONS)

    assert report.checks == []
    assert report.passed


# --- 3, 4: write-mode gating and database identity ----------------------------------------------


@pytest.mark.parametrize(
    "extra",
    [
        ["--write"],
        ["--write", "--database-url", "postgresql://u:p@localhost:5432/pitwall"],
        ["--write", "--confirm-database", "pitwall"],
        [
            "--write",
            "--database-url",
            "postgresql://u:p@localhost:5432/pitwall_test",
            "--confirm-database",
            "pitwall",
        ],
        ["--dry-run", "--write"],
    ],
)
def test_write_mode_requires_explicit_matching_confirmation(
    processed: Path, source_cache: Path, extra: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rrc, "_connect", lambda *_: pytest.fail("must not connect"))

    with pytest.raises(SystemExit) as exc:
        rrc.run(_cli(processed, source_cache, *extra), loader=FakeLoader({}))

    assert exc.value.code == 2  # argparse usage error, before anything runs


def test_wrong_database_identity_is_rejected() -> None:
    with pytest.raises(SafetyError, match="pitwall_test"):
        verify_database_identity(_conn(FakeDatabase("pitwall_test")), "pitwall")


def test_unmigrated_database_is_rejected() -> None:
    db = FakeDatabase()
    db.columns = {}
    with pytest.raises(SafetyError, match="run migrations first"):
        verify_database_identity(_conn(db), "pitwall")

    db = FakeDatabase()
    db.migrations = {"0001_create_stints.sql"}
    with pytest.raises(SafetyError, match="0002_create_pit_stops.sql"):
        verify_database_identity(_conn(db), "pitwall")


def test_write_mode_end_to_end_refuses_wrong_identity_and_writes_nothing(
    processed: Path, source_cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = FakeDatabase("postgres")
    monkeypatch.setattr(rrc, "_connect", _fake_connect(db))
    _, loader = _one_session_inventory(processed)
    argv = _cli(
        processed,
        source_cache,
        "--write",
        "--database-url",
        "postgresql://u:p@localhost:5432/pitwall",
        "--confirm-database",
        "pitwall",
    )

    with pytest.raises(SafetyError):
        rrc.run(argv, loader=loader, expectations=RED_FLAG_EXPECTATIONS)

    assert db.stints == {} and db.pit_stops == {}


def test_write_mode_end_to_end_writes_and_verifies(
    processed: Path, source_cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = FakeDatabase("pitwall")
    monkeypatch.setattr(rrc, "_connect", _fake_connect(db))
    target, loader = _one_session_inventory(processed)
    argv = _cli(
        processed,
        source_cache,
        "--write",
        "--database-url",
        "postgresql://u:p@localhost:5432/pitwall",
        "--confirm-database",
        "pitwall",
    )

    code = rrc.run(argv, loader=loader, expectations=RED_FLAG_EXPECTATIONS)

    assert code == 0
    assert len(_rows_for(db.stints, target.session_id)) == 6
    assert len(_rows_for(db.pit_stops, target.session_id)) == 3


def test_replace_refuses_a_non_autocommit_connection() -> None:
    conn = _conn(FakeDatabase())
    conn.autocommit = False
    with pytest.raises(SafetyError, match="autocommit"):
        replace_session_rows(conn, _result("s1", 1, 1))


# --- 5: offline cache configuration ---------------------------------------------------------------


def _fake_cache_session(source_cache: Path) -> Path:
    session_dir = source_cache / "2024" / "2024-05-26_Monaco_Grand_Prix" / "2024-05-26_Race"
    session_dir.mkdir(parents=True)
    for name in ("_extended_timing_data", "timing_app_data", "session_status_data",
                 "track_status_data", "driver_info", "session_info", "car_data",
                 "position_data"):  # fmt: skip
        (session_dir / f"{name}.ff1pkl").write_bytes(name.encode())
    (source_cache / "fastf1_http_cache.sqlite").write_bytes(b"real http cache")
    return session_dir


@pytest.fixture
def isolated_fastf1_cache_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Restore FastF1's class-level cache configuration after the test."""
    for attr in ("_CACHE_DIR", "_requests_session_cached", "_IGNORE_VERSION", "_FORCE_RENEW"):
        monkeypatch.setattr(fastf1.Cache, attr, getattr(fastf1.Cache, attr, None), raising=False)


@pytest.mark.usefixtures("isolated_fastf1_cache_state")
def test_loader_enables_offline_mode_on_a_private_work_cache_only(
    source_cache: Path, tmp_path: Path
) -> None:
    """Real FastF1 Cache calls, pointed only at a temporary work directory."""
    _fake_cache_session(source_cache)
    before = _tree_digest(source_cache)
    work_parent = tmp_path / "work"
    work_parent.mkdir()

    with OfflineCacheCopyLoader(source_cache, work_parent=work_parent) as loader:
        work_dir = loader.work_dir
        assert work_dir.parent == work_parent.resolve()
        assert fastf1.Cache._CACHE_DIR == str(work_dir)
        assert fastf1.Cache._requests_session_cached.settings.only_if_cached is True

    assert not work_dir.exists()
    assert _tree_digest(source_cache) == before  # the source HTTP cache was never opened


def test_loader_fails_closed_when_offline_mode_did_not_take_effect(
    source_cache: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fastf1.Cache, "enable_cache", lambda *_a, **_k: None)
    monkeypatch.setattr(fastf1.Cache, "offline_mode", lambda *_a, **_k: None)
    monkeypatch.setattr(fastf1.Cache, "_requests_session_cached", None, raising=False)
    work_parent = tmp_path / "work"
    work_parent.mkdir()

    with pytest.raises(SafetyError, match="offline mode"):
        with OfflineCacheCopyLoader(source_cache, work_parent=work_parent):
            pass

    assert list(work_parent.iterdir()) == []  # the half-made work cache was removed


@pytest.mark.parametrize("inside", ["source", "data"])
def test_loader_refuses_a_work_dir_inside_the_source_cache_or_data(
    source_cache: Path, inside: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    enabled: list[str] = []
    monkeypatch.setattr(fastf1.Cache, "enable_cache", lambda d, **_: enabled.append(d))
    parent = source_cache / "sub" if inside == "source" else rrc._DATA_DIR / "anything"

    with pytest.raises(SafetyError, match="must be outside"):
        with OfflineCacheCopyLoader(source_cache, work_parent=parent):
            pass

    assert enabled == []
    assert not parent.exists()


def test_loader_refuses_a_missing_source_cache_and_never_creates_it(tmp_path: Path) -> None:
    missing = tmp_path / "no_cache"
    with pytest.raises(SafetyError, match="does not exist"):
        with OfflineCacheCopyLoader(missing):
            pass
    assert not missing.exists()


def _patched_offline(monkeypatch: pytest.MonkeyPatch, calls: list[tuple[str, Any]]) -> None:
    settings = SimpleNamespace(only_if_cached=False)

    def enable_cache(path: str, **_: Any) -> None:
        calls.append(("enable_cache", path))
        settings.only_if_cached = False  # enable_cache() resets the session, like FastF1

    def offline_mode(enabled: bool) -> None:
        calls.append(("offline_mode", enabled))
        settings.only_if_cached = enabled

    monkeypatch.setattr(fastf1.Cache, "enable_cache", enable_cache)
    monkeypatch.setattr(fastf1.Cache, "offline_mode", offline_mode)
    monkeypatch.setattr(
        fastf1.Cache,
        "_requests_session_cached",
        SimpleNamespace(settings=settings),
        raising=False,
    )


def test_loader_copies_only_timing_pickles_and_cleans_up(
    processed: Path, source_cache: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, Any]] = []
    _patched_offline(monkeypatch, calls)
    _fake_cache_session(source_cache)
    before = _tree_digest(source_cache)
    target = _write_session_dir(processed, [("VER", 1)])
    seen: dict[str, Any] = {}

    class FakeSession:
        def __init__(self, event: Any, name: str, f1_api_support: bool) -> None:
            seen["name"] = name
            seen["event_name"] = event["EventName"]

        def load(self, **kwargs: Any) -> None:
            work_session = next(Path(seen["work"]).rglob("*_Race"))
            seen["files"] = sorted(p.name for p in work_session.iterdir())
            seen["load_kwargs"] = kwargs

    monkeypatch.setattr(fastf1.core, "Session", FakeSession)
    work_parent = tmp_path / "work"
    work_parent.mkdir()

    with OfflineCacheCopyLoader(source_cache, work_parent=work_parent) as loader:
        seen["work"] = loader.work_dir
        loader.load(target)
        assert list(loader.work_dir.iterdir()) == []  # per-session copies removed

    assert calls == [("enable_cache", str(seen["work"])), ("offline_mode", True)]
    assert seen["name"] == "Race" and seen["event_name"] == "Monaco Grand Prix"
    assert "car_data.ff1pkl" not in seen["files"] and "position_data.ff1pkl" not in seen["files"]
    assert "_extended_timing_data.ff1pkl" in seen["files"]
    assert seen["load_kwargs"] == {
        "laps": True,
        "telemetry": False,
        "weather": False,
        "messages": True,
    }
    assert _tree_digest(source_cache) == before


def test_fastf1_exit_on_missing_offline_data_becomes_a_rejection(
    processed: Path, source_cache: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patched_offline(monkeypatch, [])
    _fake_cache_session(source_cache)
    target = _write_session_dir(processed, [("VER", 1)])

    class ExitingSession:
        def __init__(self, *_: Any, **__: Any) -> None:
            pass

        def load(self, **_: Any) -> None:
            raise SystemExit(None)  # what FastF1's cache layer does offline on a miss

    monkeypatch.setattr(fastf1.core, "Session", ExitingSession)
    work_parent = tmp_path / "work"
    work_parent.mkdir()

    with OfflineCacheCopyLoader(source_cache, work_parent=work_parent) as loader:
        report = compute_all([target], loader)

    assert report.results == []
    assert report.rejected[0][0] == target.session_id
    assert "could not load offline data" in report.rejected[0][1]


def test_missing_cache_session_directory_is_a_rejection(
    processed: Path, source_cache: Path
) -> None:
    target = _write_session_dir(processed, [("VER", 1)], session_type=SessionType.PRACTICE_1)
    _fake_cache_session(source_cache)  # has the Race only

    with pytest.raises(SessionRejectedError, match="exactly one"):
        rrc.find_cache_session_dir(source_cache, target)


def test_2023_sprint_shootout_cache_dir_maps_to_sprint_qualifying(
    processed: Path, source_cache: Path
) -> None:
    target = _write_session_dir(
        processed, [("VER", 1)], season=2023, event_name="Azerbaijan Grand Prix",
        session_type=SessionType.SPRINT_QUALIFYING,
    )  # fmt: skip
    session_dir = source_cache / "2023" / "2023-04-30_Azerbaijan_Grand_Prix"
    (session_dir / "2023-04-29_Sprint_Shootout").mkdir(parents=True)
    (session_dir / "2023-04-29_Sprint").mkdir()

    found = rrc.find_cache_session_dir(source_cache, target)

    assert found.name == "2023-04-29_Sprint_Shootout"


# --- 6, 7: lap-key reconciliation -----------------------------------------------------------------


def test_parquet_lap_missing_from_fastf1_aborts_the_session() -> None:
    laps = _laps(("VER", 1, 1, "SOFT", None, None), ("VER", 2, 1, "SOFT", None, None))
    with pytest.raises(SessionRejectedError, match="absent from FastF1"):
        reconcile_lap_keys(laps, {("VER", 1), ("VER", 2), ("VER", 3)})


def test_unexplained_extra_fastf1_lap_aborts_the_session() -> None:
    laps = _laps(("VER", 1, 1, "SOFT", None, None), ("VER", 2, 1, "SOFT", None, None))
    with pytest.raises(SessionRejectedError, match="not non-starter"):
        reconcile_lap_keys(laps, {("VER", 1)})


def test_lap_key_mismatch_rejects_only_that_session(processed: Path) -> None:
    good = _write_session_dir(processed, _keys(RED_FLAG_LAPS))
    bad = _write_session_dir(
        processed, [("VER", 1), ("VER", 2)], session_type=SessionType.QUALIFYING
    )
    loader = FakeLoader(
        {
            good.session_id: _ff1_session(RED_FLAG_LAPS),
            bad.session_id: _ff1_session(_laps(("VER", 1, 1, "SOFT", None, None))),
        }
    )

    report = compute_all([good, bad], loader)

    assert [r.target.session_id for r in report.results] == [good.session_id]
    assert [sid for sid, _ in report.rejected] == [bad.session_id]
    assert not report.passed


def test_non_starter_lap_one_row_is_excluded_and_reported(processed: Path) -> None:
    """Like SAI at the 2020 Belgian GP: FastF1 (without Ergast results) keeps
    a timeless lap-1 row for a driver who never started; Parquet has no laps
    for him. It must not become a one-lap stint."""
    started = _laps(("VER", 1, 1, "SOFT", None, None), ("VER", 2, 1, "SOFT", None, None))
    non_starter = _laps(("SAI", 1, 1, "SOFT", None, None, None))
    target = _write_session_dir(processed, _keys(started))

    result = compute_session(target, _ff1_session(pd.concat([started, non_starter])))

    assert result.non_starter_keys == [("SAI", 1)]
    assert {s.driver_id for s in result.stints} == {"VER"}
    assert len(result.stints) == 1


@pytest.mark.parametrize(
    "row, why",
    [
        (("VER", 3, 1, "SOFT", None, None, None), "not lap 1"),
        (("SAI", 1, 1, "SOFT", None, None, 95.0), "has a lap time"),
        (("SAI", 1, 1, "SOFT", 3000.0, None, None), "has a pit-in time"),
        (("SAI", 1, 1, "SOFT", None, 3000.0, None), "has a pit-out time"),
    ],
)
def test_lookalike_rows_are_not_treated_as_non_starters(row: tuple[Any, ...], why: str) -> None:
    started = _laps(("VER", 1, 1, "SOFT", None, None), ("VER", 2, 1, "SOFT", None, None))
    with pytest.raises(SessionRejectedError, match="not non-starter"):
        reconcile_lap_keys(pd.concat([started, _laps(row)]), set(_keys(started)))


def test_lap_one_row_for_a_driver_with_parquet_laps_is_not_a_non_starter() -> None:
    """A timeless lap 1 for a driver who did run laps is a real data gap,
    not a non-starter -- reject rather than drop it."""
    laps = _laps(("VER", 1, 1, "SOFT", None, None, None), ("VER", 2, 1, "SOFT", None, None))
    with pytest.raises(SessionRejectedError, match="not non-starter"):
        reconcile_lap_keys(laps, {("VER", 2)})


def test_duplicate_or_numberless_fastf1_laps_abort_the_session() -> None:
    laps = _laps(("VER", 1, 1, "SOFT", None, None), ("VER", 1, 1, "SOFT", None, None))
    with pytest.raises(SessionRejectedError, match="duplicate"):
        reconcile_lap_keys(laps, {("VER", 1)})

    laps = _laps(("VER", 1, 1, "SOFT", None, None))
    laps.loc[0, "LapNumber"] = float("nan")
    with pytest.raises(SessionRejectedError, match="no LapNumber"):
        reconcile_lap_keys(laps, {("VER", 1)})


# --- 8, 9, 10: H1 behaviour across session types ---------------------------------------------


@pytest.mark.parametrize(
    "session_type",
    [
        SessionType.PRACTICE_1,
        SessionType.PRACTICE_2,
        SessionType.PRACTICE_3,
        SessionType.QUALIFYING,
        SessionType.SPRINT_QUALIFYING,
        SessionType.SPRINT,
        SessionType.RACE,
    ],
)
def test_h1_is_applied_identically_for_every_session_type(
    processed: Path, session_type: SessionType
) -> None:
    """H1 keys only on status evidence, never on session type: a red flag in
    practice or qualifying sends the field to the pit lane exactly as in a
    race, and those entries are not pit stops."""
    target = _write_session_dir(processed, _keys(RED_FLAG_LAPS), session_type=session_type)

    result = compute_session(
        target, _ff1_session(RED_FLAG_LAPS, RED_FLAG_SESSION_STATUS, RED_FLAG_TRACK_STATUS)
    )

    stops = sorted((p.driver_id, p.stop_number, p.lap_number) for p in result.pit_stops)
    # LEC's lap-1 entry (inside the red flag) is gone; the rest are genuine.
    assert stops == [("BOT", 1, 1), ("BOT", 2, 10), ("LEC", 1, 10)]
    assert result.pre_h1_pit_stop_count == 4
    # The tyre change made under the red flag is still a stint.
    assert [(s.stint_number, s.start_lap) for s in result.stints if s.driver_id == "LEC"] == [
        (1, 1),
        (2, 2),
        (3, 11),
    ]


def test_interrupted_genuine_stop_keeps_a_null_duration(processed: Path) -> None:
    target = _write_session_dir(processed, _keys(RED_FLAG_LAPS))

    result = compute_session(
        target, _ff1_session(RED_FLAG_LAPS, RED_FLAG_SESSION_STATUS, RED_FLAG_TRACK_STATUS)
    )

    durations = {(p.driver_id, p.lap_number): p.pit_lane_time_seconds for p in result.pit_stops}
    # BOT entered at 3350s, the red flag came at 3362s, he left at 5800s:
    # the true pit-lane time is unknowable, so None -- not 2450s.
    assert durations[("BOT", 1)] is None
    assert durations[("BOT", 10)] == pytest.approx(23.0)
    assert durations[("LEC", 10)] == pytest.approx(22.0)


def test_stop_numbers_are_contiguous_across_a_red_flag(processed: Path) -> None:
    target = _write_session_dir(processed, _keys(RED_FLAG_LAPS))

    result = compute_session(
        target, _ff1_session(RED_FLAG_LAPS, RED_FLAG_SESSION_STATUS, RED_FLAG_TRACK_STATUS)
    )

    for driver in ("LEC", "BOT"):
        numbers = [p.stop_number for p in result.pit_stops if p.driver_id == driver]
        assert numbers == list(range(1, len(numbers) + 1))


def test_red_flag_only_session_yields_an_empty_stop_list(processed: Path) -> None:
    """Like the 2021 Belgian GP: every pit-lane entry was a suspension entry."""
    laps = _laps(
        ("VER", 1, 1, "INTERMEDIATE", 3400.0, None), ("VER", 2, 1, "INTERMEDIATE", None, 5760.0)
    )
    target = _write_session_dir(processed, _keys(laps))

    result = compute_session(
        target, _ff1_session(laps, RED_FLAG_SESSION_STATUS, RED_FLAG_TRACK_STATUS)
    )

    assert result.pit_stops == []
    assert result.pre_h1_pit_stop_count == 1


def test_missing_status_data_keeps_the_provider_warning_and_fallback(
    processed: Path, caplog: pytest.LogCaptureFixture
) -> None:
    target = _write_session_dir(processed, _keys(RED_FLAG_LAPS))

    with caplog.at_level(logging.WARNING):
        result = compute_session(target, _UnloadedStatusSession(RED_FLAG_LAPS))

    assert "red-flag suspensions cannot be identified" in caplog.text
    assert not result.status_data_available
    assert len(result.pit_stops) == result.pre_h1_pit_stop_count == 4


def test_session_view_passes_status_through_but_replaces_laps() -> None:
    laps = _laps(("VER", 1, 1, "SOFT", None, None))
    view = rrc._SessionWithLaps(_ff1_session(RED_FLAG_LAPS, RED_FLAG_SESSION_STATUS), laps)
    assert view.laps is laps
    assert view.session_status is RED_FLAG_SESSION_STATUS


# --- 11, 12, 13: per-session atomic replacement --------------------------------------------------


def test_empty_pit_stop_list_replaces_the_sessions_existing_rows() -> None:
    db = FakeDatabase()
    replace_session_rows(_conn(db), _result("s1", 2, 3))
    replace_session_rows(_conn(db), _result("other", 1, 1))

    replace_session_rows(_conn(db), _result("s1", 2, 0))

    assert _rows_for(db.pit_stops, "s1") == []
    assert len(_rows_for(db.pit_stops, "other")) == 1  # other sessions untouched
    assert len(_rows_for(db.stints, "s1")) == 2


@pytest.mark.parametrize("failing_sql", ["stint", "pit_stop"])
def test_stints_and_pit_stops_roll_back_together(failing_sql: str) -> None:
    db = FakeDatabase()
    conn = _conn(db)
    replace_session_rows(conn, _result("s1", 3, 3))
    before = (dict(db.stints), dict(db.pit_stops))
    target_sql = _UPSERT_STINT if failing_sql == "stint" else _INSERT_PIT_STOP
    db.fail_on = lambda sql, params: (
        sql == target_sql and params.get("stint_number", params.get("stop_number")) == 2
    )

    with pytest.raises(psycopg.OperationalError):
        replace_session_rows(conn, _result("s1", 2, 2))

    assert (db.stints, db.pit_stops) == before  # neither table changed


def test_rerunning_a_session_leaves_no_duplicates_or_stale_rows() -> None:
    db = FakeDatabase()
    conn = _conn(db)
    replace_session_rows(conn, _result("s1", 3, 2))
    replace_session_rows(conn, _result("s1", 3, 2))
    assert len(_rows_for(db.stints, "s1")) == 3
    assert len(_rows_for(db.pit_stops, "s1")) == 2

    # Fewer stints and stops than before (the case write_stints' upsert-only
    # behaviour would leave stale stint 3 behind for).
    replace_session_rows(conn, _result("s1", 2, 1))

    assert _rows_for(db.stints, "s1") == [("s1", "VER", 1), ("s1", "VER", 2)]
    assert _rows_for(db.pit_stops, "s1") == [("s1", "VER", 1)]


def test_each_session_is_its_own_transaction() -> None:
    db = FakeDatabase()
    conn = _conn(db)

    write_all(conn, [_result("s1", 1, 1), _result("s2", 1, 1)])

    assert conn.transactions == 2


def test_rows_for_another_session_are_refused_before_any_sql() -> None:
    db = FakeDatabase()
    result = _result("s1", 1, 1)
    result.pit_stops.append(
        PitStop(session_id="s2", driver_id="VER", stop_number=9, lap_number=1,
                pit_lane_time_seconds=None)
    )  # fmt: skip

    with pytest.raises(ValueError, match="other sessions"):
        replace_session_rows(_conn(db), result)

    assert db.statements == []


# --- 14, 15: failures are never successes, and are retryable --------------------------------------


def test_a_failed_session_fails_the_run_and_blocks_all_writes(
    processed: Path, source_cache: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    connected: list[str] = []
    monkeypatch.setattr(rrc, "_connect", lambda url: connected.append(url))
    good = _write_session_dir(processed, _keys(RED_FLAG_LAPS))
    bad = _write_session_dir(processed, [("VER", 1)], session_type=SessionType.QUALIFYING)
    loader = FakeLoader(
        {
            good.session_id: _ff1_session(RED_FLAG_LAPS),
            bad.session_id: RuntimeError("corrupt pickle"),
        }
    )
    argv = _cli(processed, source_cache, *WRITE_ARGS)

    code = rrc.run(argv, loader=loader, expectations=RED_FLAG_EXPECTATIONS)

    out = capsys.readouterr().out
    assert code == 1
    assert connected == []  # validation failed, so no connection was ever opened
    assert f"REJECTED {bad.session_id}: RuntimeError: corrupt pickle" in out
    assert "sessions processed: 1, rejected: 1" in out
    assert "VERDICT: FAIL" in out


def test_a_database_error_propagates_and_is_not_swallowed() -> None:
    db = FakeDatabase()
    db.fail_on = lambda sql, _: sql == _INSERT_PIT_STOP

    with pytest.raises(psycopg.OperationalError):
        write_all(_conn(db), [_result("s1", 1, 1)])


def test_a_failed_session_write_can_be_retried_safely() -> None:
    db = FakeDatabase()
    conn = _conn(db)
    results = [_result("s1", 2, 2), _result("s2", 3, 2), _result("s3", 1, 1)]
    db.fail_on = lambda sql, params: sql == _INSERT_PIT_STOP and params["session_id"] == "s2"

    with pytest.raises(psycopg.OperationalError):
        write_all(conn, results)

    assert len(_rows_for(db.stints, "s1")) == 2  # committed before the failure
    assert _rows_for(db.stints, "s2") == [] and _rows_for(db.pit_stops, "s2") == []  # rolled back
    assert _rows_for(db.stints, "s3") == []  # never attempted

    db.fail_on = None
    write_all(conn, results)  # retry the whole batch

    for result in results:
        sid = result.target.session_id
        assert len(_rows_for(db.stints, sid)) == len(result.stints)
        assert len(_rows_for(db.pit_stops, sid)) == len(result.pit_stops)


def test_read_back_mismatch_is_reported_as_a_failure() -> None:
    db = FakeDatabase()
    conn = _conn(db)
    result = _result("s1", 2, 2)
    replace_session_rows(conn, result)
    del db.stints[("s1", "VER", 2)]

    with pytest.raises(SafetyError, match="read-back"):
        rrc.verify_written_counts(conn, [result])


# --- Inventory -------------------------------------------------------------------------------


def test_inventory_rejects_a_session_id_that_disagrees_with_its_directory(processed: Path) -> None:
    target = _write_session_dir(processed, [("VER", 1)])
    renamed = target.processed_dir.parent.parent / "wrong_event"
    target.processed_dir.parent.rename(renamed)

    with pytest.raises(rrc.InventoryError, match="must all agree"):
        discover_sessions(processed)


def test_selection_by_season_and_session_id(processed: Path) -> None:
    a = _write_session_dir(processed, [("VER", 1)])
    b = _write_session_dir(processed, [("VER", 1)], season=2025)
    targets = discover_sessions(processed)

    assert rrc.select_targets(targets, seasons=[2025]) == [b]
    assert rrc.select_targets(targets, session_id=a.session_id) == [a]
    with pytest.raises(rrc.InventoryError):
        rrc.select_targets(targets, seasons=[1999])
    with pytest.raises(rrc.InventoryError):
        rrc.select_targets(targets, session_id="nope")


def test_module_never_writes_parquet() -> None:
    source = Path(rrc.__file__).read_text()
    assert "to_parquet" not in source
    assert "write_session_cache" not in source
    assert "load_session" not in source  # never the Parquet-writing ingestion path
