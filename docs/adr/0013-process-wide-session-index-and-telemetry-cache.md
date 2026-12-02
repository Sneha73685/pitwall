# ADR-0013: Process-Wide Session Index and Bounded Telemetry Cache

**Status:** Accepted
**Date:** 2026-12-02
**Supersedes:** the request-scoped lifecycle of the session index (M17) and the telemetry file cache
and positional index (M18, M19) described in `docs/m17-design-review.md`,
`docs/m18-design-review.md` and `docs/m19-design-review.md`. Those documents' text is not amended:
they remain accurate records of what was decided at the time.

## Context

M17–M19 added three in-memory layers to `ParquetRepository`: a `session_id -> (session_dir,
Session)` index, per-session file caches, and a `(driver_id, lap_number) -> row positions` index
into the cached telemetry. All three lived on one `ParquetRepository` instance, and
`get_telemetry_repository()` builds a fresh instance for every request. That made them safe without
any locking or invalidation — nothing was shared — but also meant nothing survived a request.

The December 2026 performance investigation, run against the full local dataset (704 sessions),
measured what that cost:

- **Every request rebuilt the session index.** Building it reads all 704 `session.parquet` files
  and 704 `telemetry.parquet` footers: ~340 ms. Every endpoint that looks up a session paid it,
  including the PostgreSQL-backed ones, whose database queries take under 1 ms.
- **Every telemetry request loaded the whole session.** One driver's one lap (~600 rows) required
  reading the full race file (1,129,943 rows for 2024 Monaco), which is ~255 MB as a pandas
  DataFrame. Six concurrent requests for the same session peaked at ~2.5 GB RSS.
- **Session analytics built a model per telemetry row.** A full-grid Monaco analytics request made
  1,237 `get_telemetry` calls and built 1,129,943 `TelemetrySample` objects: ~3.8 s of its ~4.3 s.
- **Requests effectively ran one at a time.** The work is CPU-bound Python, so overlapping requests
  queued behind each other; two overlapping analytics requests took ~9.5 s.

Two ways of reducing telemetry reads were measured and rejected before this decision:

- **Parquet predicate pushdown.** The telemetry files have two row groups (Monaco 2024: 1,048,576
  rows in the first, spanning every driver) and no page index, so a filtered read still decodes
  almost the whole file (peak memory 259 MB vs 330 MB for a full read). Real pushdown would need
  the files rewritten, which is out of scope.
- **A time-based expiry.** Any expiry window serves stale metadata after ingestion for that long.

## Decision

Share the session index and session telemetry across requests within the backend process, behind
the unchanged `TelemetryRepository` interface. `get_telemetry_repository()` still creates a fresh
`ParquetRepository` per request; that instance remembers the index snapshot and telemetry entries
it first used, so one request always sees one consistent version.

### Session index (`_SharedSessionIndex`)

- One per processed-data directory (keyed by its resolved path).
- Each request's first lookup computes a fingerprint: the `*/*/*/session.parquet` glob plus the file
  stamp of every `session.parquet` and `telemetry.parquet`. No file contents are read (~6 ms).
- If the fingerprint matches the current snapshot, the snapshot is used. Otherwise one thread
  rebuilds it under a lock, while concurrent requests wait and reuse the result.
- A snapshot is a read-only mapping of frozen `Session` models, replaced wholesale on rebuild.

### Telemetry cache (`_TelemetryCache`)

- **Content.** One entry per `telemetry.parquet`: the same `pd.read_parquet` conversion as before,
  limited to `driver_id`, `lap_number` and the 11 `TelemetrySample` channels; the M19 positional
  index; and the four numeric arrays session analytics slices. Monaco 2024 takes ~102 MB in this
  form. The shared index and analytics arrays are read-only; requests only take copies.
- **Budget.** Least-recently-used entries are evicted until the retained total is within
  `TELEMETRY_CACHE_MAX_BYTES` (512 MiB: about 4–5 of the largest races). A session larger than the
  budget is served but not kept.
- **Shared loads.** Requests that observed the same file stamp and cache generation share one load,
  including its failure: all of them receive the same exception rather than retrying separately.
- **Decode limit.** Every physical read, including retries, holds one of two slots.
- **Changes during a load.** The stamp is re-checked after reading; a rewritten file is read again,
  up to three attempts. The final attempt's data is served even if the file changed again, but not
  cached.
- **Insertion.** An entry is inserted only if, under the cache lock, the file still has the stamp
  that was read and the cache generation hasn't changed.
- **Invalidation.** `invalidate_telemetry_cache()` advances the generation and drops every entry.
  Loads already running finish for the requests waiting on them but are not inserted; later
  requests load afresh. A file found missing has its entry dropped.

### File stamps and freshness

Both caches identify a file by **(inode, modification time, change time, size)**:

- size and modification time change on ingestion's in-place rewrites;
- inode changes when a file or directory is swapped in by rename (the M38 backfill), even if
  modification time and size were copied;
- change time changes on any write or metadata change and can't be set back by tools, so a
  same-size rewrite with a restored modification time (`cp -p`, `touch -r`) is still detected.

Freshness therefore matches the old behaviour: a change on disk is visible to the next request. No
signal from ingestion is needed, which matters because ingestion runs in a separate process and
can't call the in-process `invalidate_session_indexes()` or `invalidate_telemetry_cache()`.

### Session analytics

`TelemetryRepository` gains `get_lap_telemetry_columns()`: the same rows, in the same order, as
`get_telemetry()`, as numeric arrays. Session analytics reduces each lap to three counts (samples,
full-throttle samples, brake events) instead of building a `TelemetrySample` per row. The
sample-based definitions in `driving_style.py` remain the reference; the array path reproduces
`get_telemetry()`'s ordering exactly (pandas' default quicksort on distance, missing distances last;
then a stable sort on time, falling back to Python's own `sorted()` if any time is missing). This is
the interface growing because a real consumer needed it, as ADR-0006 intends.

## Correctness and compatibility

- **No API change.** The OpenAPI document is byte-identical before and after. Response models,
  routes and status codes are unchanged.
- **Identical responses.** Session analytics output (including every per-lap metric) was compared
  exactly, with no tolerance, against output captured from the pre-change code for all 704 sessions:
  15,597 driver summaries and 427,949 per-lap rows, all identical. 323 HTTP responses (303 random
  telemetry requests across 100 sessions, including 404 and empty cases, plus 20 lap comparisons)
  were byte-identical between the old and new servers.
- **Tests.** New tests cover the shared index (sharing, freshness on added/removed/rewritten
  sessions, per-request snapshots, concurrent first builds), the telemetry cache (hits and misses,
  LRU eviction, the oversized-entry rule, shared loads and shared failures, the two-decode limit,
  invalidation during a load, deletion, rewrites during a load, same-size rewrites with a restored
  modification time, read-only arrays) and analytics equivalence on tie- and NaN-heavy data.
  Concurrency tests were run against deliberately broken implementations to confirm they fail.
  Opt-in real-data tests (`PITWALL_REAL_DATA_VALIDATION=1`) compare every lap of real sessions
  against the original read path.

Measured on the development machine (2026-12-02), warm requests:

| | Before | After |
|---|---|---|
| Session lookup, `/seasons`, `/sessions`, pit stops | ~340–350 ms | ~8–13 ms |
| Telemetry, one lap | ~400 ms (~60 ms once the index was shared) | ~10.5 ms |
| Session analytics, Monaco 2024 race | ~4,370 ms | ~56–59 ms |
| Six concurrent telemetry requests, one session: peak RSS | ~2.5 GB | ~480 MB |

## Consequences and trade-offs

- **The budget is not a memory limit.** `TELEMETRY_CACHE_MAX_BYTES` bounds retained entries only.
  The process also holds evicted entries still in use, up to two decodes in progress (each briefly
  about twice its final size), per-request copies and allocator retention. A cold burst across six
  different race sessions measured ~1.2 GB RSS. Cold loads of many sessions at once remain the
  main memory pressure.
- **A small cost on every request.** The session-index fingerprint (a glob plus ~1,400 `stat`
  calls, ~6 ms) runs once per request, in exchange for never serving stale session metadata.
- **Change time is strict.** Any metadata change (`chmod`, `touch`) also forces a reload or
  rebuild. That is always safe, only occasionally unnecessary.
- **Per-process caches.** Each backend process holds its own caches. Running several worker
  processes multiplies the retained memory and the cold loads.
- **Shared state needs care.** Cached frames and arrays are shared between threads. Code must only
  read them or take copies; the arrays enforce this, the pandas frame relies on convention.
- **Arrow memory release.** Each load calls `pyarrow.default_memory_pool().release_unused()` to
  return decode buffers promptly (~0.7 ms). Arrow documents this call as intended for benchmarking
  or debugging; it is kept deliberately and is worth revisiting.
- **Ingestion and file replacement.** Writers need no coordination with the backend: in-place
  rewrites, renames and deletions are all detected on the next request. Two cases are unchanged
  from before this decision: a request that reads a session while ingestion is part-way through
  writing its files can still fail or see a mix; and a request already holding a snapshot keeps
  using it until it finishes. Any future writer that preserves inode, modification time, change
  time *and* size while changing content would defeat detection; no current tool does.
- **Future storage changes.** If telemetry is ever rewritten with row groups per driver or a page
  index, filtered reads could replace whole-session loads; this design doesn't prevent that.
