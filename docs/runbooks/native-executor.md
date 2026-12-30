# Native executor runbook

This runbook describes the owner-local native executor boundary for the
Requirement Manager, PJM, Dev, and QA runtimes. It is an implementation
reference; enabling the endpoint does not establish production readiness or a
live platform pilot.

## Enablement and ownership

`NATIVE_EXECUTOR_ENABLED` is off by default. Leave it off until the runtime
schema is migrated, the internal network and credentials are configured, and
the owning service's action allowlist has been reviewed. The default request
timeout is 90 seconds and is configurable from 1 to 110 seconds.

Each runtime owns its own receipt ledger and session. The table names are
`requirement_manager_executor_requests`, `pjm_executor_requests`,
`dev_agent_executor_requests`, and `qa_executor_requests`. Requests must use
the owning runtime's configured company ID; the current default is
`cmp_wisdoverse_cell`. The executor does not connect to another runtime's
database. Apply the normal Alembic migration before enabling the feature; the
development-only table initializer is not a deployment migration.

The runtime exposes:

- `GET /api/v1/executor/capabilities`
- `POST /api/v1/executor/requests`
- `GET /api/v1/executor/requests/{run_id}?company_id={company_id}`

All three endpoints require `X-Internal-Key`. Keep that key in the secret
manager and send it only over the private service network. The POST also
requires `X-Executor-Contract: 1.0` and `Idempotency-Key` equal to the body
`run_id`. If supplied, `X-Trace-ID` must exactly match the body's `trace_id`.
The receiver rejects mismatches and requests for another owning company.

## Request and native action translation

The version 1.0 request is a strict JSON object:

```json
{
  "schema_version": "1.0",
  "company_id": "cmp_wisdoverse_cell",
  "action": "wakeup",
  "agent_id": "requirement-manager",
  "run_id": "run_01J...",
  "trace_id": "trace_01J...",
  "goal_id": null,
  "work_item_id": null,
  "input": {"action": "ingest", "content": "..."},
  "max_cost_usd": 2.0
}
```

For `action: "wakeup"`, the native action is `input.action`; for other
supported top-level actions, the top-level action is passed through. The
selected action must be in the runtime's fixed allowlist. A conflicting
`input.action`, an executor-owned `_executor_context` field, or a trace ID in
`input` that conflicts with the envelope is rejected. The runtime adds its
trusted executor context and trace ID before calling its own
`handle_request()` implementation.

The current action allowlists are deliberately narrow:

| Runtime | Actions |
| --- | --- |
| Requirement Manager | `ingest` |
| PJM | `config`, `get_decompose`, `retry_decompose` |
| Dev | `get_task_status`, `list_active_workflows`, `list_failed`, `retry_task`, `cancel_workflow`, `approve_workflow` |
| QA | `run`, `list_runs`, `get_run`, `stats` |

Use each runtime's established native input fields for the selected action.
For example, Requirement Manager `ingest` takes `content` and optional
`title`, `meeting_date`, `participants`, and `context`; its native receiver
sets the meeting source and source ID from the executor envelope.
QA `run` takes `agent_name`, optional `level`, `commit_sha`,
`mr_iid`, `gitlab_project_id`, and `requested_by`. See the owning
runtime request use cases for the complete action contract.

The request body is limited to 1,000,000 bytes. Native handler output must be a
JSON object and the serialized executor response is limited to 1,000,000
bytes. Execution is bounded by the configured timeout. A handler exception,
timeout, cancellation, or receipt persistence failure can occur after business
effects; the adapter marks the committed intent uncertain when possible and
returns an uncertain-effects error.

## Receipts, replay, and outcome meaning

The ledger commits a `running` intent before invoking the native handler. A
matching completed request replays its saved response. Reusing a `run_id` with
a different request hash or company is rejected. A duplicate whose prior
intent is still `running` or `uncertain` fails closed; the handler is never
automatically retried. Operators can inspect the owner-local receipt endpoint
to distinguish `running`, `uncertain`, and completed states. Reconcile any
uncertain business effects through the owning runtime before deciding on a new
run ID.

Successful handling returns status `recorded`, with the native result nested
under `output.native_result` and the executor context under
`output.executor_receipt`. This means the native request was recorded and
returned a response. It does **not** mean software delivery was accepted or
that a business outcome passed its acceptance gate. Control Plane acceptance
and human review remain separate.

`max_cost_usd` is a reserved ceiling supplied with the request. The response
returns that ceiling as `cost_usd` with `cost_is_estimate: true`; this ledger
does not meter actual runtime cost. Treat it as a conservative reservation,
not observed spend.

### V1 receipt retention invariant

For each owner, a run starts with no receipt. The first claim inserts its
unique run ID and commits the `running` intent before invoking the handler.
Inductively, once that row exists, every later claim loses the insert and
either rejects the request or replays the saved terminal response. Completion
and uncertainty change the row's state while preserving the unique run ID.
Keeping the row therefore prevents a second handler invocation for the run.

Deleting the run ID breaks that invariant. An ordinary retry would find no row,
claim the run again, and could repeat its effects. Keeping just the run ID and
request hash still blocks that claim, but loses exact replay. The same request
can produce a recorded result in one execution and a failed result in another.
Their run ID and request hash are identical, so replay cannot distinguish the
two without retaining their outcome and response. Under v1, keep the claim and
the complete terminal response for as long as that run ID can be retried.

The [Lean model](../../proofs/Delivery.lean) counts dispatch permissions for one owner and run ID.
`nativeMissingResponseBlocksReplay` covers a matching request with no saved response.
`nativeRowLossAllowsSecondAcquisition` gives a trace with two permissions when the row disappears between attempts.
The [SQLite check](../../tests/lean_conformance.py) compares five model decisions with the receiver.

The [PostgreSQL cases](../../tests/integration/test_native_executor_postgres.py)
exercise all four owners with both recorded and failed results.
If the database commits completion but the adapter loses the acknowledgement,
the first call can return 503 with `executor_effects_uncertain`. The update to
`uncertain` applies only to a `running` row. The terminal receipt survives.
Retrying the same request returns that receipt. Changing the input returns
409 with `executor_request_conflict`. Both paths leave the handler count at one.

The retention tests also retry a run after three changes in an isolated schema.

| Stored data | Result on retry | Total handler calls |
|---|---|---:|
| Full row with both timestamps moved back five years | Original response | 1 |
| SQL `NULL` response, changed request | The executor returns 409 with `executor_request_conflict` | 1 |
| SQL `NULL` response, original request | The executor returns 503 with `executor_effects_uncertain` | 1 |
| Row removed | A second invocation can produce a different outcome for the same request | 2 |

Changing the timestamps simulates age. It does not establish a safe expiry date.
Never apply the test mutations to a live ledger.

## Review a native Requirement Manager intake

Upgrade the Control Plane and operator console before PJM emits versioned WBS reviews.
Keep older PJM consumers stopped during the rollout.
The [review contract](../guides/api-reference.md#review-a-native-openproject-plan)
adds the ordered plan to the company approval record.
Check which operators can read task titles through `control-plane:read`.

Before upgrading PJM, check pending native approvals against the original OpenProject server.
Older plans can lack a server binding. Their default type IDs, `272` and `267`, cannot identify the original server.
Keep releases paused until the project owner verifies the destination and project.
If either type ID changes, these plans require reconciliation.
New reviews bind the server URL and both IDs. Previously released results remain readable after a configuration change.

Deploy the updated PJM consumer before turning on native handoffs. Older PJM
consumers interpret the shared decomposition event as legacy work. Enable
`NATIVE_EXECUTOR_ENABLED` and `DELIVERY_HANDOFF_ENABLED` on the migrated
runtime. Set `DELIVERY_CONTEXT_BASE_URL` to the private Control Plane
origin and `DELIVERY_NATIVE_RM_BASE_URL` to the private Requirement Manager
origin. The bundled Compose topology can use `http://127.0.0.1:8000` for both.
Include the Requirement Manager origin in
`CONTROL_PLANE_HTTP_ADAPTER_ALLOWLIST`. Configure the persisted
`requirement-manager` role to use that HTTP origin, path
`/api/v1/executor/requests`, executor contract version `1.0`, and the usual
execution permissions and budget. The Control Plane forwards its configured
`PM_API_KEY` only to that native intake endpoint. The Requirement Manager also
requires the internal key on the review and handoff requests.

1. Run the existing goal-linked work item with
   `POST /api/v1/control-plane/work-items/{work_item_id}/run`. Choose
   `requirement-manager` and set `input.action` to `ingest`. Retain the
   returned run ID and choose one of the returned native requirement IDs.
2. Read `GET /api/v1/requirements/{requirement_id}/delivery-review` with
   `control_plane_run_id`, `goal_id`, and `work_item_id` query parameters.
   A scoped operator token needs `control-plane:read` and `work:execute`.
   To confirm a pending or changed requirement explicitly, send
   `PUT /api/v1/requirements/{requirement_id}/delivery-confirm` with the
   company, goal and work IDs, the reviewed requirement hash, and the
   `native_intake` returned by review. The Requirement Manager checks the
   scope and hash against the locked row and records the authenticated
   operator through its existing confirmation lifecycle. Re-read the review
   after changes.
3. Post the reviewed `requirement_hash`, `native_intake` (the
   `control_plane_run_id` and `native_request_hash` returned by review),
   company, goal and work IDs, existing OpenProject project and parent work
   package IDs, and a reason to
   `POST /api/v1/requirements/{requirement_id}/delivery-handoff`. Use
   `Idempotency-Key: requirement-delivery:{requirement_id}`. Choose a parent
   with no existing PJM decomposition. A native test project can stay outside
   the automatic Sync decomposition list (`DECOMPOSE_PROJECT_IDS`). The
   Requirement Manager compares its owner receipt and meeting to the persisted Control
   Plane work-item run before recording the mapping and outbox event. Exact
   handoff replay returns the same receipt and event ID.
4. Read the work item's **Delivery progress** in the workbench. Its API is
   `GET /api/v1/control-plane/work-items/{work_item_id}/delivery` with
   `company_id`, `intake_run_id` and `parent_wp_id`.
   Open the linked WBS request in **Approvals**.
   Match its approval ID to the ID in **Delivery progress**.
   Match the intake run to the successful Requirement Manager run for this work item.
   Verify the project, parent, ordered stories, tasks and estimates.
   Select the confirmation checkbox only after reviewing the plan.
   Approve using an authenticated account with `approval:resolve`.
   A changed WBS or expired approval requires a fresh review.
5. Choose **Start the approved delivery**. The `/delivery/start` command
   uses the same selectors in a JSON body and requires `work:execute`.
   It reserves the PJM budget and records a separate delivery run before
   releasing the WBS. PJM writes OpenProject and publishes the actual child
   IDs. Dev verifies each task against the released WBS and live reservation
   before planning or submitting it to Forge. High-risk plans need their own
   technical approval. Critical actions require manual handling.
6. Read each child's Dev task, Forge workflow and QA result. Expand the
   result to inspect the GitLab project, MR, checked head and manifest/report
   hashes. QA checks the Python files in the named runtime at that revision.
   Forge commit authorship and actual provider charges remain unverified.
7. Choose **Create delivery artifact** when all released children pass.
   `POST /delivery/complete` commits one settlement and one evidence artifact.
   Parent delivery starts through the HTTP adapter. Its completion audit and
   evidence keep that adapter even if an operator edits `pjm-agent` after release.
   Unknown spend is charged at the reserved ceiling and identified as an
   estimate. Use **Review delivery artifact** to inspect and accept or reject
   that exact artifact with a reason. Close the parent after acceptance.

Native review and closure require the original `run_walkthrough` created by `pjm-agent`.
A matching content hash alone cannot establish that identity.
If the delivery read or review reports an integrity error, stop the handoff.
Compare the stored type, creator and artifact ID with the original delivery run.
Preserve the review history during investigation. Do not approve a substitute artifact.

Configure an active `pjm-agent` HTTP role with `adapter_config.base_url`
equal to `PJM_AGENT_URL`, `action=native_delivery_release`, a positive
`max_cost_usd`, permissions `work.execute`, `adapter:http` and
`tool:native_delivery_release`, and an applicable funded budget. Add the PJM
origin to `CONTROL_PLANE_HTTP_ADAPTER_ALLOWLIST`. Set
`DELIVERY_NATIVE_DEV_BASE_URL` to the private Dev origin. Only the Control
Plane and PJM need `DELIVERY_RELEASE_API_KEY`; Dev reads child authorization
through the existing internal service credential. Enable both rollout flags
on participating runtimes. The operator browser uses its existing proxy.

If a provider write is uncertain, inspect the PJM `native_write` receipt or
Dev workflow intent and the provider record before any manual repair. A lost
Forge create response can leave the workflow ID unknown. A known workflow
ID permits a status read. The seven-day parent lease requires explicit
operator reconciliation after expiry. Retain the owner records when
disabling the feature to preserve evidence and prevent duplicate submissions.

## Migration and rollback

The migration `20261001_native_executor_receipts` creates all four owner-local
ledger tables. Its downgrade refuses to drop any nonempty ledger because those
intents prevent old run IDs from reopening possible business effects. Do not
clear these tables as a routine rollback step.

To roll back the feature, set `NATIVE_EXECUTOR_ENABLED=false` and redeploy the
runtime. Keep the ledger tables and their rows so operators retain the replay
and reconciliation record. Only consider schema downgrade after a separately
reviewed purge and verified empty ledgers.

Dev S4.1's historical migration and restore proof covered its then-current
three-table cutover. The executor receipt ledger is additional state and that
evidence does not cover it. Any deployment with the native executor enabled
must include the new ledger table in its backup, restore, cutover, and rollback
scope. Do not cite S4.1 as proof of this ledger's recovery behavior.
