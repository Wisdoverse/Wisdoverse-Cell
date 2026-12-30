# Workbench list dates pilot on 2026-12-30

The date formatter change met the preset gates in this Chromium pilot.
The paired median acceptance latency ratio was 0.772 for wide lists and 0.917 for tiny lists.
The tiny lost-reply p95 rose about 6.67%, from 4,010.00 to 4,277.30 ms.

## Reproduce the pilot

Use the synthetic environment described for #720 in the [operator mix](operator-mix.md#reproduce-the-comparison).
Build A from #726 (`2db85be11598a08315e9fa1caa2994b439c45d9f`).
For B, start with A and apply just the date formatter patch to the [workbench page](../../frontend/src/widgets/control-plane-workbench/ui/control-plane-workbench-page.tsx).
In a disposable copy of A, use a checkout that includes the merged change to produce the patch.

```sh
page=frontend/src/widgets/control-plane-workbench/ui/control-plane-workbench-page.tsx
change=$(git log --format=%H --reverse -S 'function createDateFormatter(locale: string)' origin/main -- "$page" | head -n 1)
git diff "$change^" "$change" -- "$page" | git apply -C3 -
sha256sum "$page"
```

The expected SHA-256 for B is `872f5aa59575a9a37d1eb453c49d9f5b795534ae022d89bf4d8ccffad9fb0dbf`.
This change creates at most one date formatter in each goal or work list render.
Use the same lockfile, compiler and production build settings for both builds.

Run both builds against the #726 backend with the authenticated Next proxy, PostgreSQL, Redis and the local synthetic process.
The pilot used Next.js 16.5.3, Playwright 1.66.1 and Chromium 161.0.8219.4.
Use a fresh schema, one browser worker and zero retries in each batch.
Use the five scenarios in the [operator mix test](../../frontend/e2e/control-plane-operator-mix.spec.ts).

The tiny schema starts with `g_browser` as its sole goal.
The six measured rounds and one warmup round grow the tiny work list from 1 to 35 items.
For each wide schema, seed 99 older active goals and 100 older queued work items.
Use `g_fixture_{i:03d}` and `Fixture goal NNN` for goal indices 0 through 98.
Use `work_fixture_{i:03d}` and `Fixture work NNN` for work indices 0 through 99.

Use defaults and timestamps at `2024-01-01T12:30:15Z` plus `i` days.
Link all seeded work to `g_browser`.
Before every **Run work** case, including warmup, check that the UI shows the 99 filler goals and 100 work items.
The active goal makes 100 visible goals. New work displaces older work in the visible list.
Check that all 100 seeded work items stay queued.

Run one warmup round of five cases, then six measured rounds of five cases in each batch.
Exclude the warmup from timing and keep its verification checks.
Run two adjacent batches per width in each block. Alternate the first width, starting with wide.
Use `AB BA BA AB AB BA` for wide and `BA AB AB BA BA AB` for tiny.
Stop and preserve a failed batch if the driver or verification fails. Keep every measured sample on a completed run.
Keep other large local jobs out of the timing window. Record CPU, memory and I/O pressure at each batch boundary.

The result covers 12 pairs and 720 measured cases, with 288 verified acceptances and 432 refusals.
Each accepted item closed once and incurred $0.02 in synthetic charges with zero tokens.
The browser checks approval, budget, receipt, artifact and closure. The separate observer checks process launches, persisted ledger rows and pending execution state.
Reproduce the 14 launches and 14 successful starts per batch, including warmup.
Check one run, lease, settled reservation, usage row, artifact and accepted review per acceptance.
Check that all six counts stay at zero for each refusal. Use the same observer as the [operator mix](operator-mix.md#reproduce-the-comparison).
There were zero unexpected errors, skips or retries. External provider calls were zero.

## Results

The acceptance timer starts at the first **Run work** click and ends with the full acceptance response.
Normal and lost-reply cases both include approval. The lost-reply case resends the original request after the driver drops a successful upstream response.
The mix workflow timer ends when the UI enables closure or shows the refusal, or when the company scope response arrives.
Throughput counts verified acceptances per hour of batch time, including setup, refusals, checks and closure. It excludes startup, sign-in and warmup.

All durations in the table are in milliseconds. Each cell gives p50 and p95 in that order.
Each revision and width contributes 36 samples per acceptance path, 72 pooled acceptance samples and 180 workflow samples.

| Width | Timer | A p50 / p95 | B p50 / p95 |
|-------|-------|------------:|------------:|
| Wide | Normal acceptance | 2,823.09 / 5,710.45 | 2,239.02 / 3,544.48 |
| Wide | Lost reply and resend | 3,971.51 / 5,654.41 | 3,097.79 / 4,202.54 |
| Wide | Pooled acceptance | 3,297.89 / 5,654.41 | 2,765.64 / 4,063.68 |
| Wide | Mix workflow | 1,810.86 / 5,684.31 | 1,353.21 / 4,148.61 |
| Tiny | Normal acceptance | 1,882.25 / 3,146.14 | 1,745.35 / 2,775.18 |
| Tiny | Lost reply and resend | 2,600.10 / 4,010.00 | 2,049.19 / 4,277.30 |
| Tiny | Pooled acceptance | 2,131.13 / 3,767.68 | 1,878.57 / 3,234.89 |
| Tiny | Mix workflow | 1,184.18 / 3,642.53 | 1,128.78 / 3,208.39 |

Latency ratios divide B by A. The paired median takes the median of the six within-pair pooled acceptance p50 ratios.
B won five wide pairs and four tiny pairs. Ratios ranged from 0.746 to 1.020 on wide and 0.614 to 1.205 on tiny.

| Width | Preset gate | Limit | Observed |
|-------|-------------|------:|---------:|
| Wide | Paired median p50 ratio | ≤ 0.90 | 0.772 |
| Wide | Pairs with lower p50 on B | ≥ 5 of 6 | 5 of 6 |
| Wide | Pooled p95 ratio | ≤ 1.05 | 0.719 |
| Wide | Pooled normal and lost-reply p50 ratios | Both ≤ 1.05 | 0.793 and 0.780 |
| Tiny | Paired median p50 ratio | ≤ 1.05 | 0.917 |
| Tiny | Pooled p95 ratio | ≤ 1.10 | 0.859 |
| Wide | Throughput ratio B/A | ≥ 0.95 | 1.292 (375.33 to 484.85 per hour) |
| Tiny | Throughput ratio B/A | ≥ 0.95 | 1.084 (613.93 to 665.73 per hour) |

A separate Chromium check matched all 168 output fields across both lists.
It used `en`, `zh` and `ja` with `Europe/Berlin`, `Asia/Kathmandu`, `America/New_York` and `UTC`.
Each list used seven timestamp values, including DST fold, leap day, missing and invalid values. The check included same-tab re-rendering.

The shared host recorded 15.58% to 56.10% CPU pressure at batch boundaries.
Six cases per path per batch make a batch p95 the maximum. The pair ranges describe variation across six pairs.
The timer includes browser work, backend work and host scheduling. These results apply to the synthetic workload and host.
The [operator mix 100× target](operator-mix.md#latency-in-milliseconds) stays in effect.

## Recalculate the results

The [sample file](workbench-list-dates-2026-12-30.json) records one object per measured batch in run order.
Times are integer nanoseconds. `elapsed` is batch time. `normal` and `replay` are acceptance times. `workflow` includes all five scenarios.
`cpu` gives ten-second average CPU pressure at the start and end of the batch, in percent.

Run this Python code from the repository root to compare dates, counts and badges in that order.
The p50 averages the two middle values when the count is even.
The p95 uses the nearest rank. The code prints p50 and p95 for A and B, with ratios in the same order.

```python
import json
from pathlib import Path
from statistics import median

def samples(row, key):
    if key == "pooled":
        return row["normal"] + row["replay"]
    return row[key]

def percentiles(values):
    values = sorted(values)
    return median(values), values[(95 * len(values) + 99) // 100 - 1]

def throughput(rows):
    accepted = sum(len(samples(row, "pooled")) for row in rows)
    return accepted * 3.6e12 / sum(row["elapsed"] for row in rows)

for name in ("workbench-list-dates", "workbench-metric-counts", "workbench-list-badges"):
    print(name)
    batches = json.loads(Path(f"docs/evidence/{name}-2026-12-30.json").read_text())
    assert len(batches) == 24
    assert all((len(row["normal"]), len(row["replay"]), len(row["workflow"])) == (6, 6, 30)
               for row in batches)

    for width in ("wide", "tiny"):
        arms = {arm: [row for row in batches if row["size"] == width and row["arm"] == arm]
                for arm in "ab"}
        assert all([row["block"] for row in rows] == list(range(6)) for rows in arms.values())
        for key in ("normal", "replay", "pooled", "workflow"):
            a, b = [percentiles(v for row in rows for v in samples(row, key)) for rows in arms.values()]
            print(width, key, "A", *(f"{v / 1e6:.2f}" for v in a), "B", *(f"{v / 1e6:.2f}" for v in b),
                  "B/A", *(f"{new / old:.4f}" for old, new in zip(a, b)))
        ratios = [median(samples(b, "pooled")) / median(samples(a, "pooled"))
                  for a, b in zip(arms["a"], arms["b"])]
        print(width, "paired B/A", *(f"{ratio:.4f}" for ratio in ratios),
              f"median {median(ratios):.4f}, wins {sum(ratio < 1 for ratio in ratios)}/6")
        a, b = map(throughput, arms.values())
        print(width, f"verified acceptances/hour A {a:.2f} B {b:.2f} B/A {b / a:.4f}")

    pressure = [value for row in batches for value in row["cpu"]]
    print(f"CPU pressure {min(pressure):.2f}% to {max(pressure):.2f}%")
```

## Follow-up decision on metrics counts

The count formatter candidate failed the tiny-list win gate and was reverted.
Its tiny paired median ratio was 0.8967, with four wins in six pairs.

This pilot used the date pilot's B build as its control A.
Candidate B created one integer formatter on the first finite count in each metrics panel render.
It shared that formatter across 17 count fields.
Both builds used the same backend, synthetic workload, timers, batch order and fresh schemas described above.

The pilot timed 720 cases across 12 pairs.
All 52 metrics Vitest tests passed.
The separate browser check for exact count output and preservation of stale and invalid states was not run after the timing gate failed.

| Preset gate | Wide limit | Wide observed | Tiny limit | Tiny observed |
|-------------|-----------:|--------------:|-----------:|--------------:|
| Paired median pooled p50 ratio | ≤ 1.05 | 0.9246 | ≤ 0.90 | 0.8967 |
| Pairs with lower pooled p50 on B | | 5 of 6 | ≥ 5 of 6 | **4 of 6 (failed)** |
| Pooled p95 ratio | ≤ 1.00 | 0.8759 | ≤ 1.00 | 0.9922 |
| Normal and lost-reply p50 ratios | Both ≤ 1.05 | 0.8152 and 0.8410 | Both ≤ 1.05 | 0.8971 and 0.9621 |
| Verified acceptance throughput ratio | ≥ 0.95 | 1.1946 | ≥ 0.95 | 1.0315 |

Latency and throughput ratios divide B by A.
The pooled p50 rose in block 2 on wide (1.1811) and blocks 3 and 4 on tiny (1.0981 and 1.0597).
Block IDs start at zero.
At both widths, aggregate p50 and p95 fell for both acceptance paths, pooled acceptance and the full workflow.
The shared host recorded 16.89% to 57.88% CPU pressure at batch boundaries.
The timing includes browser work, backend work and host scheduling for this synthetic workload.

The [count sample file](workbench-metric-counts-2026-12-30.json) uses the same fields, units and run order.

## Follow-up decision on status and priority badges

The badge candidate failed the acceptance gates and was rejected.
Control A used the date pilot's B build.
Candidate B wrapped only `StatusBadge` and `WorkPriorityBadge` in `React.memo`.
For each declaration, use `const Name = memo(function Name(...){...});` with the original signature, body and default comparison.
Add `memo` before `useId` in the React import.
The SHA-256 of the resulting workbench page was `0bf32a310a110c59d6dc4ac801e3b57a6c7f709970a589a6362c026c17f2c20c`.

### Browser rendering screen

The screen used authenticated Chromium production builds with mocked reads.
Wide lists had 100 goals and 100 work items. Tiny lists had one goal and eight work items.
Each browser warmed up with eight tab changes per width. It then measured six groups of 24 changes between **Decisions** and **Artifacts**.
The screen checked tab selection after each change. Each measured browser also compared its English output with the control.
Two smoke checks matched 12 snapshots across three locales after list updates and a shrink.
The snapshots covered badge labels, classes, selection and approval indicators.

The timer measured renderer thread CPU time with Chromium's `TaskDuration` in `threadTicks` mode.
The [screen sample file](workbench-list-badge-screen-2026-12-30.json) records six group times in integer microseconds for each width and browser.
Each browser contributed its median group time per width.
The first two browsers form the calibration pair. The calibration ratio divides the second A median by the first A median.
The next 12 browsers form six adjacent pairs. The trial statistic takes the median of their B/A ratios.

```python
import json
from pathlib import Path
from statistics import median

screen = json.loads(Path("docs/evidence/workbench-list-badge-screen-2026-12-30.json").read_text())
assert len(screen) == 14 and [row["arm"] for row in screen[:2]] == ["a", "a"]
for width in ("wide", "tiny"):
    assert all(len(row[width]) == 6 for row in screen)
    calibration = median(screen[1][width]) / median(screen[0][width])
    ratios = []
    for i in range(2, 14, 2):
        pair = {row["arm"]: median(row[width]) for row in screen[i:i+2]}
        ratios.append(pair["b"] / pair["a"])
    print(width, f"A/A {calibration:.4f}, B/A {median(ratios):.4f}, wins {sum(r < 1 for r in ratios)}/6")
```

| Preset gate | Wide limit | Wide observed | Tiny limit | Tiny observed |
|-------------|-----------:|--------------:|-----------:|--------------:|
| A/A calibration ratio | 0.90 to 1.10 | 1.0044 | 0.85 to 1.15 | 0.9626 |
| Paired median B/A ratio | ≤ 0.90 | 0.8174 | ≤ 1.05 | 0.9848 |
| Pairs with lower renderer time on B | ≥ 5 of 6 | 6 of 6 | | 3 of 6 |

### Acceptance results

Both builds used the backend, synthetic workload, timers, batch order and fresh schemas from the date pilot.
All 24 batches passed the correctness checks. They covered 720 measured cases, with 288 verified acceptances and 432 refusals.

| Preset gate | Wide limit | Wide observed | Tiny limit | Tiny observed |
|-------------|-----------:|--------------:|-----------:|--------------:|
| Paired median pooled p50 ratio | ≤ 0.90 | **0.9607 (failed)** | ≤ 1.05 | 1.0045 |
| Pairs with lower pooled p50 on B | ≥ 5 of 6 | **4 of 6 (failed)** | | 3 of 6 |
| Pooled p95 ratio | ≤ 1.05 | 0.6737 | ≤ 1.10 | **1.2925 (failed)** |
| Normal and lost-reply p50 ratios | Both ≤ 1.05 | 1.0248 and 0.9768 | | 1.0437 and 0.9713 |
| Verified acceptance throughput ratio | ≥ 0.95 | 1.1334 | ≥ 0.95 | **0.9373 (failed)** |

Latency and throughput ratios divide B by A. The pair ratios ranged from 0.6004 to 1.0366 on wide and 0.8971 to 1.5963 on tiny.
Tiny pooled p95 rose 29.25%, from 2,959.31 to 3,824.81 ms. Tiny throughput fell from 726.24 to 680.69 verified acceptances per hour.
The shared host recorded 15.64% to 69.11% CPU pressure at batch boundaries.
The acceptance timer includes browser work, backend work and host scheduling for this synthetic workload.

The [badge sample file](workbench-list-badges-2026-12-30.json) uses the same fields, units and run order.

## Whole-row trial on #744

**Keep the current rows.** The second control batch failed before a comparison with the candidate.
The trial gives no estimate of the speed change.

### Renderer cost

Use tree `e1c3c9f3514c5d94eec94f71f26e854a638c3d0b` and the [operator mix](../../scripts/measure_operator_mix.py) with `--size wide`.
A used the original runner. B used the same build with Chromium performance counters on both acceptance paths.
Open a fresh DevTools session on the page and enable `Performance` with `timeDomain` set to `threadTicks`.
Subtract the `Performance.getMetrics` reading before the first Run timer from the reading after the acceptance receipt timer.
Each batch used a fresh fixture, one warmup round and six measured rounds.
All 240 measured cases passed the outcome checks, including 96 accepted and closed items and 144 refusals.
Each p50 below pools the 12 accepted cases in one batch.

| Pair | Order | A p50 (ms) | B p50 (ms) | B/A |
|-----:|:------|-----------:|-----------:|----:|
| 1 | AB | 1,964.60 | 2,161.10 | 1.10002 |
| 2 | BA | 2,241.34 | 2,169.84 | 0.96810 |
| 3 | BA | 2,135.56 | 2,013.53 | 0.94286 |
| 4 | AB | 2,010.67 | 2,113.17 | 1.05098 |

The median ratio was 1.00954, within the preset range of 0.90 to 1.10.
Median renderer thread time was 1,295.34 ms across the 48 instrumented acceptances.
It exceeded the 200 ms threshold for a separate CPU profile.
Thread time includes the browser test code. The other counters overlap.

A separate wide smoke test requested a 1,000-microsecond sampling interval on the two measured acceptance paths.
Exclude idle and system ticks. Count each remaining sample once.
Attribute a stack to the application if it contains a local Next.js bundle, including React.
Otherwise count a stack with a Playwright-injected script as harness work.
The last two columns count samples inside each list function, including callees. They are subsets of the application column.

| Path | Active | Application | Harness | Unknown | Goal list | Work queue |
|------|-------:|------------:|--------:|--------:|----------:|-----------:|
| Normal | 565 | 261 | 298 | 6 | 10 | 11 |
| Lost reply | 1043 | 298 | 730 | 15 | 11 | 12 |

The React bundle appeared outside those list stacks in 227 and 248 application samples.
These counts cannot assign that work to the lists or convert samples to elapsed time.

### Input and response timing

The candidate reused unchanged buttons across renders. It compared scalar display values, including the formatted date.
Across English, Chinese and Japanese at widths of 390 and 1,440 pixels, 12 snapshots matched the control.
Those checks used intercepted data for 100 goals and 100 work items.

For the live fixture, measure both receipt latency and the union of input-to-readiness intervals.
Start at button click or tab mouse-down. End at the first animation frame with the expected layout and enabled control where applicable.
Check the approval request, approval controls, bound execution, blocked state and review form.
On reply loss also check that resend becomes available and then disappears.
A layout read can force layout. It cannot establish when a person saw the result.

The plan required two control batches within 10% on both medians before four paired comparisons.
Each metric then needed three wins and a median paired saving of at least 200 ms.
The first control completed 30 cases. Its 12 acceptances had median receipt latency of 3,424.21 ms
and median combined readiness time of 1,905.20 ms.
The second control failed. At its start, the host recorded 46.61% CPU pressure and 50.19% I/O pressure.
The cause remains unknown. The paired comparisons and the uninstrumented confirmation did not run.
