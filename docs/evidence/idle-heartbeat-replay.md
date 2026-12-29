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
