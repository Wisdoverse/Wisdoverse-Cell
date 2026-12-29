# Idle heartbeat scan replay

On 2026-12-29, one PostgreSQL read replaced 501 reads for a page of 500 idle roles.
The measured speedup varied with table statistics. Neither run reproduced the
[earlier 107.93× result](roadmap-engineering-baseline-2026-12-01.md#idle-scan-performance).
This experiment measures the scheduler before dispatch. It does not measure work completion or operator latency.

| Statistics | Roles | Base median | Updated median | Reads before → after | Median paired speedup |
|---|---:|---:|---:|---:|---:|
| Fresh | 10 | 97.38 ms | 20.29 ms | 11 → 1 | 4.42× |
| Fresh | 100 | 425.40 ms | 76.50 ms | 101 → 1 | 6.43× |
| Fresh | 500 | 2,057.31 ms | 224.90 ms | 501 → 1 | 9.56× |
| Analyzed | 10 | 60.63 ms | 21.23 ms | 11 → 1 | 3.51× |
| Analyzed | 100 | 197.02 ms | 16.13 ms | 101 → 1 | 15.50× |
| Analyzed | 500 | 1,580.36 ms | 37.46 ms | 501 → 1 | 46.66× |

Use the [raw nanosecond samples](idle-heartbeat-samples-2026-12-29.json) to check the table.
Divide the base time by the updated time in each pair, then take the median of those eight ratios.
The two time columns use separate medians. All 48 measured pairs favored the updated version on this shared host.
Fresh tables ran first. Changes in host load could also contribute to the difference between conditions.

## Repeat the comparison

Use two clean, trusted checkouts, the [project environment](../overview/onboarding.md) and a disposable PostgreSQL database.
Set `TEST_DATABASE_URL` to an explicit `postgresql+asyncpg` URL with no query parameters.
The database name must end in `_test`. The role needs permission to create schemas.
Run these commands from the updated checkout with the virtual environment active.

```sh
scratch=$(mktemp -d)
git worktree add --detach "$scratch/base" 24083517fb468e2fede977c1384ebd0a5ada6f4f
python -B -m scripts.measure_idle_heartbeats --baseline "$scratch/base" > "$scratch/scan.json"
git worktree remove "$scratch/base"
printf 'Samples in %s\n' "$scratch/scan.json"
```

The [driver](../../scripts/measure_idle_heartbeats.py) creates a separate schema for each condition.
It disables automatic analysis only on the three generated role, run and lease tables.
Only the second condition runs `ANALYZE` on those tables after loading the rows.
The driver drops each schema on exit. A forced stop can leave a `measure_idle_heartbeats_*` schema in the disposable database.

Each checkout runs in its own Python process and reuses a connection.
Both use the same 500 enabled roles and return the same ordered page. Each role has a 60-second interval,
one success completed one second before the fixed scheduler time and no lease.
For each page size, the driver records one warmup per checkout and excludes it from the medians.
It then alternates which checkout runs first in eight adjacent pairs.
Timing includes SQL observation and the call to `run_due_once`.
It excludes process startup, fixture setup, transaction setup and result checks.
Every call must return the exact ordered skips for `interval_not_elapsed`, issue the expected reads and avoid dispatch.

The [recorded run](idle-heartbeat-samples-2026-12-29.json) used PostgreSQL 18.7, Python 3.13.5, SQLAlchemy 2.1.10 and asyncpg 0.32.0.
The updated source was `b98f25a9bfda94ead8daa705d6276221092502eb` plus only the driver.
Its SHA-256 was `edaea043f6ea4c73c2b9e170ef3074ed5563fb633bb41b18e4809ec3835cf45b`.
The resulting Git tree was `9f2abebb47b9c3b4ab9e6bc626b0cc9007176ded`.
The report records the local commit before the pull request was merged. A later checkout measures its own scheduler.

## Latest run lookup on PostgreSQL

The [projection](../../shared/control_plane/agent_operation_store.py) now uses a left lateral join.
For each role, PostgreSQL reads the latest status and time directly, ordered by start time and then run ID.
A role without a matching run stays on the page. A separate lease lookup still finds abandoned heartbeats.
SQLite keeps the original query. Both query versions run one statement on PostgreSQL.

On fresh tables with 500 roles per page, the new query won 30 of 32 pairs.
The median paired speedup was 1.60×. Results varied on smaller pages and with deeper history.
The worker requests up to 500 roles. The HTTP endpoint also accepts smaller pages.

| Replay on PostgreSQL 18.7 | Page limit | Median before → after (ms) | p95 before → after (ms) | Paired speedup | Faster pairs |
|---|---:|---:|---:|---:|---:|
| Fresh | 10 | 20.53 → 18.14 | 40.30 → 61.70 | 1.04× | 17/32 |
| Fresh | 100 | 58.42 → 33.03 | 115.24 → 103.54 | 1.58× | 29/32 |
| Fresh | 500 | 161.70 → 105.66 | 230.51 → 166.82 | 1.60× | 30/32 |
| Analyzed | 10 | 11.66 → 13.62 | 24.01 → 24.75 | 0.92× | 15/32 |
| Analyzed | 100 | 13.65 → 15.59 | 27.77 → 26.34 | 0.99× | 13/32 |
| Analyzed | 500 | 37.54 → 30.56 | 95.15 → 85.39 | 1.27× | 24/32 |
| Deep | 10 | 15.81 → 19.60 | 40.94 → 161.89 | 0.78× | 9/32 |
| Deep | 100 | 16.39 → 17.72 | 74.42 → 52.82 | 1.01× | 16/32 |
| Deep | 500 | 33.33 → 35.27 | 70.24 → 52.46 | 1.06× | 20/32 |

### Repeat the query comparison

Use the same disposable database requirements as above. Change the baseline checkout to
`910b2462c9cf120c53a6f03797e618762456e292` (#678) and run the same command.
The driver selects the one-read comparison for that revision.
The replay used local commit `aaa69733d74c540d262c5975d9d0ce0e1599fbbf` before the merge.
The SHA-256 of `shared/control_plane/agent_operation_store.py` was
`c304a39c017f070eb78d23d5daa7a7ba41fd27ecd5feff9223380024c65417f8`.

The deep fixture adds 99 older successes per role and one newer running attempt
for each matching agent ID in a second company. It analyzes the tables before timing.
Both blocks start each condition with a new schema. Each page size gets one warmup per checkout
and 16 alternating pairs. Block two reverses condition order, page order and the first measured checkout.
Each entry under `blocks` has its own `regimes`, pages and raw observations.

### Decision and repeat checks

The [measured pairs](idle-heartbeat-query-samples-2026-12-29.json) include the discarded query and all follow-ups.
Each group maps a condition and page limit to two blocks. Each pair lists the old and new times in nanoseconds,
in that order regardless of which checkout ran first. Warmups are excluded.
Pool the two blocks within a group for the table. The nearest-rank p95 of 32 values is the second largest value.

The initial trials used `22e0f5b566bd988b7610f69c801ad4d366d53c63` with only the query changed.
We required at least 12 wins in each block of 16 fresh 500-role pairs and a paired speedup of at least 1.25×.
We checked for slowdowns above 10% with at least 12 losses per block in other conditions.

- `scalar` moved the latest run ID inside the page selection. We discarded it after just 9 wins in 32 analyzed 500-role pairs and a paired speedup of 0.81×.
- `lateral` won 13 and 14 fresh 500-role pairs at 1.66× and 1.67×.
  A separate query plan check showed 500 latest-run probes in place of 1,000.
  Shared buffer hits fell from 11,027 to 6,018. Fewer hits alone do not guarantee lower latency.
- `tail` repeated both initial p95 increases over 20%. In 128 pairs per case, analyzed 500-role p95 rose from 72.28 to 81.01 ms.
  Deep 100-role p95 rose from 44.56 to 55.77 ms. The two blocks disagreed on the size and direction of the latter change.
- `confirmation` tested that remaining deep 100-role increase in 512 new pairs.
  Median latency fell from 18.76 to 17.35 ms. The p95 rose from 40.80 to 42.66 ms.
- `replay` contains the results in the table. Its two 10-role p95 increases above 20% prompted the `small` check.
  In 512 additional pairs per case, fresh p95 moved from 31.05 to 31.35 ms and deep p95 from 35.44 to 32.34 ms.
  The corresponding medians moved from 14.41 to 12.61 ms and 13.70 to 13.16 ms.

The last checks used two independent blocks of 256 pairs for each selected case.
We would reject the change for any result difference, a pooled median increase above 10%,
or a p95 increase above 20% in both blocks or in the pooled sample.
None of those limits were exceeded. These synthetic scans on a shared host do not establish production tail latency.
