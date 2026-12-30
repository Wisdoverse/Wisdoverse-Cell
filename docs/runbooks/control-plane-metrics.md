# Control Plane metrics and alerts

The Control Plane has a company-scoped, read-only Prometheus endpoint at
`GET /api/v1/control-plane/operating-metrics/prometheus`. It requires both
`X-Internal-Key` and `X-Control-Plane-Operator-Token`; the operator principal
must have `control-plane:read` access for the selected company. The endpoint
exports aggregate metrics. Do not add company, user, run, approval, or other
record identifiers as metric labels.

Scraping is opt-in. The existing Prometheus configuration and default
observability deployment do not enable this job. The example at
[`docs/examples/control-plane-prometheus-scrape.yml`](../examples/control-plane-prometheus-scrape.yml)
is a single job to merge into a separately managed Prometheus configuration.
Its target assumes the Prometheus and API containers share a Docker network;
change it if your deployment uses another reachable address. The example uses
the canonical `cmp_wisdoverse_cell` company ID; set `company_id` to a company
the configured operator token is allowed to read.

## Configure credentials and enable the job

Provision the internal key and an operator token with `control-plane:read` for
the intended company through your secret manager. Mount them read-only in the
Prometheus container at the two paths shown in the example. Keep the files
outside source control, restrict their host and container permissions, and do
not put credential values in Prometheus YAML, command-line arguments, or
logs. Ensure the API is reachable only over the intended private network; use
TLS when traffic crosses a trust boundary.

Prometheus v2.55.1 supports `http_headers` entries with `files` values, as
documented in its [versioned configuration reference](https://github.com/prometheus/prometheus/blob/v2.55.1/docs/configuration/configuration.md).
Before enabling the job, validate the merged configuration with `promtool`
from that same image. The configuration has not been validated or deployed in
this environment.

For a configuration mounted at `/etc/prometheus/prometheus.yml`, validate
configuration and rules inside the running Prometheus container:

```sh
docker compose exec prometheus promtool check config /etc/prometheus/prometheus.yml
docker compose exec prometheus promtool check rules /etc/prometheus/rules/control-plane-alerts.yml
```

After validation, apply the separately managed configuration using your normal
Prometheus deployment process. Confirm the job is `UP` at the Prometheus
Targets page or `GET /api/v1/targets`. Check `scrape_samples_scraped` and query
the exported families, including `control_plane_pending_approval_oldest_age_seconds`,
`control_plane_unresolved_execution_leases`,
`control_plane_pending_outbox_oldest_age_seconds`,
`control_plane_adapter_errors_total`,
`control_plane_work_queue_delay_p95_seconds`,
`control_plane_run_success_rate`,
`control_plane_work_item_acceptance_rate`, and
`control_plane_full_cost_usd_per_accepted_outcome`.

If the target is down, inspect only sanitized scrape errors and verify network
reachability, mounted file paths, file readability, and the company grant.
Authentication failures should be handled as credential/configuration issues;
never copy request headers or secret contents into tickets or logs.

## Interpret adapter errors

`runs.adapter_errors` and `control_plane_adapter_errors_total` count failed runs for the selected company.
Each run counts once if its error category starts with lowercase `adapter` or matches one of these categories.
The comparison is case-sensitive. A generic exception named `AdapterError` leaves the count unchanged.

| Category | Recorded failure |
|----------|------------------|
| `process_failed` | A local process exited with a nonzero status. |
| `timeout` | A local process exceeded its deadline. |
| `unsupported_adapter` | The runner could not find the configured adapter. |
| `executor_contract` | The executor reported a cost above the approved ceiling. |

Replaying the same attempt adds no failure. An independent retry can add another failed run.
Generic `wakeup_error` records include valid executor responses that report a failed task.
They affect run success but do not identify an adapter failure reliably.
Inspect unresolved HTTP effects through the execution recovery queue.

## Read goal-linked acceptance

`GET /api/v1/control-plane/operating-metrics` returns the company's current `work_items` counts.
The acceptance rate divides `accepted` by `attempted`. The Prometheus gauge uses the same fraction.
With zero attempts, the API returns null, Prometheus reports `NaN` and the workbench shows an unknown rate.
The workbench displays the two counts and distinguishes small nonzero fractions from zero or full acceptance.
The card stays hidden with older servers that omit `work_items`.

| Field | Counting rule |
|-------|---------------|
| `attempted` | Each work item with a running or terminal run counts once, including work without a goal. |
| `accepted` | The current acceptance and artifact must match the latest run, the artifact hash and the same company goal. |
| `rejected` | The current rejection must match the latest run and its artifact hash. A goal is optional. |
| `failed`, `cancelled` | Each count follows the current work status. These items cannot contribute to accepted or rejected counts. |
| `approval_blocked` | Each item with a matching pending execution or native WBS approval counts once, even before its first run. |

The latest run must succeed for either verdict to count.
A newer run displaces the prior review, even before it finishes.
Run IDs break start-time ties in descending order.
The last review pointer takes precedence, followed by the acceptance pointer.
Without either pointer, the latest ledger decision can establish a rejection. Acceptance always requires explicit acceptance and artifact pointers.

The approval count checks scope, expiry and the reviewed owner or native intake identifiers.
It excludes consumed and scheduled heartbeat approvals.
The approval endpoint still validates the full evidence before any decision.
These counts can overlap. Do not sum them to derive attempts.
The cost denominator requires the latest run to have succeeded.
The acceptance pointer must identify an accepted review for that run.
If the work also has a last review pointer, both pointers must identify the same receipt.
This count includes work without a goal.
A new run for the same work item displaces the prior acceptance even if an event handler left the old receipt in place.
Closing work as failed or cancelled preserves the review and the charges but removes that acceptance from both cost ratios.

Work execution can use an agent other than the owner.
New execution approvals for work store both owner IDs under `metadata.execution_work_owner`.
Unassigned owners have explicit nulls. Both IDs must match the current work item.
Run and retry use the work item as read for dispatch. Manual wake uses the database record at claim time.
The count excludes approvals with incomplete owner pairs or a different goal, including an omitted goal on linked work.
Redaction can prevent a match if an identifier resembles a credential.
The approval decision still covers every input, including fields omitted from the 100-field summary.

For older approvals, the count checks the stored work snapshot first.
Without that snapshot, the count compares the current agent owner with the executor.
Older manual inputs and truncated summaries can misattribute a blocker. Check the original approval before intervening.

## Read costs on the outcome card

The [operator workbench](../../frontend/src/widgets/control-plane-workbench/ui/operating-metrics-panel.tsx) shows the current accepted outcome count and the cost of all attempts in USD.
Each run contributes the larger of its recorded cost and its deduplicated usage.
The total also includes charges without a matching run.
Usage coverage counts a run only when both the run ID and the company match.
A charge that points to another company's run stays in the paying company's total and adds no coverage.

The second line shows the total and count of estimated execution charges after deduplication.
The API fields are `charged_ceiling_usd_total` and `charged_ceiling_charge_count`.
For a reported estimate, the Control Plane charges the greater of the estimate and the ceiling.
For example, a $0.20 estimate against a $0.10 ceiling fails the execution and records a $0.20 estimated charge.
A measured $0.20 charge contributes to the total but does not count as an estimate.

When an execution settles without a known cost, the Control Plane charges the reserved ceiling.
If the Control Plane cannot tell whether an external action completed, it keeps the reservation open.
Recovery settles the reservation at the ceiling.
Open reservations do not count as charges. The all-attempt cost already includes the settled estimates.

An older response can omit these fields. The card displays unknown for each missing value.
A zero charge count alone cannot establish complete measurement.
Check the coverage card for runs missing cost evidence.

## Read related values together

Each JSON response and each Prometheus scrape reads one snapshot for the selected company.
PostgreSQL uses Repeatable Read. SQLite starts the transaction before the first query.
Each row below describes one query in that transaction.

| Group | Values read together |
|-------|----------------------|
| Runs | Status counts, success rate and adapter error count |
| Approvals | Pending count and oldest pending creation time |
| Work and costs | Work item counts, acceptance rate, cost denominator, run costs, usage, coverage, reservations and both costs per accepted outcome |

Overlapping reservations contribute the largest amount for each execution.
A zero reservation counts as an estimate. A lease without a reservation has no estimate.
Each work item contributes at most one current acceptance.
The [cost ratios](../evidence/control-plane-command-connections.md#cost-per-accepted-outcome) use the acceptance count from the same statement as both totals.
Both ratios are null when no work item has a current acceptance.
Prometheus reports the full cost per outcome as `NaN` when the denominator is zero.
Separate requests can see different commits. Direct store callers choose their own transaction isolation.

## Validate alert rules

The rules in
[`docker/prometheus/rules/control-plane-alerts.yml`](../../docker/prometheus/rules/control-plane-alerts.yml)
define `ControlPlanePendingApprovalsOld`,
`ControlPlaneExecutionRecoveryBacklog`, `ControlPlaneOutboxBacklogOld`,
`ControlPlaneAdapterErrors`, `ControlPlaneWorkQueueDelayHigh`,
`ControlPlaneRunSuccessRateLow`, and `ControlPlaneAcceptedOutcomeCostHigh`.
They cover a pending approval older than 24 hours, unresolved execution
leases, old outbox delivery, adapter errors, high queue delay, low run success,
and high accepted-outcome cost. Review and approve their thresholds and
notification routing before enabling alerts in an environment.

Check rule syntax with the command above. In Prometheus, inspect
`ALERTS{alertname=~"ControlPlane.*"}` and each alert expression to confirm the
rules are loaded and have data. A healthy zero or absent signal can be normal;
do not create operational incidents merely to force an alert to fire. Use a
separate, non-production rule test fixture with `promtool test rules` when
testing firing behavior. This documentation and the checked-in rule file do
not establish that scraping or alert delivery has been deployed or exercised
in staging or production.
