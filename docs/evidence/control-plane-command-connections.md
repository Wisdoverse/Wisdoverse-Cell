# Control Plane command connections

See [Budget read cost](budget-group-read-cost.md) for the comparison with 8,192 historical charges and the separate SQL statement trial.

Baseline revision `430bdf8673f5630d43203ca64942362a25304784`. The candidate shares a request-scoped session between authorization and the route. Resource GETs retain their existing shared read session.

The baseline needed two simultaneous connections for one reassign request and returned HTTP 500 with a one-connection pool. PostgreSQL also detected a different failure when concurrent runs acquired implicit foreign-key key-share locks during settlement. Each final work-item status update then tried to take `FOR UPDATE` on the same company row. The candidate uses `FOR NO KEY UPDATE` for that company lock, which permits the key-share locks and still serializes company writers. Work-item locks, transaction boundaries, and company-first ordering remain intact. [PostgreSQL row-level locks](https://www.postgresql.org/docs/18/explicit-locking.html#LOCKING-ROWS)

## Reproduction

Use a disposable PostgreSQL database and set `TEST_DATABASE_URL`. Install the project's Python requirements. Run the same measurement driver from each worktree.

~~~bash
set -eu
driver="${MEASUREMENT_DRIVER:-$PWD/scripts/measure_control_plane_commands.py}"
reports="$(mktemp -d)"
baseline="$reports/baseline"
candidate="$reports/candidate"
git worktree add --detach "$baseline" 430bdf8673f5630d43203ca64942362a25304784
git worktree add --detach "$candidate" "${CANDIDATE_REVISION:-HEAD}"
git -C "$baseline" rev-parse HEAD > "$reports/revisions"
git -C "$candidate" rev-parse HEAD >> "$reports/revisions"
sha256sum "$driver" >> "$reports/revisions"

for concurrency in 1 4; do
  if test "$concurrency" = 1; then samples=28; else samples=16; fi
  batch=0
  for revision in "$baseline" "$candidate" "$candidate" "$baseline"; do
    batch=$((batch + 1))
    (
      cd "$revision"
      PYTHONPATH="$PWD:${PYTHONPATH:-}" python "$driver" \
        --pool 8 --concurrency "$concurrency" --samples "$samples" --warmups 2
    ) > "$reports/c${concurrency}-${batch}.json"
  done
  python -m scripts.compare_control_plane_commands \
    --baseline "$reports/c${concurrency}-1.json" "$reports/c${concurrency}-4.json" \
    --candidate "$reports/c${concurrency}-2.json" "$reports/c${concurrency}-3.json" \
    > "$reports/comparison-$concurrency.json"
done
git worktree remove "$baseline"
git worktree remove "$candidate"
printf 'Reports saved in %s\n' "$reports"
~~~

Repeat with `--pool 1 --pool-timeout 1 --concurrency 1 --samples 1 --warmups 0` for the connection boundary. Repeat with `--pool 8 --concurrency 4 --samples 4 --warmups 0 --align-run-finalization` for the lock diagnostic.

In each full aligned batch, the first workflow reaches the executor after committing its claim. The other workflows then start.
All participants reach that checkpoint before the fixture starts their executors.
The second barrier waits for every executor to return before settlement starts.
The driver records the connection count at the final status update without pausing the transaction.
Warmups and partial batches run without alignment. Use the default mode to measure throughput.

The driver starts the existing acceptance server over loopback HTTP. Each process creates and drops its own UUID-named PostgreSQL schema. The same seeds, scoped operator, local process adapter, and zero-overflow pool apply to both revisions.

Each workflow creates and reassigns work, runs it with a unique idempotency key, fetches its artifact, accepts it with a reason, and closes it. Acceptance and close timings stop at their committed API responses. Verification runs after the timed batch. It checks unique runs and artifacts, matching recomputed and stored hashes, a single $0.02 charge, and the linked acceptance audit and completed work item.

SQLAlchemy cursor events count the six timed requests' statements and exclude evidence readbacks. Separate connection events count transaction begins, commits, and rollbacks. Pool peak counts simultaneous checked-out connections. The report lists each attempt, including the stage and elapsed time of a failure.

The report's `cost` section reads all new budget charges before the fixture drops its schema. It excludes charges that already exist after warmup. A test observer counts launch calls and confirmed starts of the existing local subprocess. Each confirmed start represents $0.02 of nominal fixture work. Totals include failed attempts. Per-outcome amounts use workflows with verified acceptance, close, and linked evidence.

## Lease visibility after a company lock

The [lease check](../../shared/control_plane/work_item_store.py) runs after the editor acquires the company lock.
On PostgreSQL at Read Committed, a statement can wait for a lock while retaining its earlier snapshot.
Reading the lease in that same statement could miss a competing insert.

The [concurrency test](../../tests/control_plane/test_work_item_use_cases.py) waits for PostgreSQL to confirm that the editor is blocked.
The writer inserts a running lease, settles a running lease, or resolves a recovery lease.
Each writer commits once and rolls back once in separate cases.
The editor must use the visible lease state. A denial must preserve the work item, audit and outbox.
The [store checks](../../tests/control_plane/test_work_item_store.py) cover company scope, other work, stale receipts and invalid transitions.

### Rejected combined lease read

We tested selecting a scoped lease `EXISTS` alongside the locked work item, still after the company lock.
The usual workflow used 67 statements instead of 70. One additional poll can add a statement to either version.
Reassignment, execution and close each saved one query. Close occurs after the acceptance measurement.

Repeat the command experiment above with baseline A at `665f5903d4b4e43c8b924bbd6c9dee994ff6083c`.
Use the [original driver](#loopback-calibration-on-2026-12-28) for this historical experiment.
For B, apply only the work item store change from the prototype commit in this pull request.
Its subject is `perf(work): read active execution with the locked work item`.
The following commit restores the original queries and statement limits.
Use PostgreSQL 18.7, Python 3.12.12, SQLAlchemy 2.1.10, pool size eight, a three-second pool timeout and zero dependencies.
The driver SHA-256 was `764810bbe855c91103456e8e71c0e62338a0f8a6cfd59110750a5861f56ee338`.
Run ABBA and BAAB. Group the four raw reports per arm and concurrency before calculating pooled percentiles.

All 352 measured workflows and 32 warmups passed. Each measured outcome used one local process, zero tokens and $0.02 in fixture charges.
Times are milliseconds. Each pair shows A → B.

| Clients | Order | Outcomes per arm | Accept median | Accept p95 | Close median | Close p95 | Verified per hour |
|---:|---|---:|---:|---:|---:|---:|---:|
| 1 | ABBA | 56 | 1530.7 → 1326.0 | 2768.7 → 2066.3 | 1738.2 → 1517.3 | 3223.9 → 2285.3 | 1938.8 → 2269.2 |
| 1 | BAAB | 56 | 1454.7 → 1543.5 | 3005.6 → 2633.4 | 1769.0 → 1753.0 | 3462.5 → 2961.4 | 1858.9 → 1990.7 |
| 1 | Both | 112 | 1497.7 → 1460.1 | 2888.3 → 2433.1 | 1769.0 → 1636.5 | 3390.5 → 2749.1 | 1898.0 → 2120.9 |
| 4 | ABBA | 32 | 5169.3 → 5307.3 | 8543.8 → 7223.2 | 6056.6 → 5799.1 | 9279.5 → 8051.9 | 2242.1 → 2495.4 |
| 4 | BAAB | 32 | 5243.0 → 5830.8 | 7222.8 → 12866.4 | 5729.2 → 6688.1 | 7840.6 → 13854.2 | 2409.9 → 1953.2 |
| 4 | Both | 64 | 5217.0 → 5632.6 | 8339.7 → 8884.8 | 5997.1 → 6133.3 | 8898.3 → 12419.5 | 2323.0 → 2191.2 |

Both four-client runs had slower median acceptance. Even the unchanged acceptance operation averaged 958 → 1238 ms.
Shared host load varied. These measurements cannot isolate the cause.
We kept the separate reads because the prototype showed no consistent workflow benefit.
The [100× target](roadmap-engineering-baseline-2026-12-01.md#workflow-latency-and-source-size) remains open.

## Comparing saved command reports

The [comparison command](../../scripts/compare_control_plane_commands.py) reads saved JSON without starting a service.
Use separate files for each batch. Run each comparison at one concurrency level.
The driver digest, connection pool size and timeout, dependency count, warmups and sample counts must match.
The command rejects aligned diagnostics. Regenerate older reports that lack the driver digest or pool timeout.
Record both revisions and the runtime environment alongside the reports. The digest identifies only the driver.

Verification after closure can fail even when both timings exist.
Only verified outcomes enter the median and nearest-rank p95. The command pools observations across batches.
All measured attempts contribute time, recorded costs, process starts and tokens. Warmup failures have a separate count.
With zero verified outcomes, latency and per-outcome ratios are null. Throughput is zero.
The paired speedup divides baseline latency by candidate latency.
The `acceptance_100x_met` field checks both acceptance percentiles against that pair alone.
Review completion rates, costs, approvals and effects separately. Keep the [frozen target](roadmap-engineering-baseline-2026-12-01.md#workflow-latency-and-source-size) unchanged.

### Loopback calibration on 2026-12-28

The original driver passed a socket with protocol number zero to Uvicorn.
CPython 3.12.12 checks for the TCP protocol before enabling `TCP_NODELAY` on accepted sockets.
The [driver](../../scripts/measure_control_plane_commands.py) now names TCP explicitly.
The [socket test](../../tests/unit/test_measure_control_plane_commands.py) reads the option on a real accepted connection without a time threshold.

The [standalone fixture](../../scripts/roadmap_acceptance_server.py) uses host and port binding.
The [agent entrypoint](../../docker/agents-entrypoint.sh) uses Gunicorn with a Uvicorn worker.
Neither starts the benchmark listener. Deployed socket settings remain unverified.

In a separate diagnostic, four alternating batches of twelve serial workflows used the same application at `bd6d99c0cef79e06844713d7df9d8f63757b6ca5`.
The original server sockets reported zero and the revised sockets reported one. The client always reported one.
The median wait from HTTPX response headers to the completed request was 43.43, 0.84, 0.79 and 44.06 ms across the batches.
With four clients these medians were 43.06, 1.14, 1.06 and 44.09 ms.

The calibration below used the uninstrumented drivers on a single application tree at `bd52aae08cf24154083251cf3a08cf5cb3f62ce8`.
Python 3.12.12, SQLAlchemy 2.1.10, asyncpg 0.31.0, HTTPX 0.28.1 and Uvicorn 0.46.0 ran on a shared Linux host.
Each load ran in ABBA then BAAB order. A is the original driver and B is the revised driver.
Both used eight pool slots, a three-second pool timeout and zero dependencies.
All 352 measured workflows and 32 warmups passed. Each measured workflow used 70 SQL statements, one local process, zero tokens and $0.02.

| Clients | Driver | Verified | Acceptance median / p95 in ms | Closure median / p95 in ms | Verified per hour |
|---:|---|---:|---:|---:|---:|
| 1 | A | 112 | 532.7 / 943.9 | 639.7 / 1118.1 | 5186 |
| 1 | B | 112 | 250.2 / 842.9 | 281.8 / 1013.8 | 8622 |
| 4 | A | 64 | 801.4 / 1410.3 | 884.8 / 1543.0 | 13677 |
| 4 | B | 64 | 969.3 / 1856.6 | 1141.5 / 2049.9 | 11409 |

Both orders improved serial medians and worsened four-client medians. Serial p95 increased in the second order, from 672.2 to 1220.5 ms.
Load varied during the trial. A shorter wait for a response body does not imply faster completion under contention.
These results measure a driver change. They cannot establish an application speedup or satisfy the [frozen target](roadmap-engineering-baseline-2026-12-01.md#workflow-latency-and-source-size).

Use the application revision above for every batch. Keep driver groups separate.
The comparison command rejects a pair with different driver digests.

| Driver | SHA-256 |
|---|---|
| A | `764810bbe855c91103456e8e71c0e62338a0f8a6cfd59110750a5861f56ee338` |
| B | `f8af35b04e7961e270caa2d6b2cab54421f24588f8d3e62b6ffee9b44924e59e` |

Run this from the checkout containing driver B with a disposable PostgreSQL database.
Pool verified observations separately for each driver and load. Divide verified counts by elapsed measurement hours across the same group.

~~~bash
set -eu
reports="$(mktemp -d)"
git worktree add --detach "$reports/app" bd52aae08cf24154083251cf3a08cf5cb3f62ce8
cp "$reports/app/scripts/measure_control_plane_commands.py" "$reports/A.py"
cp scripts/measure_control_plane_commands.py "$reports/B.py"
sha256sum "$reports"/[AB].py
for clients in 1 4; do
  samples=28
  if test "$clients" = 4; then samples=16; fi
  batch=0
  for arm in A B B A B A A B; do
    batch=$((batch + 1))
    (
      cd "$reports/app"
      PYTHONPATH="$PWD:${PYTHONPATH:-}" python "$reports/$arm.py" \
        --pool 8 --concurrency "$clients" --samples "$samples" --warmups 2
    ) > "$reports/c$clients-$batch-$arm.json"
  done
done
git worktree remove "$reports/app"
printf 'Reports saved in %s\n' "$reports"
~~~

### Matched product comparison on 2026-12-28

We ran driver B on both application revisions using the same environment and settings as the calibration.
The [baseline](#reproduction) was `430bdf8673f5630d43203ca64942362a25304784`.
Set `CANDIDATE_REVISION=c4f625a562d4dd2171dc3c1926d1c0e426adcc8f` and run the [reproduction](#reproduction) with driver B.
Repeat with the revision order reversed in a fresh report directory.
Keep the baseline and candidate labels attached to revisions when pooling the two orders.
For each load, pass all four baseline files and all four candidate files to the comparison command.

| Clients | Revision | Verified / attempted | Acceptance median / p95 in ms | Closure median / p95 in ms | Verified per hour | Recorded / nominal USD per verified outcome |
|---:|---|---:|---:|---:|---:|---:|
| 1 | Baseline | 112 / 112 | 220.7 / 294.3 | 254.4 / 370.5 | 13636.7 | 0.020 / 0.020 |
| 1 | Candidate | 112 / 112 | 209.2 / 303.3 | 242.4 / 347.8 | 14443.8 | 0.020 / 0.020 |
| 4 | Baseline | 19 / 64 | 2571.4 / 3693.7 | 2612.5 / 3722.4 | 1524.5 | 0.02105 / 0.06737 |
| 4 | Candidate | 64 / 64 | 752.9 / 1326.6 | 859.5 / 1533.6 | 14464.2 | 0.020 / 0.020 |

All 32 warmups passed. Every measured attempt started one local process. No model tokens were recorded.
At four clients the baseline failed 44 run requests and one artifact read.
It recorded $0.40, including one charge on a failed attempt. Its nominal cost was $1.28.
The candidate recorded the full $1.28 across 64 verified outcomes.

The serial median improved in both orders. The serial p95 worsened in both orders.
The pooled acceptance ratios were 1.055× and 0.971× for one client, then 3.415× and 2.784× for four clients.
Four-client latency compares different numbers of successes. Check throughput and failures alongside the percentiles.
Neither load meets the paired 100× goal. The original 516 / 796 ms reference and 5.16 / 7.96 ms target remain unchanged.

### Local command comparison on 2026-12-27

Set `CANDIDATE_REVISION=f168181480d7b786b383b8696735f671d85a5717` before the [reproduction](#reproduction) to select the measured application.
Use driver A from the [calibration](#loopback-calibration-on-2026-12-28) by setting `MEASUREMENT_DRIVER` to its absolute path.
The driver SHA-256 was `764810bbe855c91103456e8e71c0e62338a0f8a6cfd59110750a5861f56ee338`.
The shared Linux host used Python 3.12.12, SQLAlchemy 2.1.10 and PostgreSQL 18.7.
Both revisions used a pool of eight with a three-second timeout and no dependencies.
All 16 warmups succeeded. The two batches per revision give a limited picture of variation.

| Workers | Revision | Verified / attempts | Acceptance median / p95 (ms) | Close median / p95 (ms) | Verified per hour | Recorded / nominal USD per verified outcome |
|---:|---|---:|---:|---:|---:|---:|
| 1 | Baseline | 56 / 56 | 2,972.2 / 5,165.9 | 3,523.7 / 5,947.1 | 997.3 | 0.020 / 0.020 |
| 1 | Candidate | 56 / 56 | 2,280.8 / 4,474.5 | 2,671.8 / 5,273.0 | 1,257.5 | 0.020 / 0.020 |
| 4 | Baseline | 5 / 32 | 9,465.3 / 11,072.7 | 10,094.3 / 12,266.1 | 212.5 | 0.080 / 0.128 |
| 4 | Candidate | 32 / 32 | 7,719.3 / 14,727.4 | 8,249.3 / 16,131.6 | 1,439.1 | 0.020 / 0.020 |

With one worker, the paired median and p95 ratios were 1.30× and 1.15×.
The four batch medians in execution order were 3,806.8, 2,528.2, 2,180.0 and 2,254.1 ms.
With four workers, 27 baseline attempts failed during the run request.
All 32 baseline attempts started a process. Recorded charges totaled $0.40 and nominal charges totaled $0.64.
The candidate recorded $0.64 for 32 starts. No batch recorded model tokens.
The four-worker p95 increased. The five successful baseline observations make that comparison especially uncertain.
These synthetic command results do not establish browser latency or live business acceptance.

## Session and lock changes

Two independent batches per revision ran in baseline, candidate, candidate, baseline order. Each batch used a fresh schema and two untimed warmups. All warmups completed. The shared host's CPU load varied.

| Workers | Revision | Verified / attempted | Pool peak | Attempts/s | Verified/s |
|---:|---|---:|---:|---:|---:|
| 1 | Baseline | 56 / 56 | 2 | 1.50 | 1.50 |
| 1 | Candidate | 56 / 56 | 1 | 1.42 | 1.42 |
| 4 | Baseline | 9 / 32 | 8 | 1.12 | 0.31 |
| 4 | Candidate | 27 / 32 | 4 | 1.92 | 1.62 |

All 23 baseline failures at four workers were PostgreSQL deadlocks during Run. The five candidate failures returned HTTP 502 during Run. A separate 48-attempt diagnostic run reproduced the HTTP 502 and recorded `ConnectionResetError: Connection lost` on the failed process execution.

The one-connection baseline failed on reassign with a pool checkout timeout. The candidate completed the same workflow. With four aligned runs and an eight-connection pool, the baseline completed one and the candidate completed all four.

| Workers | Revision | Acceptance p50 / p95 (ms) | Acceptance range (ms) | Close p50 / p95 (ms) | Close range (ms) |
|---:|---|---:|---:|---:|---:|
| 1 | Baseline | 516 / 796 | 375–921 | 628 / 965 | 452–1,047 |
| 1 | Candidate | 586 / 713 | 420–730 | 712 / 856 | 524–881 |
| 4 | Baseline | 3,119 / 4,473 | 2,072–4,473 | 4,111 / 4,603 | 2,210–4,603 |
| 4 | Candidate | 1,888 / 2,511 | 1,008–2,781 | 2,063 / 3,003 | 1,175–3,011 |

Whole-workflow percentiles cover verified completions. Failure counts and throughput include every attempt. Baseline C4 failure time was 1,754–4,170 ms. Candidate C4 failure time was 891–1,824 ms.

The candidate's sequential acceptance median rose 70 ms. Its p95 fell 83 ms. Baseline batch acceptance medians were 445 and 612 ms. Candidate batch medians were 569 and 633 ms. Create and artifact GET also moved despite identical SQL and transaction counts for those operations. This sample establishes the connection reduction. The sequential latency difference remains uncertain on the shared host.

Per-stage medians include every attempt that reached the stage. Values are baseline → candidate.

| Operation | SQL statements on success | Transactions / checkouts on success | C1 p50 (ms) | C4 p50 (ms) |
|---|---:|---:|---:|---:|
| Create | 4 | 1 → 1 | 68 → 73 | 120 → 170 |
| Reassign | 9 | 2 → 1 | 84 → 94 | 197 → 203 |
| Run | 47 | 3 → 2 | 217 → 245 | 1,877 → 1,001 |
| Artifact GET | 2 | 1 → 1 | 58 → 63 | 60 → 95 |
| Accept | 8 | 2 → 1 | 81 → 90 | 102 → 144 |
| Close | 14 | 2 → 1 | 98 → 111 | 138 → 213 |
| **Successful workflow** | **84** | **11 → 7** | | |

Run uses a second transaction after the execution checkpoint. On C4, artifact through close had nine baseline observations and 27 candidate observations. The repeated latest-run read occurs during close, after the acceptance timing window.

## Early stdin close

The local process adapter now tolerates the expected stdin pipe closure when a child exits before reading input. It still checks the exit code and validates bounded output. The real-child regression covers valid output, a nonzero exit, and invalid output.

The C4 follow-up reused the original workload and pool. Each revision ran two fresh eight-attempt batches in baseline, candidate, candidate, baseline order. All warmups completed.

| Revision | Verified / attempted | Pool peak | Attempts/s | Verified/s | Acceptance p50 / p95 (ms) | Close p50 / p95 (ms) |
|---|---:|---:|---:|---:|---:|---:|
| Baseline | 4 / 16 | 8 | 1.04 | 0.26 | 3,696 / 4,047 | 3,870 / 4,219 |
| Candidate with stdin fix | 16 / 16 | 4 | 1.69 | 1.69 | 1,861 / 2,433 | 2,153 / 2,650 |

All 12 follow-up baseline failures were PostgreSQL deadlocks. The C1 observations above apply to the session and lock changes.

## Cost over all attempts

For this comparison, use four workers, an eight-connection pool, and eight measured attempts per batch. Run the baseline, candidate, candidate, and baseline. Each batch uses a fresh schema and two untimed warmups. The candidate's measured application revision is `2933aee`.

| Arm | Verified outcomes | Durable budget total (failed) | Confirmed starts total (failed) | Nominal fixture total (failed) | Durable budget / outcome | Nominal fixture / outcome |
|---|---:|---:|---:|---:|---:|---:|
| Baseline | 2 / 16 | $0.24 ($0.20) | 16 (14) | $0.32 ($0.28) | $0.12 | $0.16 |
| Candidate | 16 / 16 | $0.32 ($0.00) | 16 (0) | $0.32 ($0.00) | $0.02 | $0.02 |

Batch outcomes in execution order were 2, 8, 8, and 0 out of 8. The baseline had twelve PostgreSQL deadlocks and two HTTP 502 errors during Run. One excluded baseline warmup also returned HTTP 502.

All 32 measured attempts launched the fixture subprocess. The baseline used eight starts per verified outcome and the candidate used one. Two failed-attempt charges persisted on the baseline. The process count includes work from attempts whose settlement rolled back.

Each arm recorded zero input and output tokens. The local fixture did not call a model provider. Provider invoices and actual CPU cost are outside this measurement. The sample ran under heavy shared-host contention. The results describe synthetic cost per verified outcome for this sample.

## Historical barrier verification

The following measurements used an earlier driver. Its second barrier waited after settlement writes and before the final work-item status update.

GitHub Actions reported a Run timeout on `4d1e9c0`. The previous driver could hold the lead settlement transaction open as another workflow tried to claim work. The initial claim uses a company `FOR UPDATE` lock. The lead settlement already held a key-share lock on that company.

A staggered reproduction released three followers when the lead reached the old settlement barrier. PostgreSQL's `pg_blocking_pids` showed a claim waiting on the lead, which was idle in its transaction. The batch completed 0 of 4 workflows, with one Run HTTP 500 and three Run read timeouts.

With both barriers, the original application revision `430bdf8` still completed only 1 of 4 workflows. PostgreSQL detected three deadlocks after all four attempts reached the settlement barrier. All four fixture processes started, including the three failed attempts.

On application revision `27f8d29`, three fresh four-connection trials each used nine measured attempts and two warmups. All 27 attempts and six warmups completed. Each trial included two staggered full batches and one ordinary tail. The 24 aligned attempts held zero checked-out connections at the executor barrier and one at finalization. Each verified outcome recorded one process start and a $0.02 fixture charge.

## Continuous integration

The public Python suite includes the three real-child process cases.
The PostgreSQL gate checks one connection, two concurrent workers without barriers and four aligned workers with a partial final batch.
The [CI workflow](../../.github/workflows/ci.yml) rejects missing, skipped or failing cases.

## Operator control between process polls

The [termination case](../../tests/control_plane/test_execution_governance.py) uses one PostgreSQL connection, zero overflow and an allowlisted child.
The first control read left that connection checked out while the child waited.
An authorized terminate request timed out after three seconds.

Each poll now finishes its own read transaction before waiting again.
It preserves a transaction that was already open, including uncommitted changes.
The query still checks the execution and owner. A missing match still stops the process.
The regression checks a denied request, a committed termination decision, child exit, one settlement and a cancelled outcome without acceptance.
A separate local probe exercised pause, resume and termination with zero connections held between polls.

The [driver](../../scripts/measure_control_plane_commands.py) compared `895ffaf` with the poll change on PostgreSQL 18.7.
Each series used eight pool slots, two warmups per batch and no barriers.
Four batches per revision alternated in forward and reverse order across two blocks.
The table gives median and nearest-rank p95 times through acceptance.

| Clients | Attempts per batch | Verified per revision | Before (ms) | After (ms) |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 8 | 32 | 544 / 836 | 541 / 932 |
| 4 | 8 | 32 | 1,234 / 3,026 | 1,948 / 3,640 |
| 4 | 16 | 64 | 1,078 / 1,928 | 950 / 2,006 |

All 256 measured workflows started one local process and recorded one $0.02 charge each. All 48 warmups passed.
Run used 46 statements in both revisions. Checkouts and commits rose from two to three for these short runs.
Each independent poll adds a transaction. The four-client medians moved in opposite directions across series on this shared host.
The result establishes control availability under the tested contention. It establishes no general latency improvement.
## Concurrent run usage

The [run store tests](../../tests/control_plane/test_agent_run_store.py) check two writers on one PostgreSQL run.
The second session retains a cached copy while the first updates usage and finishes the run.
The tests confirm that the second writer waits for the first transaction.

| First transaction | Cost, USD | Input tokens | Output tokens | Status |
| --- | ---: | ---: | ---: | --- |
| Commit | 1.50 | 160 | 75 | `succeeded` |
| Rollback | 1.00 | 60 | 35 | `running` |

Both the returned run and a fresh read must match the applicable row.
Previously a committed first update could disappear from the totals. The second session could also return the earlier status.

Each usage update adds three increments to the database row and returns its current values.
PostgreSQL serializes these writes on the run row. At read committed isolation, each waiting update uses the latest committed version.
The caller still controls commit and rollback.

The run store uses `UPDATE RETURNING` to persist a status change and return the updated run in one statement.
When a status update omits usage, the store returns the current usage totals.
The caller controls transition validation and the transaction.

A separate PostgreSQL 18.7 probe blocked one, two or four writers before releasing the run row.
It used the model and tool accounting paths with synthetic amounts and a local event recorder.
Both single-writer controls passed on `ccaa30f`. All seven concurrent cases lost increments despite retaining the individual usage records.
After the change, all nine totals matched the committed records plus the initial values.
The sample used exactly representable costs. Floating-point addition can still round.
This check excludes duplicate billing requests, concurrent replacement of totals and budget admission.

## Reassignment and blocking under concurrent writes

On `d9cd12628`, reassigning an item read its status before taking the write
lock. A second transaction could commit a move from blocked to running while
the assignment waited. The assignment then restored the old blocked status.
Blocking an item could similarly restore the previous owner. The PostgreSQL
[two-writer regression](../../tests/control_plane/test_work_item_use_cases.py)
reproduces both results on that revision.

Both commands now derive the change and its audit event from the row they
locked. Assignment changes only the supplied ownership fields. Blocking
preserves ownership. The store still takes the company lock before the item
lock, checks active execution, and verifies acceptance evidence on completion.
It returns the persisted record with its undrained aggregate. The application
use case drains the aggregate and stages audit and outbox records within the
same transaction. A repeated close yields no new lifecycle audit.
The [loopback test](../../tests/integration/test_control_plane_command_connections.py)
now allows six SQL statements for reassignment and eight for closure on the accepted workflow fixture.
Before the event drain change, these operations used ten and fourteen statements.
A one-connection loopback run after moving the event drain measured exactly
six statements for reassign and eleven for close.

The loopback driver ran eight workflows per batch, in base, updated, updated,
base order, with two warmups per batch, one worker and eight pool slots. Both
arms verified 16/16 outcomes, with one process start and a recorded $0.02 per
outcome. Total statements fell from 87–88 to 77–80. Acceptance p50 and
nearest-rank p95 were 1,936 and 3,907 ms on the base, and 2,804 and 8,763 ms
on the updated code. Throughput was 0.38 and 0.24 verified outcomes/s,
respectively. These shared-host observations show a latency increase in this
trial. The reason to ship the change is the corrected concurrent behavior and
the reproducible reduction in database round trips. The workflow speed target
remains open.

## Claim and settlement order

The earlier company lock fix addressed competing foreign key checks on the company row.
It left a different cycle between an incoming claim and a finishing execution.

1. Settlement inserts usage, which takes a foreign key lock on a budget policy.
2. A claim locks the company, then waits for that policy.
3. Settlement needs the company lock to update the work item.

PostgreSQL can abort either transaction. The adapter may already have finished when settlement rolls back.
The [recovery guide](../runbooks/product-governance.md#execution-decisions-and-recovery) covers affected runs.

Claims, settlement and operator recovery now take the same company lock before the lease or budget rows.
Heartbeat recovery follows that order because an invalid recovery candidate can lead to a claim in the same transaction.
A claim commits before starting the adapter. The adapter runs outside the company lock.
Settlement looks up the owning company from the execution ID, then checks the locked lease owner, run and state.

The [company lock](https://www.postgresql.org/docs/18/explicit-locking.html#LOCKING-ROWS) conflicts with itself.
For one company, at most one participating transaction can hold it.
A waiter cannot hold the lease or budget lock needed by that owner.
This rules out the cycle above for these paths. It also serializes finalization until commit.
Other writers, mixed versions and external effects fall outside this argument.

The claim still locks the budget policy. It reads charges and open call holds together, then reads active execution reservations separately.
Without serialization, a settlement could move a reservation to usage between those reads.
The first read would miss the charge and the second would miss the reservation.

The [regression cases](../../tests/control_plane/test_execution_governance.py) hold the company row with `FOR UPDATE` in a separate session.
This stronger lock also blocks the old foreign key check on the company.
The tests wait for PostgreSQL to report the blocked transaction.
They then check the budget policy, lease and reservation with `SKIP LOCKED`.
The original store locked the lease and reservation before waiting. With the new order, all three rows remain available.
Each case checks a single effect, charge, artifact and terminal run event.
Normal settlement records the measured $0.10. Operator recovery records the $0.30 ceiling as an estimate.

Both schedules keep a run in the worker session while the company lock holder changes the report revision.
Previously, the database returned the locked row but the session reused its older metadata.
Merging the cost flag then erased the committed revision during both settlement and recovery.
The [settlement store](../../shared/control_plane/execution_store.py) refreshes the run in the existing locking query.
A fresh session checks the revision alongside the charge, evidence and terminal event.
The test covers a committed update made before settlement acquires the company lock.

### Concurrent command sample

Use the [driver](../../scripts/measure_control_plane_commands.py) from the revised tree in both worktrees.
Run the reproduction above with four workers, eight pool slots, 12 samples, two warmups and a three-second pool timeout.
Leave alignment disabled. The order was base, change, change, base. All warmups succeeded.

| Revision | Verified / attempted | Deadlocks | Starts | Usage rows | Recorded cost | Verified per second | Acceptance p50 / p95 (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `e2377f1` | 9 / 24 | 15 | 15 | 9 | $0.18 | 0.349 | 3,508.7 / 5,916.5 |
| Company first (`632826d`) | 24 / 24 | 0 | 24 | 24 | $0.48 | 1.453 | 2,081.7 / 3,279.8 |

Six failed baseline attempts started the local process without recording usage. Each fixture start represents $0.02 in synthetic cost.
Each revised attempt started one process and recorded one charge. Neither version used a model provider.
Throughput divides verified outcomes by the elapsed time for all attempts, including failures.
The timer stops before evidence checks and cost reconciliation.
Latency uses verified outcomes only, with the median and nearest-rank p95.
The host was busy and the baseline lost most requests. These samples cannot establish a general speedup or a production service level.

### Late responses after recovery

The operator can reconcile an expired execution before the original adapter responds.
The initial lock change preserved the recorded charge but returned HTTP 500 to the original caller.
A successful response also caused the runner to attempt settlement twice.
The runner now handles adapter errors before attempting a single ledger operation.
A rejected ledger write rolls back before the API handles the conflict.

Three authenticated API cases let the operator recover first.
The adapter then reports success, failure or an uncertain effect.
Each original request returns HTTP 409 with `execution_owner_lost`.
The recovered run keeps one estimated charge, one artifact and one terminal event.
Two fault cases interrupt settlement after the database flush.
They verify that the original reservation remains available for reconciliation and no partial charge survives.

## Model and tool budget decisions

Model and tool guards count recorded charges, open call holds and active execution reservations for the selected policy ID.
The configured period selects the policy. It does not filter historical charges on this path.
Execution claims apply their period window to charges. Both paths count outstanding reservations and holds until settlement or release.

The [guard tests](../../tests/control_plane/test_budget_guard.py) cover exact limits, charge order, old charges, model restrictions and missing policies.
For example, $0.10 plus $0.20 fits a $0.30 limit.
Adding a positive charge to a fully spent budget exceeds the limit, even when the displayed total stays unchanged.

Both SQL adapters group equal prices and multiply their decimal values by the row counts.
The guard adds the estimate before comparing the total with the limit.
Use the decision and reason for enforcement. The reported floating-point amounts can round to the same value.

Custom guard stores must return a `BudgetAmount` from both `get_budget_usage_amount` and `get_outstanding_budget_amount`.
Implement the [guard store protocol](../../shared/control_plane/budget_guard_ports.py) before enabling call reservations.
Its `usd` field now holds a `Decimal`. Use `as_float()` at existing float boundaries.
Conversion rejects infinity and positive amounts that would become zero.
The SQL adapters retain `get_budget_usage_total` for callers that need a float.

### Local checks

The [admission tests](../../tests/control_plane/test_budget_holds.py) queue two $0.10 calls behind one company lock.
Both callers first read the $0.40 limit. A writer settles the $0.40 hold for $0.20 and lowers the limit to $0.30.
After commit, exactly one call fits. After rollback, the original hold remains and neither call fits.
Removing the policy refresh allowed both calls after commit.

A rational arithmetic reference checked twelve charge histories in both orders against three adjacent limits on SQLite and PostgreSQL.
Of 144 decisions, the previous implementation refused 13 valid calls and allowed 20 over budget.
The updated comparisons matched every reference decision.
These deliberately selected boundary cases do not estimate the frequency of production errors.

Another 36 cases exercised both model entry points and the metered tool wrapper on both databases.
The checks used simulated providers and handlers. Denied calls produced no dispatch, usage row or publication.

### Concurrent spending

**Before per-attempt reservations.**
A PostgreSQL 18.7 probe started with $0.01 recorded per policy.
It held each simulated response until every concurrent caller passed its check.
Each successful call cost its estimate. The table shows final recorded totals in USD.

| Entry point | Policy limit | One call | Two calls | Four calls |
| --- | ---: | ---: | ---: | ---: |
| Metered tool | 0.11 | 0.11 | 0.21 | 0.41 |
| `complete` | 0.025639 | 0.025639 | 0.041278 | 0.072556 |
| `create_messages` | 0.025639 | 0.025639 | 0.041278 | 0.072556 |

These checks shared the same balance until another usage record committed.
With exactly one estimate remaining, `n` identical successful calls could exceed the limit by `(n - 1) × estimate`.
One additional tool trial recorded only the successful call when the other handler raised after starting.

**With enforced reservations.**
The repeated PostgreSQL probe used the same policy limits, starting charges and simulated prices.
Each entry point received one, two, four and eight simultaneous requests.
The first admitted call waited while its competitors attempted admission.
A separate session observed one committed hold before the response.
An extra request during the wait and another after settlement both failed admission.

Each of the twelve groups dispatched once and recorded one charge and one usage event.
The metered tool finished at $0.11. Both model entry points finished at $0.025639.
In a separate two-request trial, the admitted tool returned failure.
Its hold remained open without a charge. Its competitor and both later requests could not dispatch.
The [mixed-call tests](../../tests/control_plane/test_budget_holds.py) cover model and tool competition for one policy.

Neither probe contacted a provider. The holds reserve estimates.
Actual prices, additional billable activity and delayed provider invoices can still exceed those estimates.

## Failed executor charges

The HTTP and local process adapters previously discarded the bill when a valid v1 result reported failure.
Both charged an estimate of $0.10 for measured amounts of $0.02 and zero.
A reported $0.20 allowed another $0.10 reservation against a $0.25 company budget.

The [billing regression](../../tests/control_plane/test_execution_governance.py) uses a $0.10 ceiling and two applicable budget policies.
Each valid result produces one failed run and one charge per policy.
Operating metrics count the cost once across those policies.

| Report, USD | Type | Settled, USD | Result |
| ---: | --- | ---: | --- |
| 0.00 | Measured | 0.00 | Adapter failure |
| 0.02 | Measured | 0.02 | Adapter failure |
| 0.20 | Measured | 0.20 | Ceiling exceeded |
| 0.02 | Estimated | 0.10 | Adapter failure |
| 0.20 | Estimated | 0.20 | Ceiling exceeded |

Both overspend cases block the next dispatch because $0.20 plus $0.10 exceeds $0.25.
The initial fix accepted JSON `false` and `true` as measured charges of $0 and $1.
The v1 response now requires a numeric amount and a boolean estimate flag when present.
Four additional cases per adapter reject both boolean amounts, a quoted amount and a quoted estimate flag.
The HTTP cases retained both reservations for reconciliation. The zero-exit process cases charged the estimated ceiling.

An independent local run repeated all 18 cases on PostgreSQL with loopback HTTP and real subprocesses.
Each HTTP case received one request. These checks cover successful transport and zero-exit processes.
The fixture reports synthetic amounts. Provider invoices and historical corrections require separate owner review.

## Execution budget totals

The [claim tests](../../tests/control_plane/test_execution_governance.py) cover the UTC day, month, quarter and total periods.
Each period includes its start. Every open reservation counts, regardless of age.
A policy permits a claim when spend, open reservations and the proposed ceiling sum to at most its limit.

### Why the decision is order independent

Consider a fixed ledger while the company and policy locks hold.
Interpret each finite stored floating-point price and limit using its shortest round-trip decimal string.
Keep the fixed-point reservations and ceiling in dollars. Preserve smaller tool charges.

Each charge belongs to exactly one group for its policy and price.
For a price `v` appearing `n` times, the contribution is `n × v`.
The separate reservation query has the same partition property.
This keeps a charge from repeating once per reservation.

A binary64 decimal string requires at most 309 integer places and 324 fractional places.
A signed 64-bit row count adds at most 19 integer places.
One more covers carry across the two totals and the bounded ceiling.
The 660-digit context covers all 653 places and traps inexact arithmetic.
Every partial sum of nonnegative contributions fits the same bound.
By induction, adding each group gives the exact sum of its rows and the preceding groups.
Any ordering therefore yields the same comparison.
This argument covers stored values. It cannot restore precision lost before storage.

The old floating-point sum sometimes denied $0.10 after charges of $0.10 and $0.20 against $0.40.
It also allowed $0.10 after thirteen $0.01 charges against $0.22999999999999998.
Across 36 selected SQLite and PostgreSQL boundary cases, the old checks gave 11 false denials and two false allowances.
All updated decisions matched a per-row rational reference.
The 513-policy case checks denial order, approval preservation and one launch after correction.

### Local measurements

Compare the claim store from `61d71ea` with the grouped implementation on PostgreSQL 18.7.
Both used the same authenticated ASGI workflow and a local process.
The fixture issued real commands through closure in fresh schemas created from table metadata.
Each case used four blocks in ABBA or BAAB order.
Each block ran one warmup and four measured workflows.
Four concurrent clients shared one company. The pool had eight connections.

Empty fixtures start before the warmup with no usage.
Populated fixtures start with 256 charges, 256 settled reservations and one active reservation per policy.
The two populated cases have equal spend.
The table gives before and after values. Times are milliseconds.
Claim time includes fetching the groups. Acceptance time starts at work creation.
Each sample has eight measurements per version. Nearest-rank p95 is the observed maximum.

| Fixture, policies | Clients | Budget reads | Median claim | Median acceptance | p95 acceptance |
|---|---:|---:|---:|---:|---:|
| Empty, 0 | 1 | 0 → 0 | 33.3 → 23.4 | 342.8 → 323.2 | 486.6 → 562.3 |
| Empty, 1 | 1 | 2 → 2 | 111.4 → 94.0 | 838.5 → 736.5 | 1321.5 → 1161.6 |
| Empty, 1 | 4 | 2 → 2 | 937.6 → 889.2 | 2696.0 → 3970.6 | 5097.4 → 4722.3 |
| Empty, 4 | 1 | 8 → 2 | 58.9 → 34.2 | 398.7 → 354.5 | 697.7 → 500.1 |
| Approval, 4 | 1 | 8 → 2 | 210.8 → 165.5 | 1285.4 → 1236.6 | 1593.4 → 1870.2 |
| Empty, 32 | 1 | 64 → 2 | 208.3 → 74.4 | 919.9 → 613.7 | 1073.8 → 848.7 |
| Empty, 32 | 4 | 64 → 2 | 1528.2 → 836.5 | 4967.6 → 3681.1 | 5457.3 → 4691.0 |
| Repeated price, 32 | 1 | 64 → 2 | 922.6 → 207.9 | 2385.8 → 1246.1 | 3102.8 → 2079.7 |
| Distinct prices, 32 | 1 | 64 → 2 | 771.1 → 644.5 | 1662.2 → 1387.3 | 2556.3 → 1843.4 |

All 144 measured workflows and 36 warmups completed.
The 2,208 measured charge rows include charges shared by several policies. Count each execution once for cost reporting.
The approval cases consumed 20 approvals including warmups. No approval denial launched a process.
Two separate checks kept the approval available when an old reservation blocked the claim.

The single-policy median rose with four clients despite a lower median claim time.
The shared host and small samples limit timing comparisons.
Up to 512 policies share two budget reads. Distinct prices can still produce one result per charge.
These checks omit network sockets, remote providers, migrated production data and deployment acceptance.

## Execution policy selection and settlement

The [execution store](../../shared/control_plane/execution_store.py) still locks the company before selecting active policies.
Company policies apply to every claim. Agent, work item and goal policies apply when their scope ID matches.
The role's explicit policy also applies, even outside those scopes.

For a fixed company and policy set, the SQL disjunction has the same five branches as the previous in-memory filter.
SQLAlchemy emits `IS NULL` when an absent scope ID must match a stored null.
Each matching policy appears once, including a policy that also matches the explicit ID.
Ordering by budget ID preserves the first denial. The existing company lock still serializes competing admissions and policy edits.

Settlement validates the reservations and builds one usage record for each policy before changing their states.
The session flushes all charges and reservation updates together before locking the run.
The caller still owns the transaction. A flush can issue several database commands.

The [PostgreSQL tests](../../tests/control_plane/test_execution_governance.py) inspect the available policy rows from a second session with `FOR UPDATE SKIP LOCKED`.
They verify the reserved IDs and count flushes containing new usage rows for one and four policies.
Three separate local checks used 507 policies with five applicable and one paused.
The claim locked 506 rows before filtering moved into SQL. It now locks the same five policies it reserves.

### Measured policy workloads

The local comparison used PostgreSQL 18.7, SQLAlchemy 2.1.10 and eight connections without overflow.
It compared `ecdbd0e` with that revision plus the selection and settlement changes above.
The SHA-256 prefixes of the modified execution and budget stores were `fb5edbc1ce40f310` and `0db774c04aa16b22`.

A local variant of the [command driver](../../scripts/measure_control_plane_commands.py) recorded policy rows, cursor calls and flushes.
Each workflow created, reassigned and ran one work item, read its artifact, accepted it and closed it.
All clients used the same company. The single policy covered its total spending.
The twelve policies covered company, goal and agent spending across total, daily, monthly and quarterly periods.
Each unrelated policy covered a different work item in that company.

Each combination ran in baseline, candidate, candidate, baseline order. The second pass reversed both revision and workload order.
Each trial verified two warmups and eight measured workflows. The table excludes the 128 warmups.
Each cell compares 32 baseline workflows with 32 candidate workflows in milliseconds.
The run column measures only the run request. Acceptance and closure start at workflow entry.
Values show baseline → candidate. The p95 uses nearest rank.

| Applicable | Unrelated | Clients | Run median | Acceptance median | Closure median | Closure p95 |
|---:|---:|---:|---:|---:|---:|---:|
| 1 | 0 | 1 | 198.1 → 210.2 | 448.1 → 472.1 | 530.1 → 547.9 | 680.5 → 744.9 |
| 1 | 0 | 4 | 493.6 → 469.3 | 923.7 → 922.2 | 1,040.3 → 1,012.7 | 1,416.2 → 1,288.1 |
| 1 | 500 | 1 | 208.2 → 186.2 | 465.0 → 444.3 | 552.5 → 516.3 | 726.8 → 549.3 |
| 1 | 500 | 4 | 638.4 → 583.0 | 1,057.8 → 1,170.9 | 1,144.1 → 1,268.1 | 1,560.4 → 1,546.2 |
| 12 | 0 | 1 | 243.2 → 196.0 | 499.9 → 457.4 | 582.2 → 535.6 | 886.9 → 611.9 |
| 12 | 0 | 4 | 628.6 → 529.8 | 1,113.0 → 954.0 | 1,222.0 → 1,037.8 | 1,484.4 → 1,486.8 |
| 12 | 500 | 1 | 283.6 → 208.4 | 557.6 → 467.8 | 638.6 → 547.8 | 828.2 → 654.0 |
| 12 | 500 | 4 | 906.8 → 539.6 | 1,520.2 → 1,010.6 | 1,649.1 → 1,122.0 | 2,436.2 → 1,827.0 |

With twelve policies, the run request used 46 cursor calls instead of 68.
Usage inserts and reservation updates accounted for two calls instead of 24. One policy used two calls on both revisions.
SQLAlchemy counts one cursor call for a batch. Network round trips and server operations can differ.
With 500 unrelated policies, selection returned 501 → 1 or 512 → 12 rows.

All 512 measured workflows verified the evidence hash, acceptance, closure, lease, reservations and charges.
Each revision started 256 fixture processes at USD 0.02 each, or USD 5.12 in simulated execution costs.
Its 1,664 policy charges share those executions. No provider received a request.
The one-policy closure median increased in two workloads. The twelve-policy p95 increased slightly with four clients and no unrelated policies.
Shared host load varied. These measurements establish local workload costs only.

## Run evidence at equal timestamps

Each snapshot includes up to 100 approvals, 100 budget usage records and
100 audit events for one company and run. Each query orders rows by
creation time, then by its primary ID, both descending. The database applies
the limit after sorting. IDs break ties within the database collation.
They do not establish which event happened first.

The [ordering tests](../../tests/control_plane/test_run_evidence_order.py)
reverse insertion order for two tied rows and for 101 rows with one newer
record. The newer record has the lowest ID. PostgreSQL and SQLite must
return the same expected IDs in both layouts.

On PostgreSQL 18.7, reversing the inserts previously changed which tied
records appeared at the cutoff. The new queries produced identical lists
for both layouts. Existing artifacts retain their original content and hashes.

## Run evidence lookup cost

The [migration](../../migrations/versions/20261226_run_evidence_indexes.py)
adds a partial B-tree index on `run_id` for approvals, budget usage and
audit events. Rows without a run stay outside the indexes. The queries
retain their company filter, sort order and limit.

### PostgreSQL plans

The PostgreSQL 18.7 fixture contained three matches, 10,000 rows from
other runs in the same company and one foreign row per table.
The test alternated unindexed and indexed blocks in ABBA order.
Each block used three warmups and ten measured plans per statement with
`EXPLAIN (ANALYZE, BUFFERS, TIMING OFF)`.

| Read | Median shared buffer hits before | Median shared buffer hits after |
|---|---:|---:|
| Approvals | 501 | 4 |
| Budget usage | 223 | 4 |
| Audit events | 334 | 4 |

Buffer hits count repeated visits. Each statement had a median of zero
shared blocks read in both versions. The indexes used 1,253,376 bytes together.
A separate 128-row insert sample added about two buffer hits per row. Those inserts
rolled back. The sample excludes commit and storage flush costs.
Plans for three rows without history and for 101 matching rows showed
little change.

The same fixture also ran with 50,000 unrelated rows per table.
Each block measured 15 plans per statement, or 45 plans in total.
The indexes used 6,144,000 bytes together.
Median shared blocks read remained zero for each statement in every block.

| ABBA block | Indexes | Sum of median execution times | Sum of median buffer hits |
|---|---|---:|---:|
| 1 | Absent | 39.146 ms | 5,367 |
| 2 | Present | 0.275 ms | 15 |
| 3 | Present | 0.351 ms | 15 |
| 4 | Absent | 41.357 ms | 5,367 |

The execution time ratios were 142.3× for blocks 1 and 2 and 117.8× for blocks 4 and 3.
These ratios cover three warm database statements. They exclude planning,
client work, process startup, settlement writes and human review.

### Workflow sample

The [command driver](../../scripts/measure_control_plane_commands.py)
ran authenticated workflows with local processes and an eight-connection
pool. A local harness seeded zero-cost history for the same company.
It timed the three run-scoped reads through SQLAlchemy cursor events.
These timings include client overhead. They exclude other work during
settlement and do not measure total lock duration.

Each row below compares 24 attempts per version. Four blocks alternated
the versions in ABBA or BAAB order. Each block used two warmups and
12 measured attempts. All 288 measured attempts reached acceptance and
closure. Each produced one process start and one USD 0.02 fixture charge.
The 48 warmups also passed.

The zero and 10,000 row samples used the initial implementation pair.
The 50,000 row sample compared `185b9a3` with the same index changes on that base.
Compare versions within each row. Host load and application revisions varied between samples.

Times are milliseconds. Acceptance pairs show the median and the
nearest-rank 95th percentile. Read times show the median sum per attempt.

| Prior rows per table | Clients | Acceptance before | Acceptance after | Reads before | Reads after |
|---:|---:|---:|---:|---:|---:|
| 0 | 1 | 801.75 / 1075.70 | 807.74 / 1322.90 | 11.16 | 8.73 |
| 0 | 4 | 1264.70 / 3680.23 | 1270.40 / 2555.18 | 7.76 | 8.74 |
| 10,000 | 1 | 766.29 / 3155.10 | 684.07 / 890.57 | 28.89 | 7.20 |
| 10,000 | 4 | 1698.13 / 2274.53 | 1290.79 / 1804.63 | 34.97 | 14.71 |
| 50,000 | 1 | 445.65 / 495.78 | 412.02 / 455.99 | 44.95 | 2.33 |
| 50,000 | 4 | 855.34 / 1469.13 | 728.84 / 1037.38 | 48.90 | 4.00 |

The host was shared. Empty-history medians increased slightly. Small
samples and variable host load limit comparisons of tail latency.
The buffer counts and timings do not establish a general speedup.

## Dependency checks at creation and claim

The API accepts up to 100 dependencies. Creation checks membership in the same company.
The claim checks completion again under the existing company lock.
Each step reads the requested IDs and statuses in one query. Empty lists require no query.
The stored list retains its order and duplicates. Creation still reports the first missing or foreign ID.

The [PostgreSQL dependency test](../../tests/control_plane/test_execution_governance.py) checks 122 ordered lists.
It covers every list of length zero through two over eight local statuses, one missing ID and one foreign ID.
Nine more lists put a blocker between two completed IDs. Two repeat inaccessible IDs in opposite orders.
Creation accepted 80 lists. The test inserted the other 42 directly to check how claims handle existing invalid rows.
Only the empty list and one or two copies of the local completed ID allowed a claim.

Two deliberate changes passed the earlier examples. Both failed these checks.
Reversing the lookup reported the foreign ID before an earlier missing ID.
Checking only the last status allowed a claim with a queued dependency followed by a completed one.

A second PostgreSQL session changed a completed dependency to failed while the claimant retained the old object.
The previous claim issued a ticket. The new scalar query saw the committed failure.
The claim returned `work_item_dependency_not_accepted` without creating a lease or reservation.
This fixture simulates stored drift. It uses a direct database write.

### Measurement

Compare baseline `43a2e5887c896c65245527d3289b12224622e25c` (A) with the dependency change (B).
Use the [reproduction procedure](#reproduction) with the same candidate driver in both worktrees.
Pass `--dependencies 0` and `--dependencies 100` for each block.
Reverse their order in even blocks. Run ABBA at concurrency one then four.
Repeat with BAAB at concurrency four then one. Leave executor alignment disabled.
Use eight connections, two warmups per block and 28 serial or 16 concurrent samples.

The driver seeds completed dependencies before warmup. Real HTTP calls create, reassign and run work through a local process.
The timer ends after artifact retrieval and acceptance. The driver also closes each item and verifies the persisted outcome.
The table gives pooled median and nearest-rank p95 times in milliseconds.

| Concurrent clients | Dependencies | Samples per revision | A median | B median | A p95 | B p95 |
|---:|---:|---:|---:|---:|---:|---:|
| 1 | 0 | 112 | 646.5 | 657.8 | 1171.5 | 1877.6 |
| 1 | 100 | 112 | 1070.9 | 681.9 | 2825.1 | 1351.6 |
| 4 | 0 | 64 | 1442.7 | 1213.9 | 4443.4 | 2165.9 |
| 4 | 100 | 64 | 3411.2 | 1726.5 | 5596.1 | 3527.4 |

All 704 measured workflows and 64 warmups passed. Each revision started 352 measured processes and recorded 352 synthetic charges totaling USD 7.04.
No measured run used model tokens. The shared host had variable load. Serial control latency increased in both rounds.
These timings establish no production latency guarantee.

With 100 distinct dependencies, creation and claim together issued two dependency queries instead of 200.
The six commands used 80 SQL statements after the change and 278 before it.
Creation used five and execution used 47. The zero-dependency control used 78 statements on both revisions.
The PostgreSQL integration test checks the creation and execution limits separately.

## Operating metrics and concurrent charges

The [cost snapshot test](../../tests/control_plane/test_operating_metrics.py) uses two PostgreSQL sessions under Read Committed.
The reader observes a running job before the writer records a failure.
The writer revises a separate acceptance after the reader starts the cost query.
The writer then commits a $0.125 ceiling charge.
The first report must retain the unmetered run. The next report must include the charge and remove the coverage gap.

The previous implementation read the usage ledger eight times.
Committing after each read in separate trials produced seven inconsistent reports.
One showed a ceiling charge count of one and a ceiling amount of zero.
Version B reconciled run costs, charges and their coverage in one statement.
Approval, acceptance and reservation queries still had separate snapshots in version B.

### Local scorecard measurements

One client called `get_metrics` on PostgreSQL 18.7 using one session per dataset and a fixed observation time.
The [store](../../shared/control_plane/operating_metrics_store.py) had these SHA-256 digests during the comparison.

- A, previous, `10c63682a2561337d9cc6a64f9517f319595c0fed622c30893c9e75724ee1764`
- B, combined, `1921bf94d5d836f06af7b940a6c22e7afc872f6fc58e907e0d291aec5eb2566d`

Each four-row group included two policy rows for one execution and two separate charges.
Every eighth group omitted the run ID. Another company had one failed run and one charge.
Both versions returned identical metrics on these fixtures.

After checking query counts, the client warmed up with ABBA and repeated ABBA BAAB six times.
Each column reports 24 measured calls per dataset. Times are milliseconds. The p95 uses the nearest rank.

| Usage rows | Runs | A median | B median | A p95 | B p95 |
|-----------:|-----:|---------:|---------:|------:|------:|
| 0 | 0 | 34.9 | 23.2 | 73.3 | 40.1 |
| 40 | 10 | 36.2 | 25.2 | 64.7 | 40.0 |
| 10,000 | 2,500 | 216.9 | 75.5 | 373.1 | 116.4 |
| 100,000 | 25,000 | 1,850.8 | 579.6 | 2,185.7 | 688.9 |

Total statements fell from 22 to 12 in each dataset. One statement read usage.
The shared host had variable load. These measurements exclude HTTP, browser rendering, provider calls and outcome execution.

### Reading related values during concurrent writes

The same PostgreSQL test now commits four changes during one report.
The reader observes the previous values within each group. Its next report observes the committed values.
Restoring each of the three older query groups below failed its corresponding assertion.

| Concurrent change | Inconsistent result before grouping |
|-------------------|--------------------------------------|
| A process failed | Zero failed runs and one adapter error |
| A pending approval arrived | One pending approval without an age |
| An execution reserved $0.125 | One estimate with a total of $0 |

Version C read each group in one statement. The whole report used eight statements with separate snapshots.
Its store digest was `137a54e257ad8b4130481397bca37f4912a6b84b40ef542682400f8a131f8bba`.

Two further comparisons used the same ordering, sample counts and timing method.
The A and C comparison reused the original data shape.
The B and C comparison added one lease and one pending approval per run.
Every fourth lease had no reservation. Each other lease had two matching reservations.
Both versions in each pair returned identical results.

| Usage rows | A median | C median | B median with leases | C median with leases | B p95 with leases | C p95 with leases |
|-----------:|---------:|---------:|---------------------:|---------------------:|------------------:|------------------:|
| 0 | 47.0 | 24.4 | 26.1 | 22.2 | 48.0 | 29.9 |
| 40 | 43.1 | 22.1 | 22.4 | 17.6 | 30.9 | 28.6 |
| 10,000 | 227.7 | 76.2 | 97.1 | 85.2 | 180.3 | 117.4 |
| 100,000 | 2,459.0 | 693.5 | 702.3 | 666.6 | 878.1 | 835.6 |

Compare values within each pair. The datasets and host load differed across comparisons.

### Cost per accepted outcome

A local PostgreSQL test ran three synthetic reports through the HTTP executor.
An operator accepted two reports, revised one decision and then ran the third report.
The reader paused after the first cost query while the operator submitted the revision and the third request.

| Committed state | Accepted | Full cost | Reservation total | Full cost per outcome | Reservation total per outcome |
|-----------------|---------:|----------:|------------------:|----------------------:|------------------------------:|
| Before revision | 2 | $0.04 | $0.20 | $0.02 | $0.10 |
| After revision | 1 | $0.04 | $0.20 | $0.04 | $0.20 |
| During the third run | 1 | $0.04 | $0.30 | $0.04 | $0.30 |
| After settlement | 1 | $0.06 | $0.30 | $0.06 | $0.30 |

Version C returned two accepted outcomes with $0.06 in costs and $0.30 in reservations.
Those ratios were $0.03 and $0.15. Neither was valid for the committed work.
The Prometheus gauge also reported $0.03.

Version D reads four single-row summaries together. Each work item has one current decision pointer.
The decision primary key and company and work item filters prevent duplicate matches.
Empty inputs produce a single aggregate row. Combining the summaries preserves their counts.
The same test returned the first row above and a $0.02 gauge.
Another trial reran an accepted work item. The claim removed the previous acceptance and reserved the third amount together.
Version C returned the same invalid ratios. Version D returned the original committed values.
Version D used six statements. At that point, other metric groups still read independent snapshots.
The [current HTTP endpoints](../runbooks/control-plane-metrics.md#read-related-values-together) share a snapshot across queries within each request.

The local comparison used version C and version D with store digest `041dfa3441fc38fd4e435ec1180de297995f21a0a3a840e7dae4a05fb606c4e3`.
It reused the lease dataset above and added one work item per run.
Each group of three runs contained a failure, an accepted result and a rejected result, in that order.
The final group could be incomplete.

Three trials used the same PostgreSQL settings and timing method. The middle trial reversed the order.
Each dataset had 72 measured reads per version. Every corresponding response matched.
The table gives pooled times in milliseconds.

| Usage rows | C median | D median | C p95 | D p95 |
|-----------:|---------:|---------:|------:|------:|
| 0 | 18.3 | 15.8 | 24.9 | 23.9 |
| 40 | 19.0 | 16.8 | 27.7 | 23.5 |
| 10,000 | 88.4 | 80.7 | 128.2 | 110.4 |
| 100,000 | 718.2 | 690.5 | 1,018.2 | 937.9 |

Individual trials varied. At 100,000 rows, p95 rose from 795.8 to 862.2 ms in the first trial.
It fell in both later trials. These results cover the local store under varying host load.

### Goal-linked acceptance

The [scorecard](../runbooks/control-plane-metrics.md#read-goal-linked-acceptance) adds current work counts to the cost statement.
Each company work item joins at most one latest run. A second ranking selects one fallback review when both pointers are absent.
Explicit pointers match at most one primary key. The fallback and explicit cases exclude each other.
An accepted item must have a successful latest run, so it also contributes to attempted work.
Consequently, the count cannot exceed the denominator. The rate is undefined for zero attempts.
This argument assumes the current primary keys and ranking rules. It does not validate historical artifact contents.

An early draft scanned 2,500 approvals for each of 2,500 work items.
A distinct work count reduced this to one approval scan. The draft never shipped.
An explicit executor can differ from the owner. Matching only the executor missed two of three pending items in a local API check.
Matching the reviewed owner snapshot counted all three, including an unassigned item.

The [API tests](../../tests/control_plane/test_api.py) cross three agent assignments with narrow and wide inputs.
With 100 earlier keys, the stored summary dropped the server-supplied work snapshot.
Two cases counted zero blockers before reassignment and one afterward on both SQLite and PostgreSQL.
With 101 keys, changing only a dropped field produced distinct approval requests with identical summaries.
The intent covers every input.

Six additional cases exposed stale counts after a user change or missing counts after manual wake on both databases.
New pending work approvals store both owner IDs separately from the input summary.
Run and retry use the server snapshot that supplied the dispatch input.
An injected reassignment before the claim left that snapshot intact. The old review counted zero against the new owner.
Manual wake ignores owner data in the request and uses the validated work row.

Two paired trials measured the scorecard query before the owner-pair correction against separate baselines on PostgreSQL 18.7.
The first baseline was version D. The second was the query at `bf08b04e`, before the cost changes.
Each four usage rows represented one work item with a run, a pending approval and a lease.
The fixture included failed work, accepted and rejected outputs, overlapping reservations and work without estimates.
The client checked every unchanged response field and independently calculated the added work counts.
Each trial used four warmups per dataset, then six repetitions of ABBA followed by BAAB.
Each version had 24 timed reads per dataset. Times below are milliseconds.

| Baseline | Usage rows | Baseline median | With scorecard | Baseline p95 | With scorecard p95 |
|----------|-----------:|----------------:|---------------:|-------------:|-------------------:|
| D | 0 | 16.6 | 25.2 | 35.1 | 56.0 |
| D | 40 | 19.7 | 31.0 | 29.5 | 36.8 |
| D | 10,000 | 93.8 | 143.8 | 122.1 | 203.1 |
| D | 100,000 | 655.3 | 1,131.2 | 851.9 | 1,550.6 |
| `bf08b04e` | 0 | 32.1 | 23.7 | 39.4 | 37.4 |
| `bf08b04e` | 40 | 35.1 | 25.1 | 53.3 | 35.9 |
| `bf08b04e` | 10,000 | 207.9 | 128.7 | 233.2 | 147.5 |
| `bf08b04e` | 100,000 | 1,813.3 | 1,104.1 | 2,137.2 | 1,488.5 |

Version D and the new query both used six statements and read usage once.
The earlier main revision used 22 statements and read usage eight times.
The new counts increased latency against version D in all four datasets.
These single-client store timings exclude HTTP, browser and provider latency. Variable host load limits comparisons across trials.

## Run evidence reads at settlement

Execution and runtime plugins use [one query](../../shared/control_plane/run_evidence_store.py) for the approval, usage and audit IDs in a run artifact.
Each subquery filters by company and run, sorts by descending creation time and primary key, then takes at most 100 rows.
Unique primary keys give tied timestamps a total order. Each list has its own cutoff.
PostgreSQL builds three arrays in one statement. SQLite aggregates each ordered page as JSON.
The caller still owns the transaction.

### Reusing the locked run on 2026-12-28

The governed PostgreSQL path reads the run three times after dispatch.
Settlement locks the row, the aggregate validates completion, and the API returns the persisted result.
A prototype used the locked row for validation and returned the updated row directly.
SQLite kept the original reads because it cannot provide this row lock.

The [settlement test](../../tests/control_plane/test_execution_governance.py) compares the returned run with a fresh read under one and four policies.
The completion event and the response must identify the same stored artifact.
The test retains these checks after removal of the prototype.

The timings below come from the December 28 experiment.
The pull request replays the same store and execution changes on a later base that includes assignment checks.
A PostgreSQL replay on that base confirmed three run reads before the change and one in the prototype for both policy counts.
It checked the final evidence again after removing the prototype. The replay did not repeat the timing trial.

To repeat the comparison, fetch the pull request head that added this section.
Find `perf(execution): trial reuse of the PostgreSQL settlement row and update result` in its commit history.
Use that commit for B and its second ancestor along the first-parent chain (`B~2`) for A.
Replace the fixed baseline in the reproduction script with A and set `CANDIDATE_REVISION` to B. Use the batch orders below.
Both revisions contain the [calibrated driver](#loopback-calibration-on-2026-12-28) with SHA-256 `f8af35b04e7961e270caa2d6b2cab54421f24588f8d3e62b6ffee9b44924e59e`.
Run the [reproduction](#reproduction) on PostgreSQL 18.7 with CPython 3.12.12 and SQLAlchemy 2.1.10.
Use eight connections, a three-second pool timeout and zero dependencies.

1. Run ABBA then BAAB for each client count. Warm up twice per batch.
   Measure 28 attempts per batch with one client and 16 with four.
2. Repeat in adjacent pairs using two warmups and eight attempts per batch.
   Run `AB BA BA AB BA AB AB BA AB BA BA AB`.
   Run both loads for each pair. Start with one client on odd pairs and four on even pairs.
3. Pool raw attempts with the comparator in each trial and load. Include failed attempts in cost and throughput.

All 736 measured workflows and 128 warmups passed. Each measured outcome used one local process, zero tokens and $0.02 in synthetic charges.
The typical workflow used 70 statements in A and 68 in B. Three single-client workflows used one extra statement each.
The run step accounted for both saved reads. Times are milliseconds. Each pair shows A → B.

| Clients | Trial | Outcomes per arm | Accept median | Accept p95 | Close median | Close p95 | Verified per hour |
|---:|---|---:|---:|---:|---:|---:|---:|
| 1 | ABBA | 56 | 252.8 → 244.7 | 485.4 → 397.3 | 290.9 → 278.2 | 525.7 → 450.8 | 11399.7 → 12124.9 |
| 1 | BAAB | 56 | 352.4 → 285.3 | 545.5 → 464.8 | 379.4 → 329.4 | 620.5 → 495.8 | 8902.3 → 10403.6 |
| 1 | Both orders | 112 | 294.4 → 263.7 | 496.5 → 454.3 | 331.2 → 309.6 | 583.3 → 495.5 | 9997.4 → 11198.5 |
| 1 | Adjacent pairs | 96 | 326.7 → 372.7 | 1114.2 → 1673.4 | 372.4 → 425.1 | 1555.5 → 1798.8 | 6493.6 → 5646.0 |
| 4 | ABBA | 32 | 795.7 → 833.1 | 1339.7 → 1372.4 | 910.9 → 951.7 | 1517.6 → 1476.1 | 14397.4 → 13880.9 |
| 4 | BAAB | 32 | 790.9 → 799.8 | 1290.7 → 1101.8 | 881.0 → 891.1 | 1364.2 → 1210.4 | 14173.1 → 14818.3 |
| 4 | Both orders | 64 | 792.7 → 818.1 | 1290.7 → 1220.9 | 894.6 → 943.5 | 1379.2 → 1288.2 | 14284.4 → 14334.3 |
| 4 | Adjacent pairs | 96 | 1076.0 → 1489.7 | 3661.9 → 5707.9 | 1165.9 → 1643.3 | 3866.1 → 6008.0 | 7630.0 → 5804.6 |

The adoption rule required a repeatable improvement without regression in acceptance median, p95 or throughput at either load.
In twelve adjacent pairs, B had a lower median six times with one client and three times with four.
It improved throughput in eight and four pairs respectively. Shared host load varied substantially during replication.
The smaller SQL count did not establish a workflow gain. The original implementation remains in service.

### Concurrent charge and audit

At `74ab937ae`, PostgreSQL READ COMMITTED could expose a charge and its audit in different snapshots.
The [two-session test](../../tests/control_plane/test_run_evidence_order.py) starts with one committed charge and its audit.
The reader locks the run and starts building the artifact.
A second session commits another charge and its audit immediately after the usage query returns.
Both old adapters persisted the second audit without its charge. The stored hash still verified.

One PostgreSQL statement uses one snapshot for all three subqueries.
A transaction committing after that snapshot cannot contribute any rows to the statement.
The test reads the persisted artifact from a fresh session and checks that only the first pair appears.
It also verifies that the second pair committed. This argument concerns visibility, independent of each list's cutoff.
The snapshot excludes later commits and cannot guarantee completeness at artifact commit time.

The same suite checks pending writes, disabled autoflush, shuffled ties, empty lists, foreign companies, unrelated runs and independent cutoffs.
It compares both adapters with full records from the owning stores and an independent ordering on SQLite and PostgreSQL.

### PostgreSQL 18.7 measurements

A serial comparison alternated `74ab937ae` and the snapshot query in one process using ABBA and BAAB blocks.
Each adapter and fixture had four warmups and 24 timed calls per implementation.
The small fixture had one charge and one audit.
The larger fixture had 121 approvals, 123 charges and 125 audit events, plus 21 excluded rows per type.
Timing covered artifact creation through the artifact, audit and outbox inserts. The client verified all three rows before rolling back each sample.
All 192 calls and 32 warmups matched ordered IDs and hashes. Pre-insert reads fell from three to one.
The table reports median and nearest-rank p95 latency in milliseconds.

| Adapter | Fixture | Three reads | One snapshot |
|---|---|---:|---:|
| Execution | Small | 20.3 / 473.5 | 20.0 / 293.7 |
| Execution | Larger | 50.5 / 144.0 | 18.2 / 89.5 |
| Runtime | Small | 169.3 / 403.4 | 155.7 / 351.5 |
| Runtime | Larger | 56.5 / 644.4 | 30.5 / 290.7 |

The [loopback driver](../../scripts/measure_control_plane_commands.py) used four clients, eight pooled connections, a 30-second pool timeout and no dependencies.
Eight blocks followed ABBA BAAB order. Each had two warmups and eight timed workflows.
All 64 workflows and 16 warmups reached closure. The measured workflows started 64 children and recorded USD 1.28 in synthetic charges.
Run statements fell from 46–47 to 44–45.
Acceptance median and p95 moved from 8,614 / 17,657 ms to 8,132 / 16,739 ms.
Host CPU pressure samples ranged from 84% to 95%. This sample cannot establish a stable speedup or the 100× target.

### Earlier adapter comparison at `74ab937ae`

A fixed-input PostgreSQL comparison captured identical SQL text, parameters and statement order before and after the shared adapter change.
All 300 selected IDs and the recomputed artifact hash matched.
Four concurrent loopback workflows and one warmup reached closure. The four measured attempts started four children and recorded USD 0.08.
This conformance check did not establish a workflow speedup. Sharing the adapter removes 83 implementation lines.

### Rejected single-statement projection

A prototype selected the same IDs in one statement using three independently limited branches.
A separate fixture linked 121 entries per type to one run and added 21 excluded rows per type.
All 80 measured assemblies and 30 warmups selected the same 100 ordered IDs per type and reproduced the same artifact hash.

| Enriched evidence fixture | Existing reads p50 / p95 (ms) | Prototype p50 / p95 (ms) |
|---|---:|---:|
| Evidence statements | 78.6 / 398.7 | 11.1 / 157.5 |
| Complete evidence assembly | 237.6 / 1,093.4 | 76.6 / 413.0 |

The [command driver](../../scripts/measure_control_plane_commands.py) used PostgreSQL 18.7, an eight-connection pool, real child processes and synthetic charges.
Each pair compared `86bec21d6` with a frozen prototype on that base.
Each block had two warmups and eight timed workflows without dependencies.

| Concurrent clients | Pairs | Workflows per revision | Existing acceptance p50 / p95 (ms) | Prototype p50 / p95 (ms) |
|---:|---:|---:|---:|---:|
| 1 | 5 | 40 | 2,085 / 6,161 | 1,993 / 4,786 |
| 4 | 5 | 40 | 4,993 / 11,337 | 7,191 / 12,838 |
| 4, separate confirmation | 6 | 48 | 6,071 / 14,742 | 7,735 / 20,840 |

All 256 timed workflows and 64 warmups reached acceptance and closure.
Each timed workflow started one child, recorded USD 0.02 and used zero model tokens.
The confirmation used BAAB, ABBA and BAAB blocks after the local test suites finished.
The prototype's median improved in four confirmation pairs. The other two increased by more than four seconds.
Median host CPU pressure exceeded 87% for both revisions. Shared load limits causal attribution.
Both four-client samples had worse pooled median and tail latency, so that revision retained three reads.

## Acceptance and closure after a concurrent change

[Outcome review](../../shared/control_plane/outcome_store.py) takes the company lock before the work item lock.
A separate statement then reads the artifact, latest scoped run and receipt.
The latest run depends on start time and run ID, independently of the artifact.
A closure requires an explicit receipt and a matching artifact ID.
Historical reviews without a pointer use the newest receipt by creation time and ID.

[Eight regression cases](../../tests/control_plane/test_outcome_acceptance.py) retain an old receipt in the session while updating the underlying row.
They change the verdict, artifact ID, hash or run ID before closure or replay.
All eight cases failed on `d5e41669c`. Both commands now refresh the receipt before deciding.
Four PostgreSQL cases block a command on the company lock while a competing writer inserts a newer run.
The command honors a committed rerun and ignores a rolled-back rerun.
The [Lean model](../../proofs/Evidence.lean) assumes preordered rows. SQLite and PostgreSQL exercise the actual queries.

### Isolated measurement

The [loopback driver](../../scripts/measure_control_plane_commands.py) ran with PostgreSQL 18.7, one client, eight connections and no dependencies.
The baseline used `d5e41669c`. Only the outcome store changed between arms.
Eight batches followed ABBA BAAB order. Each used a fresh schema, two warmups and six measured workflows.
Both arms verified 24 outcomes with one process, USD 0.02 in synthetic charges and zero model tokens per outcome.

| Measurement | Baseline | Updated |
|---|---:|---:|
| Statements for acceptance / closure | 9 / 11 | 7 / 8 |
| Workflow to acceptance, p50 / nearest-rank p95 (ms) | 2,387 / 3,722 | 1,810 / 3,081 |
| Range of batch medians to acceptance (ms) | 1,182–2,995 | 1,162–1,909 |
| Acceptance request, p50 / p95 (ms) | 215 / 560 | 166 / 514 |
| Closure request, p50 / p95 (ms) | 277 / 1,303 | 213 / 1,084 |
| Verified outcomes per hour, including closure | 1,345 | 1,688 |

The acceptance timer excludes closure. The updated arm had a lower median in three of four pairs.
Host CPU pressure exceeded 90% at each batch start. The timing ranges overlap.
This successful synthetic workload leaves the mixed browser workload, live costs and 100× target unverified.

## Audit append and outbox staging

At `a17cd3bbb`, the audit adapter flushed before validating the budget event.
A caller could catch the validation error and commit other changes.
That commit recorded the audit without an outbox entry.
A corrected retry with the same key returned the earlier audit and never staged the missing event.

The [audit adapter](../../shared/control_plane/audit_event_store.py) now prepares the receipt before adding the audit.
Both rows flush together. The caller still owns the transaction.
The [concurrent command test](../../tests/control_plane/test_work_item_use_cases.py) checks the full snapshot immediately after append with autoflush disabled.
It then forces a database error and checks rollback and retry after the competing writer commits or rolls back.
[Regression tests](../../tests/control_plane/test_audit_event_store.py) change the target ID, target type or action.
They commit after rejection, retry twice and check the receipt link.
A fourth case checks rollback with autoflush disabled.
All four failed before the change on SQLite and passed afterward on SQLite and PostgreSQL 18.7.

The [Lean model](../../proofs/Delivery.lean) covers one initially unused domain audit key across serialized attempts before retention.
It proves that the first valid commit determines both IDs and exhibits a lost retry under the old ordering.
The [conformance driver](../../tests/lean_conformance.py) compares all 16 two-attempt validation and commit schedules with SQLite.
The model excludes concurrent transactions and broker delivery.

### Reject either insert on PostgreSQL

The [insert tests](../../tests/control_plane/test_audit_event_store.py) add a transaction-local failing constraint to each table in turn.
They require SQLSTATE `23514`. After the caller rolls back, a fresh reader must find neither row.
The caller retries the same event, commits and replays it in a new transaction.
The replay must preserve the audit, receipt ID, payload, pending state and correlation ID.
Two local mutations broke the link or replaced the receipt during replay. The earlier cases passed both mutations. These cases caught both.

### Rejected combined audit insert

A PostgreSQL prototype inserted a domain audit and staged its event in one statement.
It reduced the six-command workflow from 70 to 65 statements. Execution saved four. Close saved one after acceptance.
The single-client results did not meet the adoption rule below. Both stores retain the common flush.

Use the [command experiment](#reproduction) with A at `bd6d99c0cef79e06844713d7df9d8f63757b6ca5`.
Start B from A. Apply only the two store changes from the prototype commit in this pull request.
They affect `shared/control_plane/audit_event_store.py` and `shared/control_plane/event_outbox_store.py`.
Its subject is `perf(audit): trial one PostgreSQL command per audit and receipt`. The next commit reverts both files.
Use driver A from the [calibration](#loopback-calibration-on-2026-12-28) for this historical experiment.
The driver SHA-256 was `764810bbe855c91103456e8e71c0e62338a0f8a6cfd59110750a5861f56ee338`.
Use Python 3.12.12, SQLAlchemy 2.1.10, PostgreSQL 18.7, eight connections, a three-second pool timeout and zero dependencies.

1. Run ABBA with one client, then four. Repeat in BAAB order. Use two warmups per batch.
   Measure 28 attempts per batch with one client and 16 with four.
2. Repeat in adjacent pairs. Use two warmups and eight attempts per batch.
   Run `AB BA BA AB BA AB AB BA AB BA BA AB`. Start with one client on odd pairs and four on even pairs.
   Run each pair at both loads before continuing.
3. Use the comparator above to pool raw attempts per arm, client count and trial. Do not average percentiles.

All 736 measured workflows and 128 warmups passed. Each measured outcome used one local process, zero tokens and $0.02 in fixture charges.
Times are milliseconds. Each pair shows A → B.

| Clients | Trial | Outcomes per arm | Accept median | Accept p95 | Close median | Close p95 | Verified per hour |
|---:|---|---:|---:|---:|---:|---:|---:|
| 1 | ABBA | 56 | 488.0 → 542.6 | 696.3 → 948.3 | 577.2 → 633.0 | 776.0 → 1049.0 | 5995.5 → 5317.6 |
| 1 | BAAB | 56 | 542.8 → 488.8 | 862.6 → 602.6 | 628.9 → 569.2 | 961.7 → 687.8 | 5511.5 → 6021.7 |
| 1 | Both orders | 112 | 513.8 → 508.9 | 706.2 → 783.1 | 599.1 → 595.6 | 850.4 → 940.2 | 5743.3 → 5647.8 |
| 1 | Adjacent pairs | 96 | 539.8 → 563.5 | 928.0 → 914.0 | 626.0 → 673.2 | 1043.6 → 1053.1 | 5321.0 → 5245.0 |
| 4 | ABBA | 32 | 1245.5 → 1046.9 | 2119.7 → 1798.2 | 1415.2 → 1182.3 | 2334.7 → 1924.7 | 8971.1 → 10570.0 |
| 4 | BAAB | 32 | 850.3 → 794.1 | 1821.8 → 1194.4 | 944.1 → 875.9 | 1982.2 → 1272.0 | 12442.8 → 14445.3 |
| 4 | Both orders | 64 | 1129.3 → 979.6 | 1943.0 → 1656.9 | 1276.9 → 1073.1 | 1986.8 → 1729.3 | 10425.5 → 12207.5 |
| 4 | Adjacent pairs | 96 | 1584.5 → 1307.0 | 2316.5 → 2255.5 | 1693.6 → 1449.5 | 2529.9 → 2376.1 | 8358.4 → 8960.2 |

The first two trials disagreed on single-client latency. The replication required no regression in acceptance median, p95 or throughput at either load.
Four clients benefited again. One client had a slower median and lower throughput. Shared host load varied throughout.
Neither treatment reached the original 5.16 ms median and 7.96 ms p95 targets.

### Flush measurements

The [loopback driver](../../scripts/measure_control_plane_commands.py) used one process, one client, one schema and eight connections.
The baseline used the two append methods from `a17cd3bbb`.
After eight warmups, 32 workflows alternated baseline and updated methods in four ABBA BAAB blocks.
All workflows verified one process launch and one synthetic USD 0.02 charge.

| Per workflow | Baseline | Updated |
|---|---:|---:|
| ORM flushes through closure | 24 | 19 |
| Audit rows / outbox entries | 10 / 5 | 10 / 5 |
| Flushes containing both row types | 0 | 5 |
| Acceptance p50 / nearest-rank p95 (ms) | 5,190 / 7,891 | 5,056 / 8,701 |
| Median Python process CPU through acceptance (ms) | 220 | 210 |

An ORM flush can issue multiple SQL statements. The process CPU measurement excludes PostgreSQL and the child process.
The updated arm had lower acceptance latency in seven of 16 neighboring pairs. These samples do not demonstrate a reliable speedup.
