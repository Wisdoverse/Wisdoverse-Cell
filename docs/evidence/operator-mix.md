# Operator outcomes in Chromium on 2026-12-30

A used #670. B used #720. Neither acceptance path reached the 100× target.
Each revision closed 48 accepted items and refused 72 requests in 120 measured cases.
Each charged $0.96 in synthetic costs, or $0.02 per accepted outcome, and reported zero tokens.
The mix delivered 613.1 verified acceptances per hour on A and 558.4 on B.

The [list date pilot](workbench-list-dates.md) compares one rendering change on #726 with both small and full lists.

## Latency in milliseconds

The primary result measures time through the acceptance response.
The table also shows when the operator could close the work or see a refusal.
Each ratio divides A by B. A ratio above one means B took less time.
The sample count applies to each revision. Parentheses show the range across four pairs of batches.

| Endpoint | Cases | A median | B median | Ratio (range) | A p95 | B p95 | Ratio (range) |
|---|---:|---:|---:|---:|---:|---:|---:|
| Accepted, response | 24 | 1,909.89 | 2,351.84 | 0.812 (0.721–1.040) | 3,071.12 | 3,065.61 | 1.002 (0.750–1.262) |
| Replayed, response | 24 | 2,329.06 | 2,574.16 | 0.905 (0.780–1.073) | 3,644.18 | 4,385.46 | 0.831 (0.806–1.355) |
| Both response paths | 48 | 2,112.77 | 2,422.37 | 0.872 (0.830–1.158) | 3,644.18 | 4,231.05 | 0.861 (0.806–1.355) |
| Accepted, close enabled | 24 | 2,137.78 | 2,673.87 | 0.800 (0.712–1.083) | 3,614.21 | 3,581.71 | 1.009 (0.705–1.212) |
| Replayed, close enabled | 24 | 2,510.29 | 2,891.48 | 0.868 (0.763–1.054) | 3,878.73 | 4,911.89 | 0.790 (0.771–1.327) |
| Approval rejected | 24 | 857.55 | 1,016.42 | 0.844 (0.785–0.937) | 1,492.18 | 1,587.82 | 0.940 (0.743–1.255) |
| Budget refused | 24 | 1,227.50 | 1,323.25 | 0.928 (0.840–0.957) | 1,843.45 | 1,932.87 | 0.954 (0.822–1.526) |
| Company scope refused | 24 | 98.21 | 98.27 | 0.999 (0.744–1.118) | 315.25 | 241.84 | 1.304 (0.863–3.304) |

The target requires at least 100 at both response percentiles, unchanged correctness and no increase in cost per accepted outcome.
The [command measurements](control-plane-command-connections.md#matched-product-comparison-on-2026-12-28) use a different clock and workload.
Their original 5.16 ms median and 7.96 ms p95 targets stay separate.

## POST duration in milliseconds

| Command | Calls | A median | B median | Ratio (range) | A p95 | B p95 | Ratio (range) |
|---|---:|---:|---:|---:|---:|---:|---:|
| Request approval | 96 | 76.76 | 82.78 | 0.927 (0.865–1.099) | 160.04 | 139.93 | 1.144 (0.847–1.208) |
| Approve or reject | 96 | 53.53 | 52.66 | 1.017 (0.788–1.107) | 114.18 | 126.86 | 0.900 (0.748–1.174) |
| Run after approval, including budget refusals | 48 | 178.79 | 155.83 | 1.147 (0.973–1.182) | 357.87 | 279.22 | 1.282 (1.035–1.518) |
| Forward the request before losing the response | 24 | 232.04 | 238.24 | 0.974 (0.870–1.017) | 371.26 | 306.59 | 1.211 (0.996–1.557) |
| Replay | 24 | 41.95 | 50.59 | 0.829 (0.488–1.055) | 77.17 | 118.19 | 0.653 (0.455–1.256) |
| Accept | 48 | 54.69 | 66.05 | 0.828 (0.718–1.052) | 129.47 | 140.47 | 0.922 (0.740–1.221) |
| Company scope check | 24 | 24.25 | 28.20 | 0.860 (0.550–1.138) | 110.95 | 119.96 | 0.925 (0.272–3.268) |

The shared host exposed 12 CPUs. Its ten-second CPU pressure ranged from 16.4% to 53.7% at batch boundaries.
The samples mix application code, dependencies, browser work and scheduling delays.
With six cases per scenario in a batch, each batch p95 is that batch's maximum.
This comparison cannot isolate one change or predict live provider latency.

## What the timer includes

The [Playwright case](../../frontend/e2e/control-plane-operator-mix.spec.ts) uses the authenticated operator proxy, a real API and PostgreSQL.
A local process prints a synthetic report. No model or external provider takes part.
One worker runs these five cases in order.

| Case | Expected outcome |
|------|------------------|
| `accepted` | Approve the pending request, submit it again, inspect the report, accept and close. |
| `timeout_replay` | Lose the successful response, resend the original request, then accept the same report and close. |
| `approval_denied` | Reject the pending approval. The displayed decision must match the stored rejection. |
| `budget_denied` | Approve the request. A $0.01 work budget blocks the $0.10 ceiling. The approval stays unused. |
| `cross_company_denied` | A browser request outside the operator's company returns HTTP 403 before approval. |

Each case starts with a new work item.
Timing starts when the driver initiates **Run work** or the company scope request.
The four cases that require approval include an extra GET to check the review details.
The driver clicks through the review. The clock includes no human deliberation.

The primary timer stops after Playwright receives the complete acceptance response.
The visible timer continues until **Close accepted work** becomes available.
For refusals, it stops at the displayed rejection, the displayed budget error or the company scope response.
The batch timer includes item creation, policy setup, verification reads, all refusals and closure.
It excludes startup, sign-in and the first round.

The lost reply case reads a real upstream HTTP 200 before sending a timeout to the browser.
It checks the original request body and the entire successful replay response.
The injected timeout models a lost acknowledgement after a commit.
It says nothing about slow execution, an interrupted commit or a browser restart.

## Reproduce the comparison

The [local runner](../../frontend/e2e/README.md#run-and-verify-a-local-batch) exercises this workload on a current checkout.
It starts both services and checks the stored results after the browser finishes.
It also supports the wide lists in the [date pilot](workbench-list-dates.md).
The original comparison used the script and separate observer described below.

Follow the [browser instructions](../../frontend/e2e/README.md#run-the-browser-check-against-a-prepared-fixture).
Use two clean checkouts and build each revision with its own lockfile.
Use the same test runner and [benchmark](../../frontend/e2e/control-plane-operator-mix.spec.ts) against both production servers.
Start a fresh [API fixture](../../scripts/roadmap_acceptance_server.py) with an empty database for each batch.
Keep one worker, disable retries and use the default six measured rounds.
If a batch fails, preserve the failure and stop the comparison.

- A uses [#670](https://github.com/Wisdoverse/Wisdoverse-Cell/commit/820e933b3efe928453ca2e9e546bd89da84aa3f3), the first revision with browser resubmission after a lost reply.
- B uses [#720](https://github.com/Wisdoverse/Wisdoverse-Cell/commit/c12ac080cf10e35a3904c86341143450e7f9826e), which preserves work ownership after a manual execution.
- Both use Node 24.23.0, Playwright 1.66.1, Chromium 161.0.8219.4, Python 3.13.5, SQLAlchemy 2.1.10 and PostgreSQL 18.7.
- The production builds use Next.js 16.4.6 for A and 16.5.3 for B.
- The [original script](https://github.com/Wisdoverse/Wisdoverse-Cell/blob/11c805a431b9afe0b251c8d72fe64549f27ac8ae/frontend/e2e/control-plane-operator-mix.spec.ts) has SHA-256 `9474eacddc913422d5f0836d90a90f40104235911dc6a5df1dd293bfbe93aba2`.
- The login helper, Playwright configuration and API fixture match across the two commits.
- The batch order is A B B A B A A B. Pair adjacent batches.

The test checks the run, artifact, charge, review, approval, closure and rejection responses.
A separate local observer counted process launches and checked persisted rows before the fixture dropped each schema.
It followed the [command driver](../../scripts/measure_control_plane_commands.py) and wrapped `asyncio.create_subprocess_exec`.
An earlier smoke check used a process hook that missed launches under the active event loop.
The browser test passed that smoke check. We discarded it and repeated both checks before timing either revision.

In each batch, the observer checked 35 items, including the first five.
It counted 14 process launches and 14 successful starts in total.
Each accepted item had one run, lease, settled reservation, usage row, artifact and accepted review.
It checked the approval, actor, saved owner, execution identity, artifact hash and audit references.
The 21 refusals left no run, lease, reservation, usage, artifact or review.
The standalone browser command does not install this extra observer.

## Read the samples

The [sample table](operator-mix-samples-2026-12-30.tsv) records one measured case per row.
Durations use nanoseconds rounded from milliseconds. Blank fields mean the operation did not apply.
Each row repeats the enclosing batch duration. Count it once per batch.

`gate_ns` measures the first HTTP 403 that requests approval.
`decision_ns` covers the approval or rejection. `run_ns` covers the approved execution request, including a budget refusal.
`replay_ns`, `accept_ns` and `scope_ns` cover resubmission, acceptance and company scope refusal.
These columns use Chromium request timings through the response end.
Only `forwarded_ns` uses Playwright wall time around the forwarded request and upstream body read.

The median averages the two middle values for even sample counts.
The p95 uses the nearest rank. Each pair compares one A batch with one B batch.
The pair range shows variation across those four comparisons. It is not a confidence interval.

Run this calculation from the repository root.
It prints milliseconds, A/B ratios, ranges across pairs and verified acceptances per hour.

```python
import csv
from math import ceil
from statistics import median

with open("docs/evidence/operator-mix-samples-2026-12-30.tsv", encoding="utf-8") as file:
    rows = list(csv.DictReader(file, delimiter="\t"))

batches = [[r for r in rows if int(r["batch"]) == i] for i in range(8)]
order = "ABBABAAB"
assert len(rows) == 240
for arm, batch in zip(order, batches):
    assert len(batch) == 30 and {r["arm"] for r in batch} == {arm}
    assert len({r["batch_ns"] for r in batch}) == 1
    assert sum(int(r["accepted"]) for r in batch) == 12
    assert sum(int(r["cents"]) for r in batch) == 24

def p95(values):
    return sorted(values)[ceil(0.95 * len(values)) - 1]

def compare(field, case=None):
    samples = [[int(r[field]) for r in batch if r[field] and
                (case is None or r["scenario"] == case)] for batch in batches]
    for metric in (median, p95):
        a, b = [metric([v for arm, xs in zip(order, samples) if arm == key for v in xs])
                for key in "AB"]
        pairs = []
        for i in range(0, 8, 2):
            left, right = map(metric, samples[i:i+2])
            pairs.append(left / right if order[i] == "A" else right / left)
        print(field, case, metric.__name__, a / 1e6, b / 1e6, a / b, min(pairs), max(pairs))

compare("receipt_ns")
for case in ("accepted", "timeout_replay"):
    compare("receipt_ns", case)
for case in sorted({r["scenario"] for r in rows}):
    compare("workflow_ns", case)
for field in ("gate_ns", "decision_ns", "run_ns", "forwarded_ns", "replay_ns", "accept_ns", "scope_ns"):
    compare(field)
for key in "AB":
    elapsed = sum(int(batch[0]["batch_ns"]) for arm, batch in zip(order, batches) if arm == key)
    accepted = sum(int(r["accepted"]) for r in rows if r["arm"] == key)
    print(key, accepted * 3.6e12 / elapsed)
```

## Check the waiting time after a run

A separate timing check on B asked whether waiting for the evolution list delayed acceptance.
It failed calibration. The median of five paired ratios was 1.1542, outside the preset range of 0.90 to 1.10.
We kept the refresh behavior and drew no latency conclusion from the delay trials.

Each block ran the five variants once, with a fresh schema for each variant.
C used the original timer. M added browser and API timing marks.
The other variants added the same marks and delayed one read by 250 ms.
E delayed the evolution list after a successful run or replay.
A delayed the run's artifact list. N delayed the evolution list after acceptance as a control.
These letters label variants of B in this check only.

| Block order | C median (ms) | M median (ms) | M ÷ C |
|-------------|--------------:|--------------:|------:|
| CMNEA | 2515.7355 | 4434.4156 | 1.7627 |
| MECAN | 1898.0011 | 1992.8681 | 1.0500 |
| EAMNC | 1864.3713 | 2366.2196 | 1.2692 |
| ANECM | 1854.5342 | 1854.3996 | 0.9999 |
| NCAME | 1572.1729 | 1814.5969 | 1.1542 |

Each median covers six ordinary acceptances and six acceptances after a lost reply.
The 25 batches closed 300 accepted items and verified 450 refusals after warmup.
The accepted items used 300 fixture processes and incurred $6 in synthetic charges.
The diagnostic timing marks and delays were local to this check.
The table supports recomputing calibration. The published Playwright case measures the original workflow.

## Keep the linked evidence reads after approval

An approval can succeed while the selected work item still has no run.
In that interval another operator can attach a decision or an artifact to the work item.
Skipping those two reads left both tabs empty after a successful approval.

To repeat the check on #726, use the same local operator setup as the benchmark.

1. Request a run that needs approval. Check that the selected work item has no decisions, artifacts or runs.
2. Approve the request in the UI. Hold the successful HTTP response after the service commits the approval.
3. In a separate request for each record, create a decision and an artifact for the same company, goal and work item.
   Omit the run ID. Check that both requests return HTTP 201.
4. Release the approval response. When **Run work** becomes available, inspect **Decisions** and **Artifacts** before and after **Refresh**.
5. Repeat with a build that skips the two reads on a successful work item run approval when no run is active.

We ran the original and modified builds in ABBA order with a fresh schema each time.
Both original runs fetched and showed both records before manual refresh.
Both modified runs fetched neither record and showed empty tabs until manual refresh.
All four checks ended with one approved request, both linked records and zero runs.
We kept both reads and stopped before timing this change.
