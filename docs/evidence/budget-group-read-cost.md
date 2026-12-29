# Budget read cost

The budget store groups charges by budget and amount. One large bill can produce a single group or thousands.
The store now reads up to 512 groups per asynchronous step and sums each batch with the existing decimal rules.
The SQL, budget locks and result lifetime stay the same.

With 8,192 distinct amounts, one store read took about a quarter of the previous time in two local trials.
Small inputs sometimes took longer. The results do not establish a general workflow speedup.
The original acceptance targets remain 5.16 ms for the median and 7.96 ms for p95.

## Reproduce the workflow

Use Python 3.13.5, SQLAlchemy 2.1.10 and a disposable local PostgreSQL 18.7 database.
Use revision `ed22d9732f1e4ecd5328eda805450e19846d7bc6` for A.
For B, apply only the change to `accumulate_budget_groups` in [budget_store.py](../../shared/control_plane/budget_store.py).
Check these SHA-256 digests before comparison.

| File | SHA-256 |
|---|---|
| Store A | `0db774c04aa16b22aa3ae219f9f7ca3cbdc15f656f7291ffd3aaca93a9ffda6c` |
| Store B | `f1ff89183e1fd355a47e09b9b8deea898bdef28e91bbbd0452dc9096c8193294` |
| [Driver](../../scripts/measure_control_plane_commands.py) before seeding | `f8af35b04e7961e270caa2d6b2cab54421f24588f8d3e62b6ffee9b44924e59e` |

Use the [loopback procedure](control-plane-command-connections.md) with the same TCP listener in both arms.
Set the pool size to eight and the pool timeout to three seconds.
Use no dependencies or synchronization barrier. Start each batch with a fresh schema.
Run two warmups per batch. Measure 28 attempts with one client or 16 with four.

For the empty case, use the unmodified driver.
For each populated case, commit this SQL through `fixture.sessions.begin()` immediately before warmups.
Bind `:company` to `fixture.COMPANY_ID`. Bind `:budget` to the sole policy ID for that company.
For the repeated amount, replace `i::numeric` with `4096.5::numeric` in the cost expression only.

~~~sql
INSERT INTO control_plane_budget_usage
  (usage_id, company_id, budget_id, cost_usd, model, input_tokens, output_tokens, metadata, created_at)
SELECT 'bench_' || i, :company, :budget, (i::numeric / 100000000)::float8,
       'synthetic', 0, 0, '{}', now()
FROM generate_series(1, 8192) AS i
~~~

Verify 8,192 rows, one or 8,192 distinct amounts, and a decimal sum of USD 0.33558528.
Convert each stored amount to text before the decimal cast.
Exclude the seed and warmups from measured charges. Keep every measured attempt.

Run six adjacent pairs in order `AB BA BA AB AB BA` for each case.
Start with distinct/1, repeated/4, empty/1, distinct/4, repeated/1 and empty/4.
Rotate the first case to the end after each round.
Pool successful acceptance times by case and arm. Divide verified outcomes by the full measured hours, including failures.

## Workflow results

Times are milliseconds. Arrows show A → B.
Each ratio divides the acceptance median for A by the median for B in the same pair.
Values above one favor B.

| History | Clients | Verified | Median | p95 | Verified per hour | Six median ratios in order |
|---|---:|---|---|---|---|---|
| Empty | 1 | 168 → 168 | 645.2 → 735.7 | 1814.3 → 2184.6 | 3850.8 → 3369.3 | 0.904, 0.951, 1.202, 0.583, 0.801, 1.075 |
| Repeated | 1 | 163 → 168 | 607.6 → 629.6 | 4688.8 → 1636.1 | 1133.4 → 4224.4 | 0.525, 0.986, 0.907, 0.671, 6.899, 0.817 |
| Distinct | 1 | 168 → 168 | 1657.5 → 806.9 | 3751.6 → 2644.5 | 1794.0 → 2942.8 | 3.120, 1.035, 5.120, 1.387, 1.431, 1.361 |
| Empty | 4 | 96 → 96 | 2433.4 → 2557.5 | 3627.4 → 4884.1 | 4746.1 → 4816.9 | 0.842, 0.748, 0.971, 2.020, 0.764, 1.252 |
| Repeated | 4 | 96 → 96 | 2004.5 → 2261.0 | 5595.8 → 4354.5 | 4459.7 → 5042.5 | 0.924, 1.181, 1.097, 1.065, 1.315, 0.873 |
| Distinct | 4 | 96 → 96 | 6828.2 → 2838.8 | 10929.2 → 8422.3 | 1985.4 → 3438.7 | 2.589, 1.355, 0.998, 2.930, 2.603, 1.604 |

One repeated batch on A had one failed warmup and five failed measurements.
One distinct batch on B had two failed warmups. Both used one client.
The main table includes both pairs. As a sensitivity check, exclude whole pairs with any failed warmup.
The remaining single-client medians were 515.0 → 658.4 ms for repeated amounts and 1491.5 → 672.0 ms for distinct amounts.
B won zero of five repeated pairs and all five distinct pairs. Shared host load varied.

| Arm | Verified / attempts | Process starts | Nominal USD | Ledger USD | Ledger USD on failures |
|---|---|---:|---:|---:|---:|
| A | 787 / 792 | 790 | 15.80 | 15.96 | 0.22 |
| B | 792 / 792 | 792 | 15.84 | 15.84 | 0 |

Three failed attempts started a process. The ledger can charge the reserved ceiling after an uncertain result.
The initial analysis assumed USD 0.02 per start. We corrected that check and kept the original batch.
The totals do not identify each failed charge. All charges used synthetic data. No provider ran or billed tokens.

## Isolate the store read

Use the same histories for both SQLAlchemy versions. For two groups, alternate 4096 and 4097 in the numerator.
Run `ANALYZE control_plane_budget_usage` after seeding. Use one read-only, repeatable-read transaction for each case.
Check the group count, row count and total with `budget_charge_groups`.
Warm up `get_budget_usage_amount` in order `ABBA`. Check the exact amount after every call.

Alternate `ABBA` and `BAAB` for 12 blocks. Measure 20 consecutive calls per letter.
Keep the same PostgreSQL connection. Use elapsed time and process CPU time per call.
Average each arm's two segments within each block. Divide A by B for each block.
The table gives the median ratio, range and count of blocks where B took less time.
The time columns give the median of each arm in milliseconds.

| SQLAlchemy | Groups | Elapsed A → B | Elapsed ratio (range), wins | CPU A → B | CPU ratio (range), wins |
|---|---:|---|---|---|---|
| 2.1.10 | 0 | 1.95 → 2.14 | 0.92 (0.68–1.67), 5 | 1.03 → 1.02 | 1.01 (0.81–1.23), 6 |
| 2.1.10 | 1 | 7.05 → 6.62 | 1.04 (0.76–1.68), 8 | 1.61 → 1.51 | 1.00 (0.88–1.46), 6 |
| 2.1.10 | 2 | 8.40 → 9.28 | 0.90 (0.76–1.10), 2 | 1.81 → 1.81 | 1.01 (0.83–1.13), 7 |
| 2.1.10 | 8192 | 598.47 → 146.68 | 4.09 (2.80–9.75), 12 | 275.35 → 40.18 | 6.80 (6.15–7.66), 12 |
| 2.0.49 | 0 | 4.77 → 3.37 | 1.45 (0.75–2.32), 8 | 1.47 → 1.22 | 1.14 (0.90–1.82), 9 |
| 2.0.49 | 1 | 17.36 → 11.80 | 1.28 (0.57–3.28), 9 | 1.96 → 2.02 | 1.00 (0.78–1.32), 6 |
| 2.0.49 | 2 | 14.02 → 14.19 | 0.86 (0.44–1.36), 5 | 2.15 → 2.19 | 0.93 (0.83–1.24), 3 |
| 2.0.49 | 8192 | 509.17 → 139.59 | 4.03 (2.51–6.40), 12 | 277.53 → 41.71 | 6.66 (5.94–7.80), 12 |

With two groups, B took longer in 10 of 12 blocks on 2.1.10 and seven on 2.0.49.
Only the largest case consistently reduced both elapsed and CPU time.
A separate profile of that case counted 8,229 → 53 `greenlet_spawn` entries, including resumptions.
The counts for `fetchmany` stayed the same. These counts do not measure database round trips.
The [partition test](../../tests/control_plane/test_budget_store.py) checks the last four rows after a full batch, including an invalid amount.

## Rejected SQL statement reuse

A separate trial at `528b8c6446004a4f4143271c21f0dd1ca0876b86` reused four SQLAlchemy statements across two stores.
It kept the lock order and bound typed identifiers. It used the same driver, empty history and sample counts.
Each pair alternated which client count ran first. All 528 attempts passed, with one process and USD 0.02 per outcome.

The trial required at least five faster pairs out of six and a median ratio of at least 1.10 at each load.
It also required lower pooled median and p95 without lower throughput.

| Clients | Accept median (ms) | Accept p95 (ms) | Verified per hour | Median ratio | Faster pairs |
|---:|---|---|---|---:|---:|
| 1 | 431.9 → 488.5 | 1628.9 → 1178.7 | 5240.6 → 5788.5 | 1.055 | 3 |
| 4 | 1783.0 → 2236.9 | 3527.0 → 4265.7 | 6041.7 → 5537.3 | 0.711 | 2 |

Neither load met the criteria. We discarded that patch.
