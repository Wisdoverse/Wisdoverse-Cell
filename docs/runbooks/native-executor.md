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

## Review a native Requirement Manager intake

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
4. Review the PJM WBS and resolve its linked Control Plane approval as a
   human operator with `approval:resolve`. Then use the existing PJM
   decomposition approve action to perform the OpenProject write. Native
   child dispatch requires a complete set of distinct OpenProject IDs.

If an approved write fails or returns an uncertain result, read
`GET /api/v1/pm/decompose/{wp_id}` and inspect
`decompose_result.native_write`. It shows known story and task IDs and
whether reconciliation is required. A record still in `writing` after
failure also requires reconciliation. Inspect the provider's parent and
children before any manual repair. The normal PJM retry action and inbound
handoff replay preserve the native WBS and issue no further creates.

The [PostgreSQL and Redis integration cases](../../tests/integration/test_requirement_delivery_handoff.py)
exercise the native intake through PJM with a deterministic OpenProject HTTP
fixture. The stage ends at the child dispatch event. A complete delivery still
requires linked Dev execution, verified QA evidence, and human acceptance of
every child and the parent outcome.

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
