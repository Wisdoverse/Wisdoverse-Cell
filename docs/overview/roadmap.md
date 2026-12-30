# Wisdoverse Cell Product Roadmap

Last updated: 2026-12-29

Status: Active product delivery plan. Milestones below are planned acceptance
work; existing components are identified separately. Owners and release dates
are assigned through delivery issues, not inferred here.

## Goal and Scope

Wisdoverse Cell is a self-hosted control plane for AI-native company
operations. A small human board sets direction, budgets and sensitive
decisions; agent roles turn that intent into durable, verifiable business
outcomes. The operating loop is:

```text
Goal → Work item → Accountable role → Execution → QA / required approval
     → Accepted artifact → Outcome and cost evidence → Governed improvement
```

This plan follows [SPEC goals and non-goals](../../SPEC.md#2-goals-and-non-goals)
and the [Product Model](./product-model.md). Delivery is measured by accepted
outcomes, recoverability and cost within policy. The number of agents,
services or frameworks is not a success metric. Finance, legal, customer and
sensitive technical actions retain human approval requirements.

The [Public Project Landscape](./public-project-landscape.md) records eight
reviewed projects and fixed source revisions. Paperclip is the closest
company-control-plane comparison; the other projects inform role handoffs,
executor boundaries and durable execution. Their documented features are
design inputs, not independently benchmarked results.

## Verified Baseline and Open Acceptance

A Chromium operator completed native requirement intake, approved the WBS,
inspected two distinct Dev workflows and source-verified QA results, reviewed
the resulting parent artifact, and closed the work item. Refreshing the page
preserved the accepted artifact hash. This was an isolated PostgreSQL and
Redis run with synthetic providers. Live business acceptance, observed
provider cost and Forge commit authorship remain open. See the [joined
delivery evidence](../evidence/roadmap-engineering-baseline-2026-12-01.md#governed-parent-delivery).

If a parent delivery command loses its reply, the browser reads progress without repeating the command.
The [client](../../frontend/src/lib/api/client.ts) allows up to three GET attempts for transient failures.
It checks the approval and any known run before displaying recovered evidence.
An unresolved result requires an [operator refresh](../../frontend/README.md).

Two independent worker and API processes exercised recurring approvals,
owner death and restart against PostgreSQL. Two workers from the packaged
image also delivered two approved reports within the local pilot thresholds.
The December [recurring-work evidence](../evidence/roadmap-engineering-baseline-2026-12-01.md#governed-recurring-work)
records the measured scheduler scope and remaining pilot gates.

Removing [unused private components](../evidence/roadmap-engineering-baseline-2026-12-01.md#private-frontend-components) saved 959 lines.
Retiring the unserved dashboard saved 1,138 more.
At #720 the [implementation count](../evidence/roadmap-engineering-baseline-2026-12-01.md#workflow-latency-and-source-size)
was 159,551 lines, still 85,220 above the half-size target.

The [matched command comparison](../evidence/control-plane-command-connections.md#matched-product-comparison-on-2026-12-28)
uses the same calibrated driver on both product revisions.
Serial median acceptance fell from 220.7 to 209.2 ms. The p95 rose from 294.3 to 303.3 ms.
With four clients, verified outcomes rose from 19 to 64 in 64 attempts per revision.
The [transport calibration](../evidence/control-plane-command-connections.md#loopback-calibration-on-2026-12-28) is a separate measurement.
The 100× end-to-end target remains open.

The synthetic report operator can recover from a failed run, reassign and
retry, reject evidence, reload and close only after acceptance. The v1
company template exporter rejects a roster or portable budget set too large
to round-trip. The M3 PostgreSQL case also recovers a canary whose receiver
committed before the acknowledgement was lost, then restores the frozen
baseline after a regression. The [December maintenance results](../evidence/roadmap-engineering-baseline-2026-12-01.md#december-maintenance-results)
record the scope of the performance, size and invariant checks.

The [mixed browser benchmark](../evidence/operator-mix.md) compared #670 with #720.
Each revision closed 48 accepted items and refused 72 requests as expected.
Median time through the acceptance response rose from 2.11 to 2.42 seconds.
The p95 rose from 3.64 to 4.23 seconds. Both revisions recorded $0.02 in synthetic charges per accepted outcome.

October baseline: `c387877` (2026-10-01). [PR #393](https://github.com/Wisdoverse/Wisdoverse-Cell/pull/393)
merged a tree identical to tested head `0be83da`: all six
[CI jobs](https://github.com/Wisdoverse/Wisdoverse-Cell/actions/runs/36824604748)
and four [CodeQL jobs](https://github.com/Wisdoverse/Wisdoverse-Cell/actions/runs/36824604759)
passed, including dependency audits, public hygiene, migration round trip and
image builds. This establishes a tested engineering baseline, not production
readiness or repository-wide type/test coverage. Python audit uses the
repository's existing explicit advisory policy.

| Area | Implemented foundation | Acceptance still needed |
|------|------------------------|-------------------------|
| Company operating model | Goals, roles, work items, runs, approvals, budgets, artifacts and audit records; one synthetic PostgreSQL-backed browser flow persists linked outcome evidence; [operator surfaces](./product-model.md#current-operator-surfaces) | Live business acceptance, metered provider cost and target-environment recovery remain open |
| Execution | [Registry](../../shared/control_plane/adapter_registry.py) and [runner](../../shared/control_plane/agent_runner.py): HTTP execution and gated local process paths; the native receiver adds owner-local durable receipts for four runtimes | Synthetic native-handler conformance and PostgreSQL replay/concurrency are verified; live provider/platform conformance and safe lifecycle acceptance remain open. `builtin` recording alone does not deliver a task. |
| Scheduling and recovery | Due-once [heartbeat scheduler](../../shared/control_plane/scheduler.py), per-runtime outboxes and selected deduplication paths | Production scheduler ownership, atomic claims/leases, safe restart and replay across the selected work path |
| Governance | Approval commands/gates, budget policies/usage, internal authentication and local-adapter restrictions | Enforced operator/tool scopes, approval-to-action binding and concurrent budget behavior on every supported execution path |
| Self-evolution | Proposal/rollout ledger plus evaluator, skill canary/rollback and collaboration shadow components | Integrated, measured proposal-to-experiment-to-rollback flow |
| Architecture | [DDD audit](../architecture/ddd-compliance-audit.md#2-executive-summary) records 22/22 code-level remediation closures | Runtime-specific migration cutover and deployment acceptance |
| Portability | Compose and environment templates | Safe company-template export/import; organizational knowledge lifecycle |

## Engineering Delivery Snapshot (2026-10-01)

This snapshot describes implemented repository surfaces, not completed
milestones. The [engineering receipt](../evidence/product-roadmap-engineering-2026-10-01.md)
maps implementation sources and records completed local validation and open milestone acceptance.
The [product governance runbook](../runbooks/product-governance.md) and
[Control Plane metrics runbook](../runbooks/control-plane-metrics.md) describe
operator policy and metrics operations.

| Area | Implemented foundation as of this snapshot | Acceptance remains open |
|------|--------------------------------------------|-------------------------|
| M0 — report and first outcome | First-success CLI creates a synthetic report through a real local-process boundary. One real-browser run against an isolated PostgreSQL-backed Control Plane completed visible create, reassign, execute, inspect, accept, and close; linked run, artifact, cost usage and acceptance audit records were read back through the operator proxy. | This verifies one synthetic operator outcome, not the Requirement Manager→PJM→Dev→QA business path, a QA-agent verdict, a provider/platform pilot, or a business pilot. The December joined delivery case adds per-child QA and parent acceptance. Live provider and business-owner acceptance remain open. |
| M1 — ownership and policy | Execution ownership leases/reservations, scoped operator authorization, approval binding, conservative unknown-cost settlement, and an opt-in HTTP heartbeat worker are implemented. Two isolated PostgreSQL acceptance cases cover competing recurring claims/restart and governance denials. | An observed recurring-work pilot, recovery on a selected deployed runtime, and target-environment operational evidence remain open; the two cases are synthetic/injected engineering checks. |
| M2 — executor boundary | The default-off native HTTP receiver has versioned contracts, four owner-local durable ledgers and bounded dispatch; synthetic four-runtime handler conformance and PostgreSQL replay/concurrency are verified. PostgreSQL and Redis cases cover the verified native intake, confirmed-requirement mapping, approval, and provider-assigned PJM child IDs through loopback HTTP. | The default-off handoff cases use a deterministic OpenProject provider fixture. Dev/QA delivery and production provider acceptance remain open. Live provider/platform pilots, physical retention of the four native receipt ledgers, and R0 deployment acceptance remain open. Separate Control Plane audit/knowledge retention is covered below. The native receiver's [engineering receipt](../evidence/native-executor-engineering-2026-10-01.md) and [runbook](../runbooks/native-executor.md) document its boundary. |
| M3 — governed evolution | Fixed-case evaluation and signed release commands support approval-gated shadow/canary/promotion/rollback. One isolated PostgreSQL acceptance loop exercises 50 fixed paired synthetic cases and a guarded L1 proposal/release/regression rollback. | No model/provider call or live quality measurement is included. Live model/provider evolution and rollback under target runtime conditions remain open. |
| M4 — company reuse | Secret-scrubbed company template export/import and artifact-backed knowledge provenance, role ACL, versioning, expiry and deletion are implemented. One isolated PostgreSQL synthetic acceptance covers redacted round-trip, paused imported permissions and knowledge lifecycle. | Broader organization/product reuse acceptance and target-environment retention operations remain open. |
| Frontend architecture | Operator surfaces use Feature-Sliced Design. The mounted home command center owns the greeting and runtime metrics, with regression coverage for catalog-active agents with and without live runs. One real-browser test now drives the isolated synthetic backend through the operator proxy and verifies linked persisted evidence. | The browser case does not cover QA-agent acceptance, external integrations, retries, restart, or a business pilot. |
| R0 — deployment | Readiness checker and deployment gates are implemented; Dev S4.1 synthetic engineering evidence passed. PR #395 merged at `42b06d0c1a9de9f2878ead1b0b5c6d011979a0f4` for that S4.1 work. | At least 14 days and 1,000 matching requests in target staging, cloud/deployment acceptance, replay and rollback evidence, and operator sign-off remain required. This is not an S4.2 or production-split acceptance claim. |
| Retention | Redacted, company-scoped audit export has a 90-day query window. Eight isolated PostgreSQL acceptance cases cover default-off preview/apply, bounded batches, replay, pending and artifact-pinned audit preservation, mixed-batch cleanup, compact tombstones and knowledge expiry. | The policy defaults off, enforces a minimum 90-day age and caps batches at 1,000. It does not erase WAL or backup copies; operational retention/purge sign-off remains pending. Native runtime-ledger retention is separate and remains open. |

This delivery closure is frozen in the [new engineering receipt](../evidence/roadmap-delivery-closure-2026-10-01.md); it records PostgreSQL, browser and schema checks separately from live acceptance. The [delivery and retention runbook](../runbooks/roadmap-delivery-retention.md) defines rollout, replay and rollback.

The PostgreSQL cases use isolated disposable schemas and synthetic/injected
fixtures; the browser case uses a synthetic company and restricted local
process through the real HTTP proxy. They do not establish live provider,
platform, model-quality, QA-agent, recurring-work or business-pilot evidence.
The snapshot does not establish production readiness, cloud acceptance, or a
completed milestone. S4.1 synthetic engineering acceptance remains distinct
from S4.2's staging gate;
see the [migration plan](../architecture/migration-plan.md#s41-engineering-evidence--2026-10-01)
for its original evidence and unchanged exit criteria.

Additional PostgreSQL acceptance sources are [company reuse](../../tests/integration/test_company_reuse_acceptance.py)
(1 case), [L1 evolution](../../tests/integration/test_evolution_loop_acceptance.py)
(1 loop with 50 fixed paired cases), [recurring work](../../tests/integration/test_recurring_work_acceptance.py)
(2 cases), [physical retention](../../tests/integration/test_physical_retention.py)
(8 cases), and [delivery handoff](../../tests/integration/test_requirement_delivery_handoff.py)
with PostgreSQL, Redis and loopback HTTP for native and operator paths. The [real-browser operator case](../../frontend/e2e/control-plane-real-api.spec.ts)
adds one synthetic full-stack create-to-close flow.

## Delivery Order

| Priority / milestone | Outcome | Dependencies | Responsible role | Exit evidence |
|----------------------|---------|--------------|------------------|---------------|
| P0 / M0 | First repeatable business outcome | Existing operator/API surfaces and execution gates | Product maintainer + runtime maintainer + QA | Real goal-linked execution, accepted artifact, required approval and complete cost/audit trail; failure and restart controls |
| P1 / M1 | Governed, reliable recurring work | M0 acceptance; explicit execution/permission policies | Control Plane maintainer + operator | Atomic task ownership, scheduler recovery, enforced scopes, budget denial and no duplicate business effects in fault tests |
| P1 / M2 | Certified executor and integration boundary | M0; M1 controls required before broader execution access | Runtime/integration maintainer + QA | Existing HTTP/local adapter conformance; one additional executor only when justified by a use case |
| P1 / M3 | Measured self-evolution | M0 evaluation cases; M1 policy/ownership; versioned skill baseline | Evolution maintainer + QA + approving role | One L1 proposal produces comparative evidence, approved shadow/canary, promotion or rejection and verified rollback |
| P2 / M4 | Reusable company playbooks and knowledge | Stable object contracts, M1 permissions and retention policy | Product maintainer + Control Plane maintainer | Secret-scrubbed template round trip; scoped/provenance-aware knowledge lifecycle |
| Release gate / R0 | Accept the chosen deployment topology | Applicable product milestones and backend release gates | Release operator + affected runtime maintainer | Dated staging observations, declared SLOs, backup/restore, replay and rollback; per-runtime cutover evidence when extracting |

M2 conformance and M3 evaluation design can be prepared alongside M1. M3
live canaries require M1 governance. R0 preparation starts immediately and
blocks any production-like promotion; it does not require splitting services
before a trusted-development M0 flow can be accepted.

```mermaid
flowchart LR
    M0["M0: accepted business outcome"] --> M1["M1: reliable, governed work"]
    M0 --> M2["M2: executor conformance"]
    M1 -. "broader execution access" .-> M2
    M0 --> E["M3: evaluation preparation"]
    M1 --> C["M3: approved experiment and rollback"]
    E --> C
    M1 --> M4["M4: company reuse and knowledge"]
    M1 --> R0["R0: deployment acceptance"]
    M2 --> R0
    C -. "when evolution is enabled" .-> R0
```

R0 checks the features included in the selected release. A release that does
not enable M3 can pass R0 without a live evolution canary; the M3 milestone
remains pending. Diagram edges represent prerequisites for an enabled feature,
not a requirement to ship every future feature in the first release.

## M0 — First Repeatable Business Outcome

Use the bundled `cell` deployment and existing work-item commands. The first
playbook is the current Requirement Manager → PJM → Dev → QA delivery path.
Add a synthetic operating-report case to keep the acceptance scope tied to
company operations as well as software delivery.

- The [first-success guide](../runbooks/product-governance.md#synthetic-operating-report)
  separates the synthetic fixture run from explicit review and closure.
  The CLI records `workflow_to_acceptance_seconds` separately from setup and output times.
  This interval includes the operator's review and excludes closure.
  A restart can distinguish a pending review from accepted work awaiting closure.
  A local PostgreSQL check restarted the API after acceptance and after closure.
  Each completed replay read the same receipt without another write.
- The [operator navigation checks](../../frontend/README.md#navigation-and-review)
  cover mobile drawer dismissal and keyboard focus after canceling the requirement confirmation dialog.
  The homepage checks distinguish an enabled role from an agent with a running task.
  The [agent list and detail](../guides/api-reference.md#agent-runtime-status) preserve active runs when a newer run finishes.
  Each view uses its own bounded history.
  The [list measurements](../evidence/roadmap-engineering-baseline-2026-12-01.md#agent-list-projection) separate grouping time from API latency.
- The [isolated real-browser recovery case](../../frontend/e2e/control-plane-real-api.spec.ts)
  creates work that requires approval before each run. The first approved subprocess fails.
  The operator reassigns the work and requests a retry. Execution by the new owner requires a separate approval.
  The test links both decisions to their audits, executions and budget charges.
  The [work activity tab](../runbooks/product-governance.md#inspect-work-across-attempts) shows both attempts after reload.
  Its [cost summary](../guides/api-reference.md#read-costs-across-attempts) covers all runs on the selected work item.
  The browser checks the $0.12 total and one estimate again after selecting the failed run.
  The browser verifies the approved retry, reassignment, replacement review and closure against their recorded IDs.
  It checks the failed run's $0.10 estimated ceiling and the report's $0.02 measured charge.
  The [outcome card](../runbooks/control-plane-metrics.md#read-costs-on-the-outcome-card) shows $0.12 across both attempts and identifies the $0.10 estimate after reload.
  The operator checks the sample period, three amounts,
  two work counts, artifact ID and hash before review. Failed diagnostics
  have no review actions. The API refuses to accept them.
  The test reads the review reasons and artifact hashes after browser reload.
  The API refuses closure after rejection and the operator
  closes the work after acceptance. The company and
  local-process output are synthetic.
- The [restart test](../../tests/integration/test_recurring_worker_runtime.py) uses four API processes with one PostgreSQL schema.
  It seeds a synthetic successful run and replays rejection, acceptance and closure after separate restarts.
  Rejection blocks closure. Each decision keeps its original receipt and creates one audit entry.
  The workbench and CLI bind closure to the reviewed acceptance ID.
  The workbench retains the review response across refreshes and requires confirmation after a reload.
  Replacing the decision blocks a stale close before and after completion.
  Replaying closure returns the same completed work item. The audit log contains one closure entry.
- The [outcome checks](../../tests/control_plane/test_outcome_acceptance.py)
  require reviewable content before accepting a successful v1 executor result.
  The same check applies when closing work with a historical acceptance.
  Eight open-work histories check that only adjacent reviews with the same reviewer, verdict and trimmed reason share a receipt.
  Each distinct decision keeps its own audit entry, even when an earlier decision recurs.
  The first-success CLI requires open work at the execution claim, including when a failed close races the run lookup.
  After a failed or cancelled close, the operator can still inspect evidence and replay the last matching decision.
  The [review model](../../proofs/Review.lean) requires replay for closed work.
  The [conformance checks](../../tests/lean_conformance.py) compare 320 executor review cases across all eight work item states.
  When start times tie, review and closure both use the run with the higher ID.
  Operators still judge the quality of the submitted evidence.
- The [executor preview](../runbooks/product-governance.md#inspect-executor-evidence)
  shows supported counts and report references from matching HTTP and process results.
  The operator can open the business summary and inspect additional evidence separately.
  Concurrent reviews keep progress and errors with the original work item.
- [Execution budget checks](../evidence/control-plane-command-connections.md#execution-budget-totals)
  include current-period charges and every active reservation.
  At the exact limit, changing the order of charges preserves the decision.
- [Selected run budget usage](../runbooks/product-governance.md#check-selected-run-budget-usage)
  counts each execution once across policies and flags estimates and potentially incomplete pages.
  The workbench distinguishes missing data, measured zero and positive charges below $0.000001.
- [Run evidence](../evidence/control-plane-command-connections.md#run-evidence-at-equal-timestamps)
  uses a stable ID order when timestamps tie. The limit stays at 100 rows
  per list. Existing artifacts keep their original hashes.
- [Run lookup measurements](../evidence/control-plane-command-connections.md#run-evidence-lookup-cost)
  cover 288 local workflows. Partial indexes reduced buffer hits with
  10,000 and 50,000 historical rows per table. Empty-history medians increased slightly.
  The [upgrade](../guides/operations.md#92-run-evidence-indexes) requires a maintenance window.
- The [native Chromium case](../../frontend/e2e/native-requirement-intake-real-api.spec.ts)
  confirms a requirement and reviews the linked [OpenProject plan](../guides/api-reference.md#review-a-native-openproject-plan).
  Approval requires explicit confirmation of the displayed stories, tasks and estimates.
  The Control Plane verifies the intake receipt and trace before accepting the decision.
  The operator starts a budgeted parent run, inspects the released children's evidence,
  accepts the artifact and closes the work. On restart the
  [worker cases](../../tests/integration/test_dev_qa_delivery.py) exercise
  current-source checks, safe retry and unknown provider responses.
  The selected providers are deterministic loopback fixtures.
- The [role editor](../../frontend/README.md#agent-roles) preserves custom IDs that start with a catalog role.
  Both dialogs include the Chat role. Selecting a role leaves the agent kind and interaction mode unchanged.
- The [role API tests](../../tests/control_plane/test_api.py) verify that editing the initialized Chat role preserves its direct interaction mode.
  A replacement with the same ID cannot gain that mode through a business role update.
- [QA lifecycle tests](../evidence/roadmap-engineering-baseline-2026-12-01.md#qa-completion-and-retry) cover 729 action sequences.
  Invalid durations and failed copies of findings or source evidence leave the running aggregate available for retry.
- Dev leaves a task in review when a QA pass conflicts with failure counts or blocking findings.
  The [PostgreSQL cases](../../tests/integration/test_dev_qa_delivery.py) cover three conflicts separately and together on one handoff.
  The combined case repeats the first event, then sends two more conflicts for the same run.
  Each rejection preserves the handoff and retry count. A correction and its replay produce one stored completion.
  These cases call Dev directly and simulate publication and notification.
  Cancellation and lost acknowledgements preserve the committed verdict.
  A missing [publication receipt](../guides/event-catalog.md#8-dev-agent-events) can cause redelivery with the same event ID.
- The [native evidence tests](../../tests/control_plane/test_parent_delivery.py) check all 24 type and creator combinations on SQLite and PostgreSQL.
  Delivery lookup, review, review replay and closure require the same PJM walkthrough.
- Dev rejects conflicting intake records or plans when their timestamps cannot establish the selection.
  The [history tests](../evidence/roadmap-engineering-baseline-2026-12-01.md#dev-history-identity-on-2026-12-26) distinguish values that lead to different approval hashes.
- [Requirement intake recovery](../evidence/requirement-intake-recovery.md)
  distinguishes an empty extraction from a failed attempt.
  Concurrent Feishu deliveries with the same source ID use one committed meeting.
  A rolled-back attempt leaves the source available for retry.
- [Outbox recovery](../evidence/roadmap-engineering-baseline-2026-12-01.md#outbox-publication-and-replay)
  covers overlapping publishers during requirement confirmation.
  The [staging tests](../../tests/integration/test_outbox_delivery.py) compare original events with the records committed by 12 owners.
  The first committed publication survives late results. Consumers still need to recognize duplicate event IDs.
- Repeat the synthetic operating path in the target environment with an
  authorized business owner and providers. Record the source, QA result,
  actual provider charges, operator decision and persisted outcome after
  restart.
- Keep execution in a reviewed HTTP runtime or restricted test workspace.
  Verify applicable auth, approval, budget and local-adapter gates on the
  selected path. A denied action must not launch work; richer permission
  models remain M1 work.
- Verify failure recovery and required approvals in the target environment.
  Inspect actual artifact and QA evidence: `recorded`, a queued
  acknowledgment or a successful process exit alone is not acceptance.

The [fixed operator outcomes](../evidence/fixed-outcomes-2026-12-27.md) record three local cases for backend **S5.4**.
They compare expected outputs with observed software delivery, operating reports and failure recovery.
Each case records its configuration, attempts and reviewer decisions. Target acceptance remains open.

## M1 — Governed, Reliable Recurring Work

The Control Plane owns each recurring claim and its approval. Replicated
HTTP workers page opted-in active roles in a company. The [operator
runbook](../runbooks/product-governance.md#execution-decisions-and-recovery)
covers role policy changes, recovery, rollout and rollback.

The [owner loss test](../../tests/integration/test_recurring_worker_runtime.py) checks recovery after a receiver records an effect.
The [recovery endpoint](../runbooks/product-governance.md#heartbeat-review-and-recovery) requires a boolean confirmation and a nonblank reason.
Rejected requests preserve the reservation. A confirmed recovery records one audit and one estimated charge in this fixture.
The [lease query](../../shared/control_plane/api_routes/executions.py) lists the company's unresolved runs without changing their state.
The worker test also covers a receiver that records an HTTP effect before the reply times out.
The [workbench](../../frontend/src/features/execution-controls/ui/execution-recovery-panel.tsx) lists unresolved company runs independently of the selected work item.
The [browser test](../../frontend/e2e/control-plane-workflow.spec.ts) checks explicit confirmation for a standalone HTTP heartbeat using a simulated API.

The [workbench](../../frontend/src/widgets/control-plane-workbench/ui/control-plane-workbench-page.tsx) refreshes pending reviews after a run or retry requires approval.
The operator submits the approved request explicitly. The workbench skips keys that the server marks as consumed.
When several reviews share a key, only the newest review can make that key available.

The [runtime tests](../../tests/control_plane/test_runtime_plugin.py) cover cancellation during a recorded event handler.
They check 18 concurrent finalization schedules across success, failure and cancellation.
The [operator guide](../runbooks/product-governance.md#inspect-a-cancelled-event-run) describes the evidence and recording failures.

The [budget policy tests](../../tests/control_plane/test_budget_use_cases.py) race two creates and two activations under PostgreSQL.
They check [active policy conflicts](../guides/api-reference.md#active-budget-policies), rollback and persisted audits.
Execution claims use the committed limit even when the session has an older policy.

Required [scheduled HTTP wakeup reviews](../guides/api-reference.md#scheduled-http-wakeup-review) bind the operator's confirmation to the displayed intent.
The [scheduler checks](../../tests/control_plane/test_execution_governance.py) cover stale approvals and changed costs before dispatch.
The [worker tests](../../tests/integration/test_recurring_worker_runtime.py) exercise restart and competing workers.

The [gateway assistant](../../agents/chat_agent/README.md#gateway-assistant) handles one message without tool access or stored conversations.
Only private turns can include the sender's daily progress.
Company tool access still requires a separate authorization decision.

The [PostgreSQL settlement tests](../evidence/control-plane-command-connections.md#claim-and-settlement-order)
hold the company row during normal completion and operator recovery.
Both paths wait for the company before locking the lease and reservation.
Both preserve a report revision committed while the worker holds an older copy of the run.
Each test checks one recorded effect, one charge and one terminal audit event.
Three [late response cases](../evidence/control-plane-command-connections.md#late-responses-after-recovery)
verify that an operator's recovery survives a late success, failure or uncertain result.
The [run usage cases](../evidence/control-plane-command-connections.md#concurrent-run-usage)
verify accumulated costs and tokens when a competing writer commits or rolls back.
The [command tests](../evidence/roadmap-engineering-baseline-2026-12-01.md#command-transactions-and-runtime-evidence-on-2026-12-26) verify work-item rollback and competing event-run finalizers.
Only one finalizer can commit the terminal status and evidence for the same running event.

The [work item replay checks](../../tests/control_plane/test_api.py) exercise a failed run followed by a successful retry.
Replaying either key preserves the current work item, audit history, process effect count and charges.
After human acceptance, changed review metadata causes an intent conflict.
The [operator guide](../runbooks/product-governance.md#check-a-previous-work-item-execution) covers older records and missing proof IDs.

The [dependency checks](../evidence/control-plane-command-connections.md#dependency-checks-at-creation-and-claim)
read the current company’s dependency statuses at creation and again at claim.
The local 100-dependency workflow used two dependency queries across both steps.
The [lease checks](../evidence/control-plane-command-connections.md#lease-visibility-after-a-company-lock) cover six competing writer outcomes.
Combining two reads saved queries but increased median acceptance time in both four-client trials.
We kept the separate reads.

- Atomically claim the selected work item/due execution; bound leases,
  concurrency, timeout, retry/backoff and abandoned-run reconciliation.
  Concurrent ticks, redelivery and worker restarts must not duplicate the
  same business side effect. Declare resume support per adapter and use an
  explicit handoff for non-resumable executions.
- [Redis pending recovery](../guides/operations.md#51-eventbus-pending-replay)
  leaves unrelated idle entries eligible when a handler stops. The
  [interruption tests](../../tests/integration/test_redis_event_recovery.py)
  cover one and two streams with two claim budgets. First delivery and
  repeated business effects require separate checks.
- Enforce operator/role/tool scopes at action boundaries. Bind approvals to
  the actual action, object and reviewed parameters. Revoked permissions,
  changed parameters and denied requests produce visible audit evidence.
- Verify budget denial before dispatch, concurrent reservation/reconciliation
  and failure charging. Document provider metering delay and overspend bounds
  rather than promising an unenforceable exact billing limit.
  The [failed execution cases](../evidence/control-plane-command-connections.md#failed-executor-charges)
  cover measured and estimated charges from HTTP and local processes.
  The [model and tool checks](../evidence/control-plane-command-connections.md#model-and-tool-budget-decisions)
  compare recorded charges and estimates exactly.
  The [concurrency cases](../evidence/control-plane-command-connections.md#concurrent-spending) cover competing requests for the last available estimate.
  The [policy selection checks](../evidence/control-plane-command-connections.md#execution-policy-selection-and-settlement)
  verify the locked policies and the charges recorded for one execution.
  The [budget window checks](../evidence/roadmap-engineering-baseline-2026-12-01.md#execution-budget-windows)
  compare admission against exact amounts across UTC boundaries on SQLite and PostgreSQL.
  The [gateway retry tests](../../tests/unit/test_llm_control_plane_budget.py)
  keep the selected model under an active budget and check the message request cap before fallback.
- The [call hold ledger](../runbooks/product-governance.md#recover-an-open-call-hold) serializes admission and settlement for a company.
  Execution claims include unsettled calls. One hold can produce at most one charge.
  With enforcement and a matching policy, model attempts and metered registry tools commit a hold before dispatch.
  Each retry needs another hold. Unknown usage stays open for [operator reconciliation](../runbooks/product-governance.md#investigate-and-reconcile).
  Local HTTP checks cover [four model routes](../guides/operations.md#32-model-calls-with-budget-holds). Provider invoices and direct tool handlers remain separate checks.
- Prove pause/terminate and safe recovery on each supported adapter before
  advertising those controls. Preserve pending human decisions across restart.
  The [local process check](../evidence/control-plane-command-connections.md#operator-control-between-process-polls)
  verifies that an operator can request termination through a shared one-connection pool.
- The [repair map](../evidence/roadmap-engineering-baseline-2026-12-01.md#check-the-public-inventory) links all 93 conventional fixes through #623 to current evidence.
  Prioritize examples with unresolved retry or concurrency cases for the next property tests.
- The [historical properties](../evidence/roadmap-engineering-baseline-2026-12-01.md#publication-reply-and-error-classification-properties)
  cover mixed publication receipts, proposal cards and the case-sensitive adapter error count on both databases.
- Measure queue delay, run success, approval age, adapter errors, event lag
  and cost; declare alerts, responsible roles, retention/redaction and export
  policy for the selected topology.

The [adapter error count](../runbooks/control-plane-metrics.md#interpret-adapter-errors) includes failed process exits, timeouts, unsupported adapters and executor cost violations.
The [replay checks](../../tests/control_plane/test_api.py) verify one failed attempt after a successful retry, with and without artifact acceptance.

The [cost snapshot](../evidence/control-plane-command-connections.md#operating-metrics-and-concurrent-charges) reads run costs, usage and coverage together.
The [database tests](../../tests/control_plane/test_operating_metrics.py) distinguish a zero charge from missing usage and retain unmatched charges.
The [metrics guide](../runbooks/control-plane-metrics.md#read-related-values-together) identifies which values share a query.
PostgreSQL tests commit changes while reading run failures, pending approvals, estimates and charges.
The [cost ratios](../evidence/control-plane-command-connections.md#cost-per-accepted-outcome) read accepted outcomes, charges and reservations together.
A new review can remove an acceptance before another run incurs costs.

The [budget event tests](../../tests/control_plane/test_event_outbox_store.py) validate staged policy and usage snapshots against the v1 contracts.
The [event catalog](../guides/event-catalog.md#budget-event-snapshots) describes pending records and separate usage notifications.
The [model retry tests](../../tests/control_plane/test_llm_budget_events.py) check committed and rolled-back policy edits across both model APIs.
The [PostgreSQL claim tests](../../tests/control_plane/test_budget_holds.py) vary policy and settlement commits independently.
An equal charge and open hold both count toward the limit. Replaying settlement adds no charge or event.

The [JetStream recovery tests](../../tests/integration/test_nats_event_recovery.py) distinguish first-delivery backlog from outstanding acknowledgments.
They check that a replacement consumer receives the interrupted message and both untouched messages.

Exit requires fault tests and an observed recurring-work pilot within
declared thresholds. Do not infer distributed ownership from a `RUNNING`
check or whole-system idempotency from one component's unique key.

The [Bitable decision tests](../../tests/integration/test_bitable_approval.py) race confirmations and rejections against Redis.
They verify the proposer, operation and exact field values, including member links that change after review.
The provider is simulated. Live card delivery and Redis failover remain open.

[Feishu decisions](../runbooks/product-governance.md#verify-feishu-decisions)
require verified callbacks and attributable operators. The Rust gateway and
the direct Python bot check the sender before reading requirements.
Python cards keep display names separate from workflow actor IDs.
The [decision tests](../../agents/requirement_manager/tests/integrations/feishu/test_handlers.py) check six signed actions across three operator formats and two directory outcomes.
They compare exact reviewer and requirement IDs, batch order and rejection reasons.
PRD prompts omit the reviewer field. Batch receipts count individual
outcomes. A local PostgreSQL check covered
15 signed batches, including five database faults. Reviewer eligibility
and live delivery require separate checks.

## M2 — Executor and Integration Conformance

The Requirement Manager redirects legacy requests to the versioned API.
The [route tests](../../agents/requirement_manager/tests/test_routes.py) check five methods, query preservation, and missing routes.
An unknown versioned path now returns HTTP 404 without a redirect loop.

The optional [Python callback](../../services/gateways/user_interaction/README.md#optional-python-callback)
admits signed private text and uses the authenticated Chat Agent boundary.
The [callback tests](../../services/gateways/user_interaction/tests/unit/test_webhook.py)
cover replay, excluded traffic and bounded replies.
Live provider delivery and recovery across an ingress switch remain open.

The native receiver supplies a stable versioned HTTP boundary for the
Requirement Manager, PJM, Dev, and QA runtimes. Its contract is default-off,
company-scoped, idempotent by run ID and backed by owner-local durable
receipts. Synthetic handler conformance across all four runtimes and
PostgreSQL replay/concurrency behavior are verified; see the [native executor
engineering receipt](../evidence/native-executor-engineering-2026-10-01.md)
and [native executor runbook](../runbooks/native-executor.md). A `recorded`
receipt is not accepted delivery. No new bus events were introduced.

Python agent apps use [route templates in HTTP telemetry](../architecture/observability-guidelines.md#http-request-privacy).
The [runtime checks](../../tests/integration/test_runtime_error_contract.py)
cover successful requests, rejected requests and failures without recording
raw request paths. Python services and the standalone worker also filter
outbound HTTP client logs. Local checks cover request URLs, response
headers, retry warnings and full connection pools.

The [delivery field checks](../evidence/roadmap-engineering-baseline-2026-12-01.md#persisted-delivery-fields)
exercise 16 event metadata combinations and all four QA JSONB omission cases.
They cover event reconstruction and database defaults. Broker recovery requires separate evidence.

The default-off Requirement Manager handoff binds a confirmed native
requirement to the selected Control Plane run and to existing OpenProject
project and work package IDs. The Requirement Manager compares its own
executor receipt to the persisted work-item run and atomically stages one
handoff. After human approval, PJM releases development children only after
the provider returns every child ID. Isolated PostgreSQL, Redis and loopback
HTTP tests exercise complete and partial writes. See
[handoff acceptance](../../tests/integration/test_requirement_delivery_handoff.py).

Control Plane retention has a default-off, company-scoped path with a minimum
90-day cutoff, batches capped at 1,000, pending-event and artifact-evidence
pins, and compact replay tombstones. Eight isolated PostgreSQL cases cover preview, apply, batching and replay.
The [batch measurements](../evidence/roadmap-engineering-baseline-2026-12-01.md#physical-retention-batches-on-2026-12-27)
cover up to 1,000 audits and 1,000 knowledge pointers per request.
The path does not erase WAL or
backup copies, and operational retention/recovery sign-off remains open.
Eight [native receipt cases](../runbooks/native-executor.md#v1-receipt-retention-invariant)
show how a lost response prevents replay and a lost claim permits a second invocation.
Physical retention of the four native receipt ledgers remains open.
Live provider pilots and R0 deployment acceptance also remain open.

The native receiver engineering boundary and one scoped handoff are implemented
and synthetically verified. M2 acceptance still requires target-environment
evidence described above. Certify the existing `http` and
selected gated local-process paths for any release that relies on them.
Codex/Claude registry entries do not establish dedicated or production-tested
integrations. Test workspace/secret isolation, policy checks, artifact
collection, usage attribution, timeout/cancellation, retry semantics and
version compatibility through the same work-item/run contracts.

The [local process checks](../../tests/control_plane/test_process_conformance.py) exercise descendants that keep output pipes open after the leader exits.
Timeout, termination and cancellation stopped their delayed writes on Linux.
A [cleanup ordering check](../evidence/roadmap-engineering-baseline-2026-12-01.md#process-cleanup-during-cancellation) covers repeated cancellation before exit.
The runner validates output even when a child closes its input pipe before the first write.
A regression check covers a child that exits between opening and reading its process state.
A separate check covers clean exit during a pause decision.
The [pipe checks](../../tests/control_plane/test_agent_runner_process.py) send large requests to executors that write both streams before reading input.
Each stream accepts 1,000,000 bytes. Overflow on either stream fails the run.
The [operator guide](../runbooks/product-governance.md#execution-decisions-and-recovery) describes the process group boundary.

Choose one new executor from a concrete operator need. Use its actual
capability matrix and conformance results to decide whether a versioned HTTP
adapter, ACP for an executor client, A2A for remote task handoff, or MCP for
tool access is appropriate. These protocols solve different boundaries and
do not replace Cell's approvals, budgets or company object ownership. No
framework adoption or new provider roster is required for M0.

The [OpenProject sync acceptance](../../tests/integration/test_requirement_delivery_handoff.py)
follows 101 synthetic work packages through the operator API, Bitable projection, PJM approval and Dev handoff.
One task has a child on the second page. Only the unrelated feature requests decomposition.
Repeating the sync preserves the mapped records and the pending decision.
The same test injects a second-page failure and a rejected Bitable write.
Two recovery cases interrupt a create after the provider writes the record.
One loses the acknowledgement. The other rolls back the local mapping.
Each replay links the original Bitable record before requesting approval.
The Sync runtime uses a one-connection pool in these tests and releases it before provider requests.
A PostgreSQL case races three sessions per work package and checks that pending reservations block a downgrade.

Both Sync engines publish staged events after commit.
The [delivery tests](../../shared/capabilities/sync/tests/unit/test_engine.py) cover broker rejection, exceptions, receipt failures and cancellation.
New failure receipts retain stable reasons without copying provider messages.
The [broker publish diagnostics](../guides/operations.md#51-eventbus-pending-replay) identify the event and exception type.
The [Redis](../../tests/unit/test_event_bus.py) and [JetStream](../../shared/infra/tests/test_nats_event_bus.py) tests check those fields when a write fails.
The [retry tests](../../shared/capabilities/sync/tests/unit/test_outbox.py) check that one failed publication leaves later events deliverable.
An accepted publication with a missing receipt can repeat. Consumers must still deduplicate by event ID.

Assume OpenProject serves the same filtered set in stable order and reports its size accurately.
Each validated page then adds its declared number of distinct IDs.
Sync rejects a duplicate ID or a change in the declared total.
When the count reaches that total, every visible ID occurs once.
The [pagination tests](../../tests/unit/test_openproject_collection.py) cover different totals, page sizes, and provider orderings.

An equal-size change between requests can escape these checks.
For example, the first page returns `[1, 2]` from `[1, 2, 3, 4]`.
After the source becomes `[2, 3, 4, 5]`, the second page returns `[4, 5]`.
The combined read misses ID 3. OpenProject offset pagination provides no snapshot token.

The [operator API reference](../guides/api-reference.md#openproject-sync-results) describes the reported outcomes.
The [recovery runbook](../runbooks/product-governance.md#recover-an-openproject-projection) explains how to inspect pending creates.

### Feishu private replies

The [gateway tests](../../rust/gateway/src/routes.rs) send signed Feishu messages through both webhook aliases.
They verify one authenticated Chat Agent request and a private reply for duplicate deliveries.
They also check sender identity, group isolation and admission limits.
The [operator checks](../runbooks/product-governance.md#verify-private-feishu-replies) still need a configured live provider and an authorized user.

### Feishu SDK receipts

The [Python adapter tests](../../shared/integrations/feishu/tests/test_sdk_transport.py)
cover credential refresh, redirect handling and Bitable create outcomes.
Message creation and replies require HTTP success, an integer provider code of zero and a nonblank message ID.
A receipt confirms provider acceptance. It cannot confirm delivery to the intended reader.
Loopback checks exercised 13 authenticated SDK methods on versions 1.5.3
and 1.6.2. The [operator checks](../runbooks/product-governance.md#verify-feishu-sdk-receipts)
still require a live tenant and approved test records.

### Gateway smoke and callback checks

The [Compose smoke suite](../architecture/testing-strategy.md#27-critical-flow-e2e-tests) verifies the deployed HTTP and gRPC paths in a local test project.
All seven checks passed locally. Restoring the obsolete statistics path in a disposable copy produced HTTP 404 and failed the command.
The two signed callback paths run in Rust with recorded dependencies. Real platform and target deployment acceptance remain open.

### PJM approval and recovery

The operator reviews a specific plan before PJM can create children.
Delayed intake cannot reopen a rejected plan. A manual retry keeps the original decision until a replacement proposal commits.
PJM checks the consumer's payload limits before reserving a retry or replacing an exhausted delivery.
The reservation binds the company, OpenProject destination, child types and approval requirement.
An ordinary sync cannot reopen a failure after PJM discovers a closed approval during recovery.
The [retry procedure](../runbooks/product-governance.md#recover-an-exhausted-pjm-retry) covers exhausted deliveries and requires another human review.
Both Feishu handlers pass the proposal ID and the reviewer ID to PJM.
PJM saves one marker before each request and verifies the provider's child IDs.
When PJM requests an assignee, it checks the user link on creation and recovery before releasing work to Dev.
An interrupted write resumes the same approval. An uncertain create requires a unique matching receipt.
Only a complete set of children permits a Dev event.
PJM owns this release. The Coordinator can observe progress and request QA.
Dev checks the publisher, version and complete batch before planning work.
The [broker replay cases](../../tests/integration/test_dev_qa_delivery.py) cover an old Coordinator release, malformed children and a valid PJM retry.

The [delivery tests](../../tests/integration/test_requirement_delivery_handoff.py) cover competing decisions, failed writes and restart with a fresh PJM agent.
The [retry cases](../architecture/testing-strategy.md#pjm-decomposition-replay-and-retry) retain one pending approval after a lost reply and operator requeue.
The [local OpenProject results](../evidence/pjm-approved-writes.md) separate real API observations from injected failures.
See the [review contract](../guides/api-reference.md#review-a-pjm-proposal) and [upgrade procedure](../runbooks/product-governance.md#recover-an-approved-pjm-write).
The target deployment still needs live Feishu, project permissions, operator recovery and business acceptance.

## M3 — Measured Self-Evolution

Connect the Control Plane proposal ledger with the existing evaluation,
canary, rollback and collaboration-shadow components through owned ports.
Start with one **L1 skill**; L2 architecture and L3 collaboration changes
remain separately reviewed experiments with their own boundary/release gates.

1. Freeze baseline skill/model/config versions and a versioned synthetic
   evaluation set, including failure and policy-denial cases.
2. Compare baseline and candidate on accepted outcomes, quality, full attempt
   cost, latency and human interventions under the same budget and rubric.
   Report sample size and uncertainty. Stronger models or cheaper routing
   are promoted on measured results, not model name or reviewer preference.
3. Link proposal, evidence, approval, experiment and deployed skill version.
   Shadow runs cannot perform live external writes. Approval precedes live
   canary/promotion; an approved ledger state alone does not apply an artifact.
4. Use declared quality, safety and cost thresholds to promote, reject or
   roll back. Verify restoration of the prior version and durable audit state
   under an injected regression and an interrupted experiment.

[Automatic optimization](../guides/operations.md#automatic-optimization) uses only traces attributed to the deployment company.
The [integration tests](../../shared/evolution/tests/test_integration.py) check triggering events and mixed history before reflection.
Existing history without company evidence remains excluded.

The [synthetic release test](../../tests/integration/test_evolution_loop_acceptance.py) compares 50 paired cases.
Each arm includes 48 accepted outcomes, one required denial and one failed case.
The [comparison tests](../../shared/evolution/tests/test_evaluation_batch.py) cover exact limits, small overruns and quality regressions hidden by rounding.
The [release checks](../../tests/control_plane/test_evolution_deployments.py) reject contradictory results and recheck historical costs before canary or promotion.
They retain receiver reconciliation and rollback. Live quality and cost measurements remain open.

The [operator panel](../../frontend/src/features/evolution-operations/ui/evolution-evaluation-release-panel.tsx) shows earlier reports and both skill versions.
A frozen release uses its linked evaluation even when a newer report exists.
The [rollback test](../../tests/integration/test_evolution_loop_acceptance.py) reopens the proposal after promotion and uses its recorded inputs for rollback.
The same PostgreSQL test interrupts receipt lookup and races two reconciliation requests.
Each request finishes its read before contacting the receiver. Only one can acknowledge the pending command.
The panel blocks release commands if that report is missing.

If the release reply is uncertain, the panel keeps the submitted report and six inputs while the proposal stays open.
The panel blocks new release requests while the result is unknown.
After reconciliation or recovery, the panel checks the saved proposal against the receipt and the known inputs.
The [panel tests](../../frontend/src/features/evolution-operations/ui/evolution-evaluation-release-panel.test.tsx) cover conflicting receipts and unavailable configuration.
They also start a shadow release with the second of two reports that share versions and sample counts.
After a lost canary reply, only the original deployment and report allow the operator to request rollback.
The panel blocks release actions if either identifier changes.

Local Chromium checks exercised lost shadow and canary replies against PostgreSQL and a signed HTTP receiver.
An undelivered shadow command required a confirmed miss and simulated expiry before replacement.
Each scenario ended with four receiver receipts and the original skill active after rollback.
These checks used synthetic data and operator decisions.
The [operator procedure](../runbooks/product-governance.md#evolution-and-audit-evidence) covers review and recovery.

Simple work may use a smaller model when it passes the task's quality and
policy gate; ambiguous, failed or sensitive work escalates through an explicit
policy. This supports Cell's goal that improved model capability strengthens
the system without making its operating cost or governance opaque.

## M4 — Company Reuse and Organizational Knowledge

Deliver versioned playbooks for the accepted software-delivery and reporting
flows. Export/import company structure, goal/role policies and skill references
with collision handling and validation. Exclude credentials, contacts,
provider account state and environment-specific identifiers. An operator
reviews imported permissions before execution. Import does not start agents.

The [v1 example](../examples/company-playbooks-v1.json) assigns software delivery and operating reports to five roles.
The [review procedure](../runbooks/product-governance.md#company-templates-and-knowledge) covers both playbooks.
The operator console clears the review after any JSON edit.

Give reusable knowledge an owner, provenance, permission scope, version,
retention and deletion path. Test retrieval under allow/deny cases and keep
private evaluation data separate from public synthetic examples. Reuse the
existing artifact/vector boundaries before proposing another memory service.

The [browser case](../../frontend/e2e/control-plane-real-api.spec.ts) uses the displayed artifact ID to create a knowledge reference after report acceptance.
The operator selects a [company reader role](../runbooks/product-governance.md#company-templates-and-knowledge) and verifies the stored grant.
The lookup preserves manually entered IDs and grants outside the first 500 results.
The access form enforces the limit of 100 distinct readers without truncating the draft.
Deletion requires a new read and review after a version conflict.
The [company tests](../../tests/integration/test_company_reuse_acceptance.py) verify the stored knowledge reference and tombstone on PostgreSQL.
They also check the playbook round trip, permission checks, paused policies, and absence of runs.
One export previously combined an old goal list with a newly committed budget.
PostgreSQL now uses repeatable read for the export. SQLite starts a read transaction before the first query.
All four reads share that transaction, so a goal and budget committed together appear together.
The tests commit both during exports with 0, 499, and 500 existing goals on both databases.
The next request sees the pair or rejects 501 goals.

## R0 — Deployment Acceptance and Backend Migration

[Backend Migration Plan](../architecture/migration-plan.md) remains canonical
for six-stage architecture status and S4 cutovers. Keep the default modular
deployment until a runtime satisfies all
[service split pre-conditions](../architecture/service-boundaries.md#1-default-posture).
Prepare S4.1 migration/restore rehearsal in parallel; accept S4.2 and the
ADR-0009 S4.3 Sync split only when their own gates pass. The planned split
remains on the backlog; another project's topology does not justify it.

The [database probe](../guides/operations.md#5-health-checks) checks connectivity.
Each runtime owns its readiness decision.
Verify recovery after a database outage in the target environment.

The [Dev restore rehearsal](../architecture/evidence/dev-migration-s41.md#native-delivery-and-value-comparison-on-2026-12-26) checks native dispatch evidence and legacy tasks.
The [downgrade tests](../../tests/integration/test_guarded_downgrades.py) cover committed and rolled-back writers, stale snapshots and schema selection.
The [operations guide](../guides/operations.md#91-migration-round-trip-verification) records the isolation requirement and the local counterexamples.
Production backup verification and operator approval remain open.

R0 records target revision, declared SLOs, observed dates, supported adapters,
secrets/auth configuration, migration ownership, recovery drills and release
sign-off. Extracted runtimes require at least 14 days and 1,000 matching
requests in realistic target staging, plus tested compatibility fallback. A
CI image build or shared-chain migration round trip cannot close that
acceptance.

## Outcome Scorecard

Set numerical targets from the M0 baseline and record them before a pilot or
experiment. Until measured, targets and current performance are pending.

| Measure | Definition / decision use |
|---------|---------------------------|
| Accepted outcome rate | Reviewed, accepted goal-linked outputs / attempted work items; report failed, rejected, canceled and approval-blocked work separately |
| Cost per accepted outcome | All attributed model/tool spend, including retries and failed attempts, / accepted outcomes; identify unmetered or estimated costs |
| Human intervention | Required board approvals and unplanned rescue/rework per outcome, reported separately |
| First-success time | Clean setup time and workflow-to-accepted-artifact time, measured separately |
| Recovery and duplicate effects | Measured restart/recovery interval and duplicate business effects in concurrency/redelivery fault cases; duplicate effects must be zero in the accepted cases |
| Policy compliance | Unauthorized launches, unapproved sensitive effects and privacy leaks in the declared negative-case suite; any failure blocks promotion |
| Evolution value | Candidate quality/cost/latency versus a frozen baseline, with sample size, policy results and verified rollback |

The [operator workbench](../../frontend/src/widgets/control-plane-workbench/ui/operating-metrics-panel.tsx) reports goal-linked acceptance separately from run success.
The [scorecard checks](../../tests/control_plane/test_operating_metrics.py) cover retries, revised reviews, missing goals and pending approvals.
The [browser workflow](../../frontend/e2e/control-plane-real-api.spec.ts) accepts one item after two attempts.
Its final acceptance rate is 100%. Its run success rate is 50%.
The [counting rules](../runbooks/control-plane-metrics.md#read-goal-linked-acceptance) describe the denominators and evidence limits.
The [local measurements](../evidence/control-plane-command-connections.md#goal-linked-acceptance) separate the cost of the new counts from earlier query savings.
The [three scripted cases](../evidence/fixed-outcomes-2026-12-27.md#scripted-interventions) count required approvals separately from recovery actions and additional reviews.
The local workflow establishes no pilot baseline.

## Maintenance and Public Evidence

Each delivery issue names a milestone, responsible role, dependency,
acceptance cases and evidence target. Record implementation and acceptance
separately. Versioned source/CI links and sanitized outcomes belong in public
docs; personal contacts, private infrastructure links, credentials, customer
data and raw production logs do not.

Update the [Product Model](./product-model.md), migration priorities,
[Backend Target Architecture](../architecture/backend-target-architecture.md#5-phased-migration-roadmap),
[Backend Evolution Plan](../architecture/backend-evolution-plan.md#0-status-update)
and documentation index when sequencing or acceptance changes. Runtime IDs,
APIs, event contracts and deployment behavior change only through their own
reviewed implementation work. General workflow building, hosted multi-tenant
SaaS and unattended sensitive decisions remain outside the current scope.
