"""PostgreSQL writer for relational race-context data (stints, pit stops).

See docs/adr/0011-hybrid-storage-architecture.md. Called from ingest.py
after the existing Parquet write -- Parquet remains the source of truth
for telemetry/laps/sessions/drivers/track (ADR-0004, unchanged); this is a
second, independent, additive write for the two genuinely relational
entities PostgreSQL exists for. Stints are upserted (`ON CONFLICT ... DO
UPDATE`) on the natural composite key from pitwall_pipeline/migrations/;
pit stops are replaced per session (see `write_pit_stops`). Either way,
re-running ingestion for an already-ingested session never duplicates
rows.
"""

from typing import Any

from psycopg import Connection

from pitwall_pipeline.models import PitStop, Stint

_UPSERT_STINT = """
INSERT INTO stints (
    session_id, driver_id, stint_number, compound, start_lap, end_lap, tyre_life_at_start
)
VALUES (
    %(session_id)s, %(driver_id)s, %(stint_number)s, %(compound)s,
    %(start_lap)s, %(end_lap)s, %(tyre_life_at_start)s
)
ON CONFLICT (session_id, driver_id, stint_number) DO UPDATE SET
    compound = EXCLUDED.compound,
    start_lap = EXCLUDED.start_lap,
    end_lap = EXCLUDED.end_lap,
    tyre_life_at_start = EXCLUDED.tyre_life_at_start
"""

_DELETE_SESSION_PIT_STOPS = "DELETE FROM pit_stops WHERE session_id = %(session_id)s"

_INSERT_PIT_STOP = """
INSERT INTO pit_stops (session_id, driver_id, stop_number, lap_number, pit_lane_time_seconds)
VALUES (%(session_id)s, %(driver_id)s, %(stop_number)s, %(lap_number)s, %(pit_lane_time_seconds)s)
"""


def write_stints(conn: Connection[Any], stints: list[Stint]) -> None:
    """Upsert stints for one ingested session, keyed on (session_id, driver_id, stint_number)."""
    with conn.cursor() as cur:
        for stint in stints:
            cur.execute(_UPSERT_STINT, stint.model_dump())
    conn.commit()


def write_pit_stops(conn: Connection[Any], pit_stops: list[PitStop], *, session_id: str) -> None:
    """Replace one session's pit stops: delete every existing row for
    `session_id`, then insert `pit_stops`, in a single transaction.

    Replace, not upsert: re-ingesting a session can legitimately produce
    *fewer* stops than were stored before (e.g. after red-flag suspension
    entries stopped being recorded as stops), and an upsert would leave the
    old higher-numbered rows behind as stale data. `session_id` is explicit
    rather than inferred from `pit_stops` so that a session whose corrected
    list is empty (2021 Belgian GP: every stored stop was a suspension
    entry) still has its stale rows removed. Only that session's rows are
    touched; if any insert fails, the delete is rolled back with it.
    """
    mismatched = {stop.session_id for stop in pit_stops} - {session_id}
    if mismatched:
        raise ValueError(
            f"write_pit_stops for session {session_id!r} was given pit stops for "
            f"other sessions: {sorted(mismatched)}"
        )
    # conn.transaction() is the atomicity boundary: an exception inside it
    # rolls back the delete together with any inserts. (If the caller already
    # had a transaction open, this becomes a savepoint inside it.) The commit
    # afterwards keeps this function's "always commits" contract, matching
    # write_stints.
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(_DELETE_SESSION_PIT_STOPS, {"session_id": session_id})
        for pit_stop in pit_stops:
            cur.execute(_INSERT_PIT_STOP, pit_stop.model_dump())
    conn.commit()
