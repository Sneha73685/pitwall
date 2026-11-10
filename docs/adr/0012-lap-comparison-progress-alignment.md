# ADR-0012: Timing-Line Anchored Progress Alignment for Lap Comparison

**Status:** Accepted
**Date:** 2026-11-10
**Supersedes:** the raw-distance grid in `docs/m6-design-review.md` §8.2 step 2 and §10's
"Track length mismatch due to sensor drift" row. It does this for laps whose telemetry is verified
to cover the full timed lap. Neither document's text is amended: both remain accurate records of
what was decided at the time.

## Context

M6 aligned two laps on a common raw-distance grid running from `0` to
`min(max_distance_a, max_distance_b)`. Its design review raised cross-lap distance drift
explicitly and deferred it ("do not attempt cross-lap distance recalibration in M6"). M13 kept
this unchanged.

The post-M47 health audit found that this deferral produces wrong answers on real data. That meets
M47's own re-entry trigger: "a newly discovered correctness defect". No new milestone is opened
for it.

`distance_m` comes from integrating speed over time, so two laps of the same circuit report
different lengths. At 2024 Monaco qualifying, LEC lap 25 integrates to 3,265.0 m and PIA lap 23 to
3,295.7 m. Both laps' telemetry time spans equal their official lap times (70.270 s and 70.424 s)
exactly. Truncating at the shorter distance therefore compared LEC at the finish line with PIA
about 30 m before it. Officially, LEC was faster by 154 ms.

On the old method, the Monaco comparison showed:
- "252 ms, B faster"
- every sector marked as B
- a delta curve that dipped to −1,390 ms

Across pole vs P2 in all 24 2024 qualifying sessions:
- 5 named the wrong faster driver
- the median error against official timing was 96 ms; the maximum was 514 ms
- 10 of 72 sector faster/slower verdicts were wrong

The sector table had the same flaw. It placed sector boundaries using lap A's telemetry and read
both laps there, so it inherited the misalignment.

Evidence gathered before choosing a fix, measured on the processed dataset:
- **Spans:** of 332,061 timed laps across all 704 sessions (2020–2026):
  - 327,162 have a telemetry span exactly equal to their official lap time.
  - 4,899 differ by more than 50 ms; 4,067 of these are lap 1, whose telemetry starts late.
  - None fall in between.
- **Starts:** every lap's telemetry starts at `time_seconds = 0`.
- **Sector times:** they sum to the lap time to within float precision on every lap that has
  all three.
- **Sector lines:** they are fixed physical timing lines, so each lap's cumulative sector times
  give the exact moments that car crossed the same three points on track.

## Decision

When both laps' telemetry spans match their official lap times within 1.5 ms, align them on
**timing-line anchored progress**. This is `alignment.align_laps()`:

1. For each lap, take the anchor times `[0, S1, S1+S2, lap_end]`:
   - Use only the sector lines both laps have.
   - Stop at the first missing sector time.
   - Ignore a boundary that falls outside the lap.
2. Read each lap's own `distance_m` at its own anchor times. Anchors and the final mapping both use
   chronological order.
3. The reference axis is lap A's distance from its own start line. Map each lap's distances onto it
   piecewise-linearly, so that lap X's anchor distances land on lap A's anchor distances. Within each
   segment between timing lines, this is normalized progress. Lap A's mapping is the identity, apart
   from a sub-centimetre start offset.
4. Interpolate each lap's elapsed time and channels onto `resolution` evenly spaced points of that
   axis. Use linear `np.interp`, as M6 approved.
5. Where several samples share a position (a near-stationary car), keep the **first arrival**. A time
   delta compares when each car first reaches a point.
6. Compute `delta_ms` exactly as before: `(t_B − t_A) × 1000`, positive when lap A is faster.
7. Compute each sector's delta from each lap's **own** boundaries, using
   `sectors.compute_lap_sector_deltas()`:
   `((B's time in sector k) − (A's time in sector k)) × 1000`.

When the timing-line distances aren't strictly increasing (a degenerate lap), use start and finish
only.

When either lap's span can't be verified, the original M6 raw-distance grid and lap-A-boundary
sectors are used unchanged. This covers out-laps, in-laps, laps without an official time, and
synthetic data. For those laps there is no trustworthy finish-line anchor.

`validate_monotonic` now also rejects missing or non-finite distance or time values, returning 422,
for the same "reject, never repair" reason.

**API contract:** unchanged in shape.
- `distance_m` keeps its units: metres along lap A's lap.
- `compared_distance_m` is now lap A's full covered distance, not the shorter of the two laps.
- `distance_m` now carries a field description of the axis.
- No frontend change is required.

## Why this is mathematically sound

- **Endpoints are exact.** Both laps are at progress 0 at t = 0 and at the final grid point at their
  own lap end. So `delta_ms[-1]` equals the official lap-time difference, and `delta_ms[0] = 0`.
- **Timing lines are exact.** The delta at each sector line on the reference axis equals the
  official cumulative difference. The sector table, the curve and the overall delta therefore agree
  with each other and with official timing. The sectors sum to the overall delta.
- **Integration drift is absorbed segment by segment.** If a lap's distance error grows linearly
  within a segment, the mapping is exact. Otherwise the remaining error is bounded by how much the
  drift varies within that one segment, not across the whole lap.
- **Original data is untouched.** Stored telemetry and `distance_m` values are never rescaled. The
  mapping is a comparison coordinate only, and it uses no offsets or correction constants.

**Why not other options:**
- **Plain whole-lap progress normalization (start and finish only):** this fixes the endpoints. But
  drift is not uniform around a lap, and a synthetic per-sector drift test shows mid-lap errors over
  50 ms that the sector anchors remove.
- **Aligning on x/y position:** the position stream is too noisy to anchor on. Even at the finish
  line, where both cars are by definition in the same place, the x/y gap between P1 and P2 laps
  reaches 15 m at high speed.

## Validation on real data

Pole vs P2, session-best laps, for all 24 2024 qualifying sessions, through the live API route:

| | Before | After |
|---|---|---|
| Wrong faster driver | 5 / 24 | 0 / 24 |
| Overall delta error vs official, median / max | 96 ms / 514 ms | 0.000 ms / 0.000 ms |
| Sector faster/slower verdicts wrong | 10 / 72 | 0 / 72 |
| Monaco curve range | −1,390 ms … +55 ms | −232 ms … +163 ms |

**Independent checks of the curve:**
- **At the sector lines:** the curve, not just the table, is within 1.4 ms of the official
  cumulative values (median 0.1 ms). The residual comes from the 1,000-point grid sampling.
- **Sector-line positions:** each lap's sector-line crossing lands within 0.09 m of the other's on
  the reference axis.
- **Physical position, all corners:** car-to-car x/y distance at matching grid points has a median
  of 4.1 m, down from 5.7 m. The worst session's 95th percentile is 20 m, down from 34 m.
- **Physical position, below 150 km/h:** the median is 3.7 m, down from 6.0 m, and the worst
  session's 95th percentile is 14 m, down from 35 m.

## Consequences and trade-offs

- **Remaining drift.** Between timing lines, drift that isn't linear still leaves some
  misalignment. In 7 of the 24 sessions the slow-corner x/y median is slightly worse than before,
  where the old method's drift happened to be small. The intermediate curve shape is therefore
  approximate to within a few metres of position. Endpoints and sector lines are exact.
- **Unverified laps.** These still use the old method and can still disagree with official timing.
  No warning code is emitted for this, to keep the API vocabulary unchanged. Both laps typically
  have meaningless lap times anyway (out-laps and in-laps).
- **Channel traces.** Lap B's channel traces are re-sampled on the anchored axis. Braking points
  now line up physically, rather than being offset by accumulated drift.
- **Reference axis follows lap A.** Swapping A and B changes the axis to the new lap A's distance.
- **Regression tests.** No F1-derived telemetry is committed.
  - `backend/tests/test_lap_comparison_monaco_regression.py` reconstructs the Monaco case
    synthetically: two different speed traces, rescaled within each sector to hit the official
    lap and sector times exactly, sampled at different rates, with about 32 m of distance drift
    that varies by sector. The old method gets it wrong the same way it got the real laps wrong.
    The whole curve is checked against the known true motion, and the case runs through the API
    with A and B swapped as well.
  - `backend/tests/test_lap_comparison_progress_alignment.py` checks against ground truth using a
    simulated speed profile.
  - `backend/tests/test_lap_comparison_real_data.py` repeats the real-data validation above against
    the local dataset. It only runs when opted in (`PITWALL_REAL_DATA_VALIDATION=1`), so it is
    skipped in CI and never downloads anything.
