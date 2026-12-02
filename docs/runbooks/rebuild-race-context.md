# Runbook: rebuilding the race-context tables (`stints`, `pit_stops`)

`pipeline/pitwall_pipeline/rebuild_race_context.py` rebuilds the PostgreSQL `stints` and
`pit_stops` rows for sessions that are **already** in `data/processed/`, from the local FastF1 cache.
It never writes Parquet.

> **This tool replaces database rows.** In write mode, every selected session's stints and pit stops
> are deleted and re-inserted. Run it only with explicit approval, only against the database you
> intend to replace, and only after a dry run of the same selection has passed. It is not a routine
> maintenance command.

## When to use it — and when not to

Use it when the race-context rows for already-processed sessions must be re-derived, for example:

- the `pitwall` database (or its Docker volume) was lost and must be recreated from local data;
- a correction to how stints or pit stops are derived (such as the H1 red-flag rule in
  `docs/data-model.md`) must be applied to sessions that are already ingested.

Do **not** use it to:

- ingest a new session — use `pitwall_pipeline.ingest` (see the README);
- create or migrate the schema — it never does; run `pitwall_pipeline.migrate` first;
- change Parquet data — it never reads FastF1 telemetry or writes any Parquet file.

Why not just re-run ingestion: `ingest_session()` rewrites all five Parquet files before touching
PostgreSQL, and logs PostgreSQL errors as warnings instead of failing. This tool leaves Parquet
alone and fails loudly on any database error.

## How it works

1. **Inventory.** Every `<season>/<event>/<session_type>/` directory under the processed directory
   becomes a target. Each must contain `session.parquet` (exactly one row) and `laps.parquet`, and
   its `session_id` must agree three ways: the stored value, the id recomputed from its own fields,
   and the one implied by the directory path. Any disagreement, or a duplicate `session_id`, stops
   the run before anything is loaded.
2. **Offline, copy-only FastF1 access.** FastF1 is never pointed at your cache. For each session,
   the small timing pickles (`_extended_timing_data`, `timing_app_data`, `session_status_data`,
   `track_status_data`, `lap_count`, `driver_info`, `session_info`, `race_control_messages`) are
   *copied* into a private temporary work cache, and FastF1 loads them from there in offline mode.
   The source cache is only read by file copies; its HTTP-cache SQLite file is never opened. The
   work cache is deleted when the run ends. The tool refuses to start if offline mode isn't
   active, or if the work directory's parent is inside the FastF1 cache or the repository's
   `data/` directory. A session with no single matching cache directory, or whose offline data
   FastF1 can't load, is rejected.
3. **Lap-key reconciliation.** FastF1's (driver, lap) keys must equal the session's Parquet lap
   keys exactly. The only rows dropped are provable non-starter rows: lap 1, no lap time, no pit-in
   or pit-out time, from a driver with no laps at all in that session's Parquet. Anything else
   rejects the session — rows are never dropped to make counts match.
4. **Derivation.** Stints come from `normalize_stints()`. Pit stops come from the same code normal
   ingestion uses (`FastF1Provider._normalize_pit_stops()`), including the H1 red-flag rule and its
   warning when no status data exists.
5. **Validation, before any write.** Each session's stints must have unique
   `(driver, stint_number)` and `start_lap <= end_lap`, and each driver's pit stops must be numbered
   1..n. Then the expected-count checks run (next section). One rejected session or one failed check
   fails the whole run, and in write mode **no database connection is opened**.

## Expected-count checks

The tool carries the expected counts established for the December 2026 corpus
(`EXPECTED_*` constants in the module):

| | Total |
|---|---|
| Sessions | 704 |
| Stints | 54,148 |
| Pit stops (H1-corrected) | 46,673 |
| Pit stops before H1 | 50,842 |
| Non-starter rows removed | 19 |
| Sessions with no pit stops | 6 |
| Pit stops with unknown duration | 10,965 |
| Sessions without status data | 0 |

Which checks apply depends on the selection:

- **Each season selected in full** is checked against its per-season sessions, stints, pit stops,
  pre-H1 pit stops and non-starter rows. A season with no recorded expectation fails (expected
  `-1`) rather than being skipped.
- **The totals** are checked only when every processed session is selected.
- **A single session** (`--session-id`) gets no count checks.

> **If `data/processed/` has changed** since December 2026 (sessions added or re-ingested), season
> and full runs will fail their checks until the expected counts are deliberately updated in the
> module. That is intended: the counts are checked, never assumed.

## Command line

Run from `pipeline/`, in its environment (the same way the README runs other pipeline commands):

```sh
cd pipeline
uv run python -m pitwall_pipeline.rebuild_race_context <mode> <selection> --fastf1-cache-dir <path> [options]
```

| Option | Required | Meaning |
|---|---|---|
| `--dry-run` | one of these two | Load, derive, validate and report. Never opens a database connection. |
| `--write` | | The same, then — only if validation passed — write. |
| `--all-seasons` | one of these three | Every processed session. |
| `--season YEAR` | | One season; repeat the flag for several (`--season 2023 --season 2024`). |
| `--session-id ID` | | Exactly one session, e.g. `2024_monaco_grand_prix_race`. |
| `--fastf1-cache-dir PATH` | always | The source FastF1 cache. Only read by copying; never given to FastF1. |
| `--processed-dir PATH` | no | Default: the repository's `data/processed`. |
| `--work-dir-parent PATH` | no | Where the temporary work cache is created. Default: the system temp directory. Must be outside the FastF1 cache and `data/`. |
| `--database-url URL` | write only | Target database. |
| `--confirm-database NAME` | write only | The target database's name, typed out. |

The parser refuses (exit code 2):

- `--write` without **both** `--database-url` and `--confirm-database`;
- `--dry-run` with either of them;
- `--write` where the database named in `--database-url` differs from `--confirm-database`.

Exit codes: `0` only when the report's verdict is PASS (and, in write mode, everything was written
and read back); `1` when validation failed (nothing written); a safety, inventory or database error
ends the run with a traceback and a non-zero exit code.

## Procedure

### 1. Prepare

- Confirm which database you mean to replace and that it is the one in your URL. The tool checks
  the name you type; it can't know your intent.
- Apply migrations to that database if needed (`uv run python -m pitwall_pipeline.migrate`,
  using `PITWALL_DATABASE_URL`). The rebuild never creates or migrates anything.
- Take a backup of that database first (for example a custom-format `pg_dump`) and check it can be
  read. The tool itself makes no backup.
- Don't run ingestion at the same time: both write the same tables.

### 2. Dry run, smallest selection first

```sh
uv run python -m pitwall_pipeline.rebuild_race_context --dry-run \
    --fastf1-cache-dir ../data/fastf1_cache --session-id 2024_monaco_grand_prix_race
```

Then the full selection you intend to write:

```sh
uv run python -m pitwall_pipeline.rebuild_race_context --dry-run \
    --fastf1-cache-dir ../data/fastf1_cache --all-seasons
```

The log shows one line per session, either
`[i/n] <session_id>: N stints, N pit stops (pre-H1 N), N non-starter row(s)` or
`[i/n] REJECTED <session_id>: <reason>`. The report then prints, per season and in total:
`sessions`, `stints`, `pit_stops`, `pre_h1_pit_stops`, `non_starter_rows`,
`zero_pit_stop_sessions`, `null_pit_stop_durations`, `null_tyre_life_at_start` and
`sessions_without_status_data`. After that come the processed and rejected counts, each rejection
with its reason, every expected-count check as `[ok  ]` or `[FAIL]`, and finally
`VERDICT: PASS` or `VERDICT: FAIL`.

**Do not continue unless the dry run of the exact selection you will write ends `VERDICT: PASS`.**

### 3. Write

```sh
uv run python -m pitwall_pipeline.rebuild_race_context --write --all-seasons \
    --fastf1-cache-dir ../data/fastf1_cache \
    --database-url postgresql://pitwall:pitwall@localhost:5432/pitwall \
    --confirm-database pitwall
```

Write mode repeats the whole load and validation. Only if that passes does it connect, and then,
before writing anything, it requires that:

- the server's `current_database()` equals `--confirm-database`;
- the `stints` and `pit_stops` tables exist with exactly the expected columns;
- every migration file in `pitwall_pipeline/migrations/` is recorded in `schema_migrations`.

Then, for each selected session, **in one transaction**: delete that session's stints, insert its
stints, delete that session's pit stops, insert its pit stops. A failure in either table rolls back
both, for that session. Only selected sessions' rows are touched; there is no table-wide delete.
After all sessions are written, the per-session row counts are read back from the database and
compared with what was written; any difference fails the run.

### 4. Check the result

Read-only checks against the database you wrote:

- total `stints` and `pit_stops` rows, and distinct `session_id`s in `stints`, match the report's
  totals (for a full run: 54,148 / 46,673 / 704);
- spot checks: 2024 Monaco GP race has 7 pit stops; 2021 Belgian GP race has none (every stored stop
  there was a red-flag entry).

The backend reads these tables directly on each request (no caching), so no backend restart is
needed.

## Failure and retry

- **A rejected session or failed check** — nothing is written. Fix the cause (cache contents,
  processed data, or deliberately updated expectations) and run the dry run again.
- **A write failure** — that session's transaction is rolled back; sessions committed before it stay
  committed. The log says `Write FAILED for <session_id> after N of M session(s) committed; this
  session was rolled back. Re-running is safe (per-session replacement).` Re-running the same
  selection replaces every selected session again, including those already written.
- **Read-back mismatch** — the run fails after writing. Investigate before re-running; re-running
  is still a per-session replacement.

## Limits to keep in mind

- Rows for sessions that are **not** in the selection — including sessions no longer in
  `data/processed/` — are never touched or removed.
- It writes through the same SQL statements as `pitwall_pipeline/postgres_writer.py` (pit-stop
  delete/insert, stint upsert) plus its own per-session stint delete, so a change to those statements
  changes this tool too.
- This runbook covers running it from `pipeline/` on the host, as its own documented invocations
  do. Running it inside the Compose `pipeline` container is not covered here.

See also: `docs/data-model.md` (stint and pit-stop derivation, the H1 rule, and how normal
ingestion writes these tables, which is *not* one atomic replacement).
