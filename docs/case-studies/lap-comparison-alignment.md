# Correcting Telemetry Alignment in Formula 1 Lap Comparisons

A case study of a correctness defect in PitWall's two-lap comparison, how it was investigated, the
alignment method that replaced the original one, and how the result was validated.

PitWall is an independent, open-source fan project. It is not affiliated with Formula 1, the FIA,
FOM or any team, and it is not used by any team. Telemetry comes from public timing data via the
FastF1 library. The design record for this change is
[ADR-0012](../adr/0012-lap-comparison-progress-alignment.md). Every figure below was taken from that
ADR, from the tests, or re-measured on the local dataset while this document was written.

---

## 1. Executive summary

**What was wrong.** PitWall compares two laps by lining up their telemetry along the track and
plotting the time gap between them. It lined them up on raw telemetry distance. Two laps of the
same circuit report different total distances, because distance is reconstructed from speed rather
than measured. The comparison stopped at the shorter of the two distances, so on the longer-reading
lap it read a point some way before the finish line.

**Why it mattered.** The comparison's job is to say who was faster, where, and by how much. On real
2024 qualifying data, comparing pole against P2:

- 5 of 24 sessions named the wrong faster driver;
- the overall gap was wrong by a median of 96 ms and up to 514 ms;
- 10 of 72 sector faster/slower labels were wrong.

**What changed.** When both laps' telemetry can be shown to cover the complete timed lap, the laps
are now aligned on four official timing points: the lap start, the two sector lines and the
finish. Sector gaps are calculated from each lap's own official sector times. Laps that fail that
check keep the original method unchanged. Stored telemetry is never modified.

**Measured outcome.** On the same 24 sessions: no wrong faster driver, 0.000 ms median and maximum
error in the overall gap against official timing, and 0 of 72 sector labels wrong. These are
results on a specific tested dataset, not a general guarantee (see §8 and §9).

---

## 2. System context

PitWall has three parts:

- **Pipeline.** It loads session data through FastF1, converts it into PitWall's own data model,
  and writes it to local Parquet files: sessions, drivers, laps and per-sample telemetry.
- **Backend.** A FastAPI service that reads those files.
- **Frontend.** A React app that displays the data.

Each lap record carries its official lap time and three sector times. Each telemetry sample carries
an elapsed time (`time_seconds`), a distance (`distance_m`), and channels such as speed, throttle,
brake, RPM, gear and DRS.

**Lap comparison** is one endpoint, `GET /laps/compare`
([`laps_compare.py`](../../backend/app/api/laps_compare.py)). It takes two laps, A and B, and:

1. rejects either lap whose distance ever goes backwards in time, or that contains a missing or
   infinite distance or time value (HTTP 422);
2. builds a shared grid of points along the lap: 1,000 points by default, at most 2,000;
3. interpolates each lap's elapsed time and channels onto that grid;
4. returns, at each grid point, `delta_ms = (t_B − t_A) × 1000`. **Positive means lap A is
   ahead**: lap B has taken longer to reach the same point;
5. returns a per-sector table, with each sector's `delta_ms` and which lap was `faster` there.

Lap A is the reference lap. This sign convention is unchanged by the work described here.

---

## 3. The defect

### 3.1 Why two distance traces disagree

`distance_m` is not measured. It is reconstructed by integrating speed over time, so small speed
errors and sampling effects build up over a lap. Two laps of the same circuit can therefore report
total distances that differ by tens of metres. For example, at 2024 Monaco qualifying:

| Lap | Official lap time | Telemetry time span | Final `distance_m` |
|---|---|---|---|
| Leclerc, lap 25 | 70.270 s | 70.270 s | 3,265.0 m |
| Piastri, lap 23 | 70.424 s | 70.424 s | 3,295.7 m |

Both telemetry time spans equal the official lap times exactly, so both traces run from start
line to finish line. The 30.7 m difference therefore comes from the two distance reconstructions,
not from one trace covering more of the lap than the other.

### 3.2 How truncating at the shorter distance broke the comparison

The original method (M6, [design review](../m6-design-review.md) §8.2) built the grid from 0 to
`min(max_distance_a, max_distance_b)` and read both laps at the same raw distance values. At Monaco
the grid ended at 3,265.0 m:

- **Leclerc** was read at 3,265.0 m, which is his finish line.
- **Piastri** was read at 3,265.0 m on his own distance scale. His scale reaches 3,295.7 m at the
  finish, so that point is about 30 m short of the line.

The "final" gap therefore compared one car crossing the line with the other still approaching it.
The time Piastri needed for those last metres was missing from his side. The M6 design review had
recognised cross-lap distance drift as a risk and deliberately deferred correcting it.

### 3.3 Why the sector table was also wrong

The original sector method used only lap A's data. It turned lap A's cumulative sector times into
positions on lap A's distance trace, then read the delta curve at those positions for both laps.
Because the delta curve was itself built on misaligned distances, the sector gaps inherited the
same error. At Monaco every sector was labelled as Piastri's. Official timing has Piastri faster
only in sector 1.

---

## 4. Investigation and root cause

### 4.1 Discovery

The defect was found during a repository health audit after M47, the project's closeout milestone.
The audit found that the original method's postponed drift correction gives wrong answers on real
data: its output disagreed with official lap and sector times. M47 had named "a newly discovered
correctness defect" as a reason to reopen work, and this met it. The fix was made under that rule,
without opening a new milestone.

### 4.2 Observed evidence

**The Monaco pair, original method, compared with official timing:**

| | Original method | Official timing |
|---|---|---|
| Overall gap | −252 ms ("B faster") | +154 ms (Leclerc, lap A, faster) |
| Sector labels | B, B, B | B, A, A |
| Delta curve range | −1,390 ms … +55 ms | cumulative gap at the timing lines: −83, +123, +154 ms |

**Pole against P2, every 2024 qualifying session** (each driver's fastest lap in the session):

| Measure | Original method |
|---|---|
| Wrong faster driver | 5 / 24 sessions |
| Overall gap error against official timing, median / maximum | 96 ms / 514 ms |
| Wrong sector faster/slower labels | 10 / 72 |

**Facts about the data, measured on all 704 processed sessions from 2020 to 2026:**

- Of 332,061 timed laps, 327,162 have a telemetry time span exactly equal to the official lap time.
- The other 4,899 differ by more than 50 ms, and 4,067 of those are lap 1, whose telemetry starts
  late. No lap falls between those two groups.
- Every lap's telemetry starts at `time_seconds = 0`.
- Where a lap has all three sector times, they add up to its lap time to within floating-point
  precision.

### 4.3 The impossible spike in the delta curve

The original Monaco delta curve dipped to −1,390 ms. This is not a plausible gap between these two
laps:

- Official timing puts the cumulative gap at every timing line within 0.2 s: −83, +123 and
  +154 ms.
- A real dip to −1,390 ms would mean one driver losing well over a second between two timing
  lines, then regaining nearly all of it before the next.
- After the fix, the full curve ranges from −232 to +163 ms.

The dip comes from the method, not from the driving.

**Interpretation, consistent with the evidence but not measured point by point.** Piastri's
distance scale runs ahead of Leclerc's, and the gap between the scales grows around the lap. At
any raw distance value, Piastri's sample therefore comes from a physically earlier point on track,
which he reached sooner, so the delta is pushed negative. At low speed, a few tens of metres can be
more than a second of driving: at 60 km/h (about 17 m/s), 20 m takes about 1.2 s. This would make
the error largest through slow sections, which fits a dip of more than a second. The dip does not
appear once the laps are aligned on the timing lines.

### 4.4 Root cause

The comparison treated `distance_m` as a common coordinate between two laps when it is only a
per-lap estimate. Both the overall gap and the sector table depended on that assumption.

---

## 5. Engineering solution

The new method lives in `align_laps()` in
[`alignment.py`](../../backend/app/services/lap_comparison/alignment.py). It relies on one fact
about the circuit: the start line, the two sector lines and the finish line are fixed physical
points. For every lap, official timing gives the exact moment the car crossed each of them.

### 5.1 Eligibility: is this a verified full lap?

`verified_lap_span()` accepts a lap only if it has an official lap time and its telemetry time span
matches that lap time within `LAP_SPAN_TOLERANCE_SECONDS = 0.0015`, i.e. 1.5 ms. That covers
timing's 1 ms resolution plus room for floating-point error. If the span matches, the first sample
is the start-line crossing and the last sample is the finish-line crossing. Given the clean split
in §4.2 (laps either match exactly or are more than 50 ms off), the threshold separates the two
groups without relying on a borderline value.

### 5.2 Timing anchors

For each eligible lap, the anchor times are `[0, S1, S1 + S2, lap_end]`: start, sector 1 line,
sector 2 line, finish.

- Only sector lines **both** laps have a time for are used.
- If a sector time is missing, the anchors stop at that point; a missing time is never guessed.
- A sector boundary that would fall outside the lap is ignored, not extrapolated.

Each lap's **own** distance trace is then read at its **own** anchor times. This gives the points
on that lap's distance scale where the car crossed each line: four points normally, fewer if a
sector line was dropped.

### 5.3 Independent progress alignment for each lap

Lap A's distance, measured from its own start, is the reference axis. Each lap's distance values
are mapped onto that axis with a piecewise-linear function that sends its own anchor distances to
lap A's anchor distances. Between two timing lines, this is the same as measuring "the fraction of
the way from this line to the next". Lap A's own mapping is effectively the identity. Its time and
channels are then interpolated onto the evenly spaced grid with linear `np.interp`, the method
approved in M6.

The core of `_align_on_reference()`:

```python
position = np.interp(lap.distance, anchor_distances, reference)
unique_position, first_index = np.unique(position, return_index=True)
aligned_time = np.interp(grid, unique_position, lap.time[first_index])
```

The result is that both laps are at the start line at grid position 0, reach each sector line at
the same grid position, and reach their own finish line at the last grid point. Each lap's distance
error is absorbed separately within each segment between timing lines. If the error grows at a
steady rate within a segment, it is removed entirely.

Where several samples map to the same position (a car that is almost stationary), only the
**first** one is kept. A time delta compares when each car first reaches a point.

### 5.4 Sector times calculated independently

In [`sectors.py`](../../backend/app/services/lap_comparison/sectors.py),
`compute_lap_sector_deltas()` uses each lap's own cumulative sector times. Each lap therefore has
its own sector boundaries; neither lap borrows the other's:

```python
segment_delta = ((boundary_b - previous_b) - (boundary_a - previous_a)) * 1000.0
```

That is lap B's time in sector k minus lap A's, in milliseconds, with the same sign convention as
the delta curve. Sectors are returned only while both laps have a time, stopping at the first
missing one.

When both laps have all three sector times, the three sector gaps add up to (B's sector total −
A's sector total). Each lap's sector times add up to its lap time (§4.2), so the sector gaps also
add up to the overall lap-time difference. By construction, the delta curve passes through the same
cumulative values at the sector lines; on the API's 1,000-point grid it matches them to within the
grid's sampling (§8.1). The table, the curve and the final gap therefore agree.

### 5.5 Fallback

The original M6 method is still used, unchanged, in two situations:

- **Either lap fails the full-lap check.** This covers out-laps, in-laps, laps without an official
  time, and lap-1 telemetry that starts late. There is no trustworthy finish-line anchor to align
  on, so the original raw-distance grid and lap-A-based sector method are used.
- **The anchor distances are not strictly increasing on either lap** (a degenerate lap). Alignment
  is first retried on the start and finish lines only. If that is also degenerate, the original
  grid is used.

### 5.6 What is not done

- **Stored telemetry is never changed.** The `distance_m` values in the processed data are read,
  never rescaled or written back. The mapping only produces a comparison axis.
- **No correction constants.** No fixed offset, scaling factor or per-circuit adjustment is used.
  The only inputs are each lap's own telemetry and official timing. The one numeric threshold is
  the 1.5 ms eligibility tolerance described in §5.1.
- **Unchanged response shape.** The API returns the same fields with the same units:
  - `distance_m` is still metres along lap A's lap.
  - `compared_distance_m` is now lap A's full covered distance, rather than the shorter lap's
    distance.

---

## 6. Alternatives considered

| Approach | What it gets right | Why it was not chosen (evidence from ADR-0012) |
|---|---|---|
| **Start/finish-only alignment**: scale each lap's distance so that start and finish line up | Overall gap and endpoints are exact | Distance error does not build up at a steady rate around a lap. A synthetic test where the error rate differs between sectors shows mid-lap errors above 50 ms with start/finish anchors alone; the sector anchors remove them. That test is part of the suite (`test_sector_lines_absorb_drift_that_varies_from_sector_to_sector`). Start/finish-only alignment is still kept as the fallback when sector times are missing. |
| **X/Y position alignment**: match laps by where the car is on the track map | No dependence on distance integration | The position data is too noisy to anchor on. At the finish line, where both cars are by definition in the same place, the x/y gap between the P1 and P2 laps reaches 15 m at high speed. |
| **Raw-distance grid** (the original M6 method) | Simple; does not need timing data | This is the defect described in §3. It is kept only as the fallback for laps that cannot be verified. |

No timing benchmarks were run to compare these alternatives; they were rejected on correctness
grounds alone.

---

## 7. Validation strategy

The method was validated in four separate ways. Each one catches problems the others could miss.

### 7.1 Deterministic synthetic regression tests (run in CI)

No real F1 telemetry is committed to the repository. The tests generate laps whose **true** motion
is known, so their results can be compared with an independently computed true gap, not with the
algorithm's own assumptions.

- **[`test_lap_comparison_monaco_regression.py`](../../backend/tests/test_lap_comparison_monaco_regression.py)
  rebuilds the Monaco case from scratch.**
  - Two cars drive a 3,265 m circuit with different speed profiles.
  - Each car's profile is rescaled within every sector, so the official Leclerc and Piastri lap
    and sector times come out exactly.
  - The two laps are sampled at different rates: every 0.128 s and every 0.131 s.
  - Piastri's distance is given about 32 m of error, building up at a different rate in each
    sector.
  - The test first checks that the **original** method still gets this fixture wrong in the same
    way, naming lap B faster. It then checks the new method:
    - the whole delta curve against the true gap, within 3 ms;
    - the overall gap and the sector values;
    - the curve at each timing line;
    - that the speed traces line up.
  - Finally it runs the comparison through the real API route, in both A/B orders.
- **[`test_lap_comparison_progress_alignment.py`](../../backend/tests/test_lap_comparison_progress_alignment.py)
  tests the method on simulated laps.** The simulated laps come from
  [`lap_comparison_fixtures.py`](../../backend/tests/lap_comparison_fixtures.py). The tests cover:
  - the same driving with different distance errors;
  - error rates that differ by sector;
  - different sampling rates and exact endpoints;
  - each driver being faster in different sectors;
  - duplicate positions;
  - every fallback route;
  - the eligibility tolerance;
  - sector boundaries that fall outside the lap.
- **[`test_lap_comparison_sectors.py`](../../backend/tests/test_lap_comparison_sectors.py) and
  [`test_lap_comparison_validation.py`](../../backend/tests/test_lap_comparison_validation.py)
  check the smaller pieces.** These include:
  - the official Monaco sector times, giving −83 / +206 / +31 ms;
  - sign reversal when A and B are swapped, and how a dead heat is labelled;
  - stopping at the first missing sector;
  - rejecting missing or infinite values;
  - accepting repeated distances from a stationary car.

**Why a synthetic fixture is useful:** it reproduces the same kind of failure as the real Monaco
pair, in every CI run, with no network access and no committed third-party data. Because the true
motion is known, it can check the entire curve, not just the endpoints. Real data can only be
checked against official values at the four timing lines.

### 7.2 Opt-in real-data tests (local only, not in CI)

[`test_lap_comparison_real_data.py`](../../backend/tests/test_lap_comparison_real_data.py) repeats
the 2024 qualifying check on the developer's own locally loaded dataset:

- all 24 sessions are present;
- for every session, the overall gap, the faster driver and every sector match official timing;
- the specific Leclerc vs Piastri Monaco comparison is correct.

It runs only when `PITWALL_REAL_DATA_VALIDATION=1` is set. Otherwise it is skipped, including in
CI. It never downloads data.

### 7.3 API-level verification

Both the synthetic Monaco test and the real-data test call `GET /laps/compare` through FastAPI's
test client. They therefore check the actual route, not only the internal functions:

- request parameters;
- which sector method is used for verified laps;
- the JSON response, including `compared_distance_m` and how it changes when A and B are swapped.

The ADR's real-data figures were also measured through this route. The fallback routes are covered
by the unit-level tests in §7.1.

### 7.4 Docker verification

A separate change made the Docker development images reproducible:

- Python 3.10;
- dependencies installed exactly as `uv.lock` pins them;
- the container's environment kept outside the source mount.

Once that change was in, the Monaco comparison was checked manually through the Docker Compose
stack in a browser and showed Leclerc +154 ms. This was a one-off manual check, not an automated
test. It confirms that the containerised setup gives the same result; it adds no evidence about the
algorithm itself.

---

## 8. Results

### 8.1 2024 qualifying, pole against P2

Each driver's fastest lap in each of the 24 sessions, compared through the API route:

| | Original method | New method |
|---|---|---|
| Sessions | 24 | 24 |
| Wrong faster driver | 5 | **0** |
| Overall gap error against official timing, median / maximum | 96 ms / 514 ms | **0.000 ms / 0.000 ms** |
| Wrong sector labels | 10 / 72 | **0 / 72** |

**Additional checks of the curve, as reported in ADR-0012:**
- **At the sector lines:** the curve itself is within 1.4 ms of the official cumulative gap
  (median 0.1 ms). The remainder comes from sampling the curve on a 1,000-point grid.
- **Sector-line positions:** on the reference axis, each lap's sector-line crossing lands within
  0.09 m of the other lap's.
- **Car-to-car x/y distance at matching grid points:**
  - All points: median 4.1 m, down from 5.7 m. In the worst session, the 95th percentile fell from
    34 m to 20 m.
  - Below 150 km/h: median 3.7 m, down from 6.0 m. In the worst session, the 95th percentile fell
    from 35 m to 14 m.

### 8.2 Monaco: Leclerc (lap A) against Piastri (lap B)

| | Leclerc | Piastri | Gap, B − A | Faster |
|---|---|---|---|---|
| Sector 1 | 18.386 s | 18.303 s | −83 ms | B (Piastri) |
| Sector 2 | 33.174 s | 33.380 s | +206 ms | A (Leclerc) |
| Sector 3 | 18.710 s | 18.741 s | +31 ms | A (Leclerc) |
| **Lap** | **70.270 s** | **70.424 s** | **+154 ms** | **A (Leclerc)** |

The sector gaps add up to the overall gap: −83 + 206 + 31 = +154 ms. The returned delta curve now
runs from −232 ms to +163 ms and ends at +154 ms. The original method reported −252 ms ("B
faster") and a dip to −1,390 ms.

### 8.3 Scope of these results

These are measurements on one dataset: the 2024 qualifying sessions, pole against P2 on each
driver's fastest lap. Exact agreement at the endpoints and sector lines follows from the method,
**provided** a lap passes the full-lap check and its sector times are consistent with its lap time.

The method does **not** guarantee:
- that every point between timing lines is physically exact;
- correct results for laps that fail the check and use the fallback.

---

## 9. Limitations and remaining trade-offs

- **Approximate between timing lines.** Distance error that doesn't build up at a steady rate
  within a segment still leaves some misalignment there. In 7 of the 24 sessions, the low-speed
  x/y median is slightly worse than with the original method; in those sessions the original
  method's distance error happened to be small. Endpoints and sector lines are exact. Between them,
  the shape of the curve is an approximation, which ADR-0012 describes as approximate to within a
  few metres of position. The median car-to-car x/y gap is 4.1 m, but the worst session's 95th
  percentile is still 20 m (§8.1). The method does not reconstruct the cars' exact physical
  positions around the lap.
- **Fallback for unverified laps.** Out-laps, in-laps, laps without an official time and late-start
  lap-1 telemetry still use the original method and can still disagree with official timing.
  - No warning code is shown when this happens: one was left out to keep the API's warning list
    unchanged.
  - In practice these laps rarely have a meaningful lap time to compare against anyway.
  - The response does not currently say which method was used.
- **Lap A sets the distance scale.**
  - The x-axis is lap A's own reconstructed distance, which has its own error. It is a comparison
    axis, not exact track metres.
  - Swapping A and B moves the axis onto the new lap A's distance: `compared_distance_m` changes,
    and every sign and sector label reverses. The synthetic API test checks this.
- **Ties.** A sector with a gap of exactly 0 ms is labelled `faster: "a"`. Both sector methods use
  "a if `delta_ms` ≥ 0". This is in the code (`_faster()` in `sectors.py`) and tested, but is not
  discussed in ADR-0012. Because sector times have millisecond resolution, exact ties can happen.
- **Repeated positions.** When several samples share a position, the first one is kept. Time a car
  spends stationary at a point is therefore not shown at that point. Instead, because of linear
  interpolation, it is spread over the stretch up to the next position the car reaches, where the
  gap rises steeply. Channel values at that point come from the first sample.
- **Rejection, not repair.** A lap whose distance goes backwards (a spin, an off-track moment or a
  data glitch), or that has a missing or infinite distance or time value, is rejected with HTTP
  422 rather than corrected.

---

## 10. Engineering lessons

- **Telemetry can look right and still be wrong.** The original output was well-formed: correctly
  shaped responses, a continuous curve, a labelled sector table and a passing test suite. The error
  only showed up when the output was compared with an independent source, official timing. Output
  that looks believable has not thereby been validated.
- **Check against something the algorithm doesn't produce itself.** The useful checks compared
  results with data the method doesn't generate: official lap and sector times, and the known true
  motion in synthetic laps. Tests that only re-derive the algorithm's own assumptions would have
  passed on the original method.
- **Synthetic and real-data tests do different jobs.**
  - Synthetic tests are deterministic, run in CI, need no committed data and can check the whole
    curve. But they only reproduce failure patterns someone thought to model.
  - Real-data tests check the method on the error patterns that actually occur. But they only
    check at the timing lines, depend on a local dataset, and can't run in CI.
  - Neither would have been enough on its own.
- **Checking the data's behaviour came first.** The eligibility check relies on measured facts: no
  lap's time span falls between 1.5 ms and 50 ms of its lap time, and sector times add up to lap
  times. Measuring those across the whole dataset before choosing a method is what makes a single,
  exact threshold justifiable.
- **Write down what was rejected and what is still wrong.** ADR-0012 records:
  - why start/finish-only and x/y alignment were rejected;
  - which laps still use the original method;
  - where the new method is only approximate.

  The original M6 decision to postpone drift correction was also written down, which made its
  consequences straightforward to trace back. Decision records that state their limitations can be
  checked against later; ones that only describe success cannot.

---

## 11. Reproducibility

All commands run from the `backend/` workspace using `uv`, the same way CI runs them (see
[README § Testing](../../README.md#testing)).

**Synthetic and unit tests.** These run in CI and need no network or data:

```sh
cd backend
uv run pytest tests/test_lap_comparison_progress_alignment.py \
  tests/test_lap_comparison_monaco_regression.py \
  tests/test_lap_comparison_sectors.py \
  tests/test_lap_comparison_validation.py
```

To run every lap-comparison test file, including the original M6 suites:

```sh
cd backend
uv run pytest -k lap_comparison
```

**Real-data validation.** This runs only on your machine and only on request:

```sh
cd backend
PITWALL_REAL_DATA_VALIDATION=1 uv run pytest tests/test_lap_comparison_real_data.py
```

- It reads Parquet data already loaded into `$PITWALL_DATA_DIR/processed` (by default
  `data/processed` in the repository).
- It needs all 24 sessions of the 2024 qualifying season to have been loaded by the pipeline
  beforehand.
- It never downloads data, needs no network access, and is skipped in CI.
- If the variable is set but no dataset is found, the test fails immediately rather than being
  silently skipped.

---

## 12. References

**Decision records**
- [ADR-0012: Timing-line anchored progress alignment](../adr/0012-lap-comparison-progress-alignment.md)
- [M6 design review](../m6-design-review.md), §8.2 and §10: the original alignment method and its
  deferred treatment of drift (historical; superseded by ADR-0012 for verified laps)
- [API model](../api-model.md): the comparison endpoint's response fields and sign convention

**Implementation**
- [`backend/app/services/lap_comparison/alignment.py`](../../backend/app/services/lap_comparison/alignment.py):
  the eligibility check, anchors, progress alignment and fallback
- [`backend/app/services/lap_comparison/sectors.py`](../../backend/app/services/lap_comparison/sectors.py):
  per-lap sector gaps and the original sector method
- [`backend/app/services/lap_comparison/validation.py`](../../backend/app/services/lap_comparison/validation.py):
  rejection of backwards distances and missing or infinite values
- [`backend/app/services/lap_comparison/delta.py`](../../backend/app/services/lap_comparison/delta.py):
  the delta calculation and its sign convention
- [`backend/app/api/laps_compare.py`](../../backend/app/api/laps_compare.py): the `GET /laps/compare`
  route
- [`backend/app/models/lap_comparison.py`](../../backend/app/models/lap_comparison.py): the response
  models

**Tests**
- [`backend/tests/lap_comparison_fixtures.py`](../../backend/tests/lap_comparison_fixtures.py)
- [`backend/tests/test_lap_comparison_monaco_regression.py`](../../backend/tests/test_lap_comparison_monaco_regression.py)
- [`backend/tests/test_lap_comparison_progress_alignment.py`](../../backend/tests/test_lap_comparison_progress_alignment.py)
- [`backend/tests/test_lap_comparison_sectors.py`](../../backend/tests/test_lap_comparison_sectors.py)
- [`backend/tests/test_lap_comparison_validation.py`](../../backend/tests/test_lap_comparison_validation.py)
- [`backend/tests/test_lap_comparison_real_data.py`](../../backend/tests/test_lap_comparison_real_data.py)

**Project**
- [README](../../README.md)
