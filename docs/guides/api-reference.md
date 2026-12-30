# Wisdoverse Cell API Reference

Last updated: 2026-10-01

This page documents the current HTTP surface at a contract level. English is
the primary language for API descriptions. Response examples may include
external platform field names or fixture values when those names are part of a
real integration contract.

## Authentication

| Mechanism | Header or flow | Applies to |
|-----------|----------------|------------|
| Internal service key | `X-Internal-Key: <shared_secret>` | Agent-to-agent calls, control-plane routes, DSAR routes, detailed health/status routes |
| Control Plane operator token | `X-Control-Plane-Operator-Token: <operator_token>` | Control Plane operator routes; server configuration stores SHA-256 token hashes, actor IDs, company scopes, action scopes, and optional role IDs |
| Feishu/Lark signature | `X-Lark-Request-Timestamp`, `X-Lark-Request-Nonce`, `X-Lark-Signature` | Feishu webhook callbacks |
| WeCom signature | WeCom webhook verification fields | WeCom webhook callbacks |
| None | Not required | Basic liveness and readiness probes |

The web console renders its login form with POST and enables submission after hydration.

Internal key comparison must use constant-time comparison. Development
environments may skip the check only when `internal_service_key` is not
configured.

Control Plane routes resolve operator identity from server-side configuration;
request bodies cannot set the authenticated actor. Company and action scopes
are checked against the resolved resource company. In production/staging,
missing operator configuration returns `503 operator_auth_not_configured`.
Development board access is a development-only fallback.

Feishu webhook handlers must verify the raw request body before event dispatch,
card action handling, or message processing when signature verification is
enabled. Missing keys, missing headers, or mismatched signatures fail closed for
ordinary callbacks. The only exception is Feishu's encrypted URL verification
challenge: when the body contains an `encrypt` wrapper and no signature headers,
the gateway decrypts the challenge with `FEISHU_ENCRYPT_KEY` and responds with
the decrypted challenge value.

The Rust gateway and the shared Python webhook require verification for
business callbacks. Disabling verification keeps URL challenges available.
Other callbacks can receive HTTP 200 without reaching a handler. The Rust
gateway returns error cards for decoded card actions in this mode.

## Common Service Endpoints

Services created through `create_agent_app()` expose:

| Method | Path | Auth | Purpose |
|--------|------|------|---------|
| `GET` | `/health` | None | Liveness probe |
| `GET` | `/health/ready` | None | Readiness probe |
| `GET` | `/health/ready/detail` | Internal key | Detailed dependency readiness |
| `GET` | `/health/startup` | None | Startup probe |
| `GET` | `/status` | Internal key | Agent runtime status |
| `POST` | `/agent/request` | Internal key | Generic request boundary for deployed agents |

`POST /agent/request` is the preferred production boundary for control-plane
wakeups. It avoids importing agent implementation code across service
boundaries.

Example request:

```json
{
  "action": "wakeup",
  "agent_id": "ops-runner",
  "run_id": "run_...",
  "trace_id": "trace_...",
  "goal_id": "goal_...",
  "work_item_id": "work_...",
  "input": {}
}
```

## Error Shape

Services created through `create_agent_app()` return the shared structured
error envelope for `HTTPException`, request-validation failures, API-key
middleware failures, and unexpected server errors. The legacy FastAPI `detail`
field is still present while clients migrate.

```json
{
  "code": "requirement.not_found",
  "message": "Requirement not found",
  "trace_id": "trace_...",
  "timestamp": "2026-05-20T08:07:13+00:00",
  "details": null,
  "detail": "Requirement not found"
}
```

Every error response carries `X-Error-Code` and `X-Trace-ID`. Known
application errors use the namespaced values in `shared/api/errors.py`.
Unclassified `HTTPException` responses use `http.error`; unhandled server
errors use `internal.error`; validation failures use
`request.validation_failed` with `details.errors` populated.

Common status codes:

| Code | Meaning |
|------|---------|
| `200` | Success |
| `400` | Invalid request or business-rule rejection |
| `401` | Internal key authentication failed |
| `403` | Webhook signature or authorization failed |
| `404` | Resource not found |
| `500` | Internal service error |
| `502` | Upstream service error |
| `503` | Service not ready |

### Reviewed requirement delivery API

These Requirement Manager endpoints are disabled by default:

| Method | Path | Contract |
|--------|------|----------|
| `GET` | `/api/v1/requirements/{id}/delivery-review` | Requires operator `work:execute` for the configured company; returns title, description, status, confirmer and SHA-256 `requirement_hash` for review. |
| `POST` | `/api/v1/requirements/{id}/delivery-handoff` | Requires the reviewed hash, `company_id`, positive `project_id`/`wp_id`, `goal_id`, `work_item_id`, a review `reason`, and optional `project_name`. `schema_version` is `1.0`; extra fields are rejected. |

POST uses `Idempotency-Key: requirement-delivery:{id}` and optional
`X-Trace-ID` (at most 64 characters). The server uses the operator principal as the reviewer.
For a new handoff it reads the goal and work item through authenticated
Control Plane HTTP requests. Both replies must match the requested company
and goal. The work item must also match the requested work item ID and have
status `queued`, `ready`, `running`, `blocked`, `awaiting_approval`, or `failed`.
A mismatch or an unreadable reply returns `409` without queuing a handoff.

The server commits the receipt and decomposition event together. An identical
retry returns the saved receipt without repeating the two reads. A changed
body or a different requirement for the same company, project, and work
package returns `409`.
Unconfirmed or changed snapshots also return `409`; missing requirements return
`404`; disabled configuration returns `503`. Responses use the standard error
envelope. The receipt includes `reviewed_by`, `review_reason`, `event_id`, linked
IDs and `status=queued_for_decomposition`. Existing OpenProject identifiers are
reviewed inputs; this API does not verify or create objects on that platform.
See [operations](../runbooks/roadmap-delivery-retention.md).

### Native Executor API

The optional native executor receiver is available on Requirement Manager,
PJM, Dev, and QA services. It is disabled by default with
`NATIVE_EXECUTOR_ENABLED=false`. Each runtime writes receipts only to its own
database ledger and accepts only its configured owning company.

| Method | Path | Auth | Purpose |
|--------|------|------|---------|
| `GET` | `/api/v1/executor/capabilities` | Internal key | Reports runtime/company identity, enabled state, action allowlist, timeout, and fixed request/response limits |
| `POST` | `/api/v1/executor/requests` | Internal key | Executes one versioned native request and returns a durable receipt |
| `GET` | `/api/v1/executor/requests/{run_id}?company_id=...` | Internal key | Reads the receipt for a run owned by the requested company |

The version 1.0 request DTO is strict and contains `schema_version`,
`company_id`, `action`, `agent_id`, `run_id`, nullable `trace_id`, `goal_id`,
and `work_item_id`, JSON-object `input`, and bounded finite `max_cost_usd`.
Send `X-Executor-Contract: 1.0`, `X-Internal-Key`, and
`Idempotency-Key: {run_id}`. If `X-Trace-ID` is sent, it must match the body.
For `action: "wakeup"`, the runtime translates `input.action` to an
allowlisted native action. The action allowlists and operator behavior are
documented in the [native executor runbook](../runbooks/native-executor.md).
The runtime binds each run ID to the company and hash of the complete request:
an identical completed request replays its receipt, while a changed payload or
company fails closed. A `running` or `uncertain` receipt is never automatically
redispatched.

Responses use the strict `ExecutorResponse` DTO:

```json
{
  "schema_version": "1.0",
  "status": "recorded",
  "summary": "Native request recorded; business outcome acceptance is separate.",
  "cost_usd": 2.0,
  "cost_is_estimate": true,
  "output": {"native_result": {}, "executor_receipt": {}},
  "artifact_references": []
}
```

Here `cost_usd` is the reserved `max_cost_usd` ceiling, marked as an estimate;
actual usage is not metered by this receipt. `recorded` confirms only that the
native request returned and its receipt was stored. It does not mean QA,
review, or software delivery has been accepted. Input and output are capped at
1,000,000 bytes; the execution timeout defaults to 90 seconds and is
configurable from 1 to 110 seconds. A timed-out or otherwise uncertain intent
is not automatically redispatched. Reconcile it through the receipt endpoint
and the owning runtime.

Send `cost_usd` as a JSON number. Send `cost_is_estimate` as a JSON boolean when present.
The default is `false`. A quoted amount, a boolean amount or a quoted estimate flag invalidates the response.
For a valid v1 `failed` response, the runner preserves `cost_usd` and `cost_is_estimate` during settlement.
HTTP and process failures still return their adapter failure when the charge fits the reservation.
A higher charge returns `executor_cost_ceiling_exceeded`.
See [execution recovery](../runbooks/product-governance.md#execution-decisions-and-recovery) for estimates and uncertain attempts.

The same adapter is available through `POST /agent/request` only when the
caller explicitly sends `X-Executor-Contract: 1.0`. Without that header, the
legacy generic request behavior is preserved.

## Control Plane API

Mounted at `/api/v1/control-plane` when `CONTROL_PLANE_ENABLED=true`.

`POST /companies` returns HTTP 409 with `company_already_exists` when the company ID already exists.
This includes a concurrent request that commits the ID first, even through default company setup.
Read `GET /companies/{company_id}` before deciding whether to use that company.
When `metadata.template_import` is true, a reserved name on a different ID returns HTTP 409 with `company_template_name_collision`.
The name check ignores surrounding whitespace and case. Neither conflict replaces the company or adds a creation audit.

| Method | Path | Purpose |
|--------|------|---------|
| `GET` | `/companies` | List company contexts |
| `POST` | `/companies` | Create a company context |
| `GET` | `/companies/{company_id}` | Read one company context |
| `PATCH` | `/companies/{company_id}` | Update company name, mission, or metadata |
| `GET` | `/goals` | List durable company goals |
| `POST` | `/goals` | Create a goal |
| `GET` | `/goals/{goal_id}` | Read one goal |
| `PATCH` | `/goals/{goal_id}/status` | Update goal status and progress |
| `GET` | `/work-items` | List work items |
| `POST` | `/work-items` | Create a work item |
| `GET` | `/work-items/{work_item_id}` | Read one work item |
| `PATCH` | `/work-items/{work_item_id}/status` | Update work item status and owner |
| `GET` | `/work-items/{work_item_id}/activity` | Read activity and [costs across attempts](#read-costs-across-attempts) |
| `POST` | `/work-items/{work_item_id}/run` | Execute a work item through its owner agent or a supplied agent |
| `POST` | `/work-items/{work_item_id}/retry` | Re-run a work item through its owner agent or a supplied agent |
| `POST` | `/work-items/{work_item_id}/reassign` | Change work-item ownership without changing lifecycle status |
| `POST` | `/work-items/{work_item_id}/block` | Mark a work item blocked with a reason |
| `GET` | `/work-items/{work_item_id}/delivery` | Inspect the native delivery by company, original intake run ID and parent OpenProject WP ID |
| `POST` | `/work-items/{work_item_id}/delivery/start` | Reserve the distinct parent run and release the human-approved WBS |
| `POST` | `/work-items/{work_item_id}/delivery/complete` | Check every current child receipt, settle once and return the evidence artifact ID and hash |
| `POST` | `/work-items/{work_item_id}/close` | Close a work item as completed, failed, or cancelled |
| `POST` | `/work-items/{work_item_id}/accept` | Record explicit reviewer acceptance/rejection of a linked artifact and latest run, with evidence hash and reason |
| `GET` | `/decisions` | List decisions |
| `POST` | `/decisions` | Create a decision |
| `GET` | `/decisions/{decision_id}` | Read one decision |
| `PATCH` | `/decisions/{decision_id}/status` | Accept, reject, or supersede a decision |
| `GET` | `/artifacts` | List artifacts |
| `POST` | `/artifacts` | Create an artifact |
| `GET` | `/artifacts/{artifact_id}` | Read one artifact |
| `GET` | `/evolution-proposals` | List self-evolution proposals |
| `POST` | `/evolution-proposals` | Create a proposal and optional technical approval |
| `GET` | `/evolution-proposals/{proposal_id}` | Read one proposal |
| `PATCH` | `/evolution-proposals/{proposal_id}/status` | Update approval or rollout state |
| `GET` | `/runs` | List runs by descending start time, then descending run ID, before applying the limit |
| `GET` | `/runs/{run_id}` | Read one run |
| `GET` | `/agents` | List `AgentRole` records |
| `POST` | `/agents` | Create an `AgentRole` record |
| `GET` | `/agents/{agent_id}` | Read an `AgentRole` record and its `updated_at` timestamp |
| `PUT` | `/agents/{agent_id}` | Replace editable role fields. Optionally require the returned `updated_at` to match `expected_updated_at` |
| `GET` | `/agents/{agent_id}/prompt-config` | Read the persisted system-prompt override |
| `PUT` | `/agents/{agent_id}/prompt-config` | Update the persisted system-prompt override |
| `PATCH` | `/agents/{agent_id}/status` | Change agent role status |
| `POST` | `/agents/{agent_id}/wake` | Start a manual wakeup through the configured adapter. See [manual wakeup retries](#retry-a-manual-wakeup). A supplied `goal_id` that conflicts with the work item's goal returns HTTP 400 `link_mismatch` |
| `POST` | `/scheduler/heartbeats/run-once` | Run due heartbeat wakeups once |
| `GET` | `/approvals` | [Page through approval requests](#page-through-approval-requests) |
| `POST` | `/approvals/{approval_id}/approve` | Approve one request |
| `POST` | `/approvals/{approval_id}/reject` | Reject one request |
| `GET` | `/budgets/policies` | List budget policies by scope, period, status, or scope id |
| `POST` | `/budgets/policies` | Create a budget policy |
| `GET` | `/budgets/policies/{budget_id}` | Read one budget policy |
| `PATCH` | `/budgets/policies/{budget_id}` | Update budget limit, threshold, status, model allowlist, or metadata |
| `GET` | `/budgets/usage` | List budget usage records |
| `GET` | `/budgets/holds` | List open call holds for a company |
| `POST` | `/budgets/holds/{attempt_id}/reconcile` | Record a verified charge or release |
| `GET` | `/executions/unresolved` | List [unresolved execution leases](../runbooks/product-governance.md#heartbeat-review-and-recovery) for one required `company_id`. Requires company-scoped `control-plane:read`. |
| `POST` | `/executions/{run_id}/recover` | Close an expired execution after [operator reconciliation](../runbooks/product-governance.md#heartbeat-review-and-recovery). Requires company-scoped `execution:recover`, a nonblank reason and JSON `effects_reconciled: true`. |
| `GET` | `/audit-events` | List append-only audit events |
| `GET` | `/timeline` | Merge audit, approval, and budget evidence |
| `GET` | `/companies/{company_id}/template` | Export a portable company template with secret scrubbing |
| `POST` | `/company-templates/import` | Create a company with paused roles and budgets from a reviewed template |
| `POST` | `/knowledge` | Register company knowledge as an existing same-company artifact URI reference |
| `POST` | `/knowledge/{knowledge_id}/publish` | Publish or revise a knowledge reference using an expected version |
| `GET` | `/knowledge/{knowledge_id}` | Read an unexpired record if caller is owner or has a granted company-local reader role |
| `DELETE` | `/knowledge/{knowledge_id}` | Owner-only deletion with `company_id` and optional positive `expected_version` query parameters |
| `GET` | `/audit-export` | Export redacted audit snapshots for an exact company and explicit range within the last 90 days; keyset pagination supports `after_id` and `limit` (maximum 500) |
| `POST` | `/retention` | Preview or explicitly apply bounded audit/knowledge cleanup; requires `audit:retention`, exact company, and an idempotency key for apply |
| `POST` | `/evolution-proposals/{proposal_id}/evaluations` | Create fixed-case comparative evaluation evidence |
| `GET` | `/evolution-proposals/{proposal_id}/evaluations` | Read evaluation reports for a proposal |
| `POST` | `/evolution-proposals/{proposal_id}/release` | Submit a signed release command through the native Evolution runtime; state changes are persisted only after acknowledgement |
| `POST` | `/evolution-proposals/{proposal_id}/release/reconcile` | Look up and record an existing native acknowledgement; never resubmits a missing or uncertain command |
| `POST` | `/evolution-proposals/{proposal_id}/release/recover` | Operator recovery for an expired pending command, only after authoritative receiver `404`; checks command ownership and revalidates required approval |
| `GET` | `/operating-metrics?company_id=...` | Read company-scoped operating metrics with `control-plane:read` |
| `GET` | `/operating-metrics/prometheus?company_id=...` | Render company-scoped Prometheus text exposition; omit high-cardinality identifiers as labels |

The response to `GET /work-items` includes `status_transitions` alongside `work_items` and `total`.
Each of the eight source states maps to a sorted array of possible next states from the [work item lifecycle](../../shared/control_plane/domain/work_item.py).
For example, `cancelled` maps to an empty array.
The mapping describes the lifecycle across all pages.
The service still checks authorization, active executions and evidence when a command arrives.

The `block` and `reassign` commands return HTTP 409 with `execution_control_or_recovery_required`
while an execution is running or awaiting recovery. The status and assignment stay unchanged.
[Check the run before retrying](../runbooks/product-governance.md#check-a-previous-work-item-execution).

On `/run` and `/retry`, `agent_id` selects the executor for that attempt.
Omit it to use the assigned agent. Supply it to choose another executor or when no agent owner is assigned.
Success and failure both preserve the agent and user owners.
Use `/reassign` to change the assignment.

A manual `POST /agents/{agent_id}/wake` with a work item also preserves both owners.
After success, the work item waits in `blocked` for evidence review.
A confirmed failure sets `failed`. Cancellation sets `cancelled`.

Set the top-level JSON field `require_open_work_item` to `true` on `/run` or `/retry` to refuse a new execution after a failed close.
The service checks the work item under the company lock before requesting approval or reserving funds.
It returns HTTP 409 with `work_item_closed` and records a denial without launching the executor.
Omit the field or send `false` to allow a deliberate retry of failed work.
Both routes require a JSON boolean when you supply the field.
Completed and cancelled work always block new executions.
This condition does not change the execution input or the identity of a matching terminal replay.

Use the same `idempotency_key` to check a work item execution after losing a response.
Keep the actor and execution inputs unchanged.
For a matching terminal claim, `/run` and `/retry` preserve the current work item and its review history.
A successful replay returns the original run and output alongside the current work item.
New successful runs link their proof through `evidence_artifact_id` in completion event metadata.
Earlier records without this link return a null ID on replay.

| HTTP 409 detail | Meaning |
|---|---|
| `agent_not_runnable` | The selected agent cannot run in its current state. The request starts no run and leaves the work item unchanged. |
| `invalid_agent_status` | The stored role status is invalid. The request starts no run and leaves the work item unchanged. |
| `previous_attempt_failed` | The original execution failed. The response leaves any later result intact. |
| `idempotency_key_conflict` | The bound intent changed. A review can change the work metadata included in that intent. |
| `execution_recovery_required` | Recovery is pending or the recorded result cannot be read safely. |
| `work_item_owner_changed` | The agent or user owner changed between the initial read and the execution claim. Reload the work item before submitting a new request. |

For a new dispatch, the service checks both owners under the company lock.
This check also applies when the caller selects a different executor.
An owner conflict leaves the approval unused and creates no lease, reservation or run.
The [PostgreSQL cases](../../tests/control_plane/test_execution_governance.py) exercise reassignment during both run and retry requests.

The service rejects a new decision on completed, failed or cancelled work.
For otherwise valid evidence, `POST /work-items/{work_item_id}/accept` returns HTTP 409 with `work_item_closed`.
Evidence from a failed run on failed work still returns HTTP 400 with `acceptance_successful_evidence_required`.
An exact replay rechecks the evidence and returns the original receipt without another audit entry.

Send `expected_acceptance_id` to `POST /work-items/{work_item_id}/close` to bind the request to a specific acceptance.
Use the `acceptance.acceptance_id` returned by the successful review.
The value must contain 1 to 48 characters without whitespace.
An absent or null value preserves the existing close behavior.
Unknown fields and malformed IDs return HTTP 422.
Deploy the updated API before relying on this check. Earlier servers ignore the additional field.

The service compares the supplied ID with the current acceptance under the work item lock.
A replaced or missing acceptance returns HTTP 409 with `acceptance_changed`, including on replay.
The work item stays unchanged. The service records no closure.
Completion still requires valid evidence for the latest run.
The completion audit records the acceptance ID that authorized closure.

Each template export reads the company, goals, roles, and budgets from one database snapshot.
A concurrent change appears in full or stays outside that export.
Later requests can see a newer snapshot.

Template v1 exports contain up to 500 goals, 200 roles, and 500 portable budget
policies. Work-item-scoped budget policies are excluded before applying the
budget limit. If a company exceeds a limit, the export returns HTTP 422 with
`company_template_export_limit_exceeded` and omits the template payload.

For import, send the [v1 example](../examples/company-playbooks-v1.json) as `template`.
Set `permissions_reviewed` to `true` only after reviewing the exact draft.
The operator needs `template:import` and global `company:directory` access.
Import returns the new `company_id`. Export requires `control-plane:read` for that company.
HTTP 201 returns the new company, goal and role IDs. Requested permissions remain inactive.
An unreviewed draft or company name conflict returns HTTP 409.
Missing scope returns HTTP 403. Blank required fields and blank reference keys return HTTP 422.
The [operator procedure](../runbooks/product-governance.md#company-templates-and-knowledge) covers review and activation.

Send the reviewed knowledge version when deleting a reference.
If it changed, the owner receives HTTP 409 with `knowledge_version_conflict`.
The current version stays accessible under its existing grants. The conflict creates no tombstone.
Successful deletion records an immutable tombstone.
Legacy requests without `expected_version` still target the current record.

Creation endpoints validate that referenced company, goal, work item, and run
IDs belong to the same company context.

Goal creation trims the title and rejects a blank result.
A blank owner reference becomes absent. Tags keep their order and duplicates after the service removes blank entries.
When updating a company, a blank actor label defaults to `api`. The label grants no permissions.

Acceptance and completion require reviewable evidence for successful v1 HTTP and process results.
A nonblank summary, nonempty output object or nonblank artifact reference qualifies for review.
An empty result returns HTTP 400 with `recorded_run_is_not_business_output`.
Reviewers can reject an empty v1 result and clear a previous acceptance.
See [work review](../runbooks/product-governance.md#review-and-accept-work) for recovery.

The scheduler checks up to `limit` active roles per call (1–500, default 500).
Only the JSON boolean `true` opts a role in. Roles are ordered by agent ID
within the requested company. Send the previous `next_cursor` as `cursor`
on the next call. A null `next_cursor` ends the sweep. The worker starts the
following sweep at the beginning. `total` counts all checked roles on the
page, including skipped roles. The scheduler rechecks policy before dispatch.

For a due heartbeat awaiting review, the result reports `status: "failed"`
and `error: "execution_approval_required"`. Approve the scheduler's current
request through the approval endpoint. The scheduler reports
`execution_approval_owned_by_another_actor` when another actor owns the review.
It reports `heartbeat_occurrence_closed` when the same slot was rejected or expired.
A heartbeat paused for operator reconciliation reports `status: "skipped"`,
`skipped_reason: "execution_recovery_required"`, and the associated `run_id`.

The operator token is a separate server-owned identity mechanism from the
internal service key. Missing operator configuration fails closed in staging
and production. Clients MUST NOT send `actor_id` as an authorization claim;
the authenticated principal supplies actor identity. Knowledge access also
checks owner/role ACL after company scope authorization. Same-company access
alone does not grant knowledge reads. Audit export provides a 90-day query
window. Physical audit/knowledge retention is separately disabled by default.
`POST /retention` accepts `{company_id, batch_size, dry_run}` with `batch_size`
1–1,000 and `dry_run=true` by default. Apply requires the configured feature flag
and a 1–48-character `Idempotency-Key`; changed bodies conflict, identical bodies
return the original receipt. It preserves pending messages and pinned evidence;
compact dedupe receipts and knowledge tombstones remain permanently. It does not
erase source artifacts, WAL or backups.

The evolution service exposes its native release receiver independently under
`/api/v1/evolution`: `POST /skill-releases` accepts signed deployment and
transition commands, `GET /skill-release-commands/{command_id}` retrieves the
immutable command acknowledgement, `GET /skill-releases/{deployment_id}`
reads release state, and `GET /skill-configs/{skill_id}/versions/{version}`
reads a versioned skill configuration. Control Plane release/reconcile
endpoints call this receiver over HTTP; they do not access Evolution-owned
tables.

### Read costs across attempts

`GET /work-items/{work_item_id}/activity` returns the work item, activity entries and their page count in `total`.
The `limit` parameter applies to activity entries.
The `cost_summary` covers every run linked to this work item in this company, including failures and retries.

| Field | Meaning |
|---|---|
| `run_count` | All linked runs, including runs still in progress |
| `cost_usd` | Sum of the larger of each run's recorded cost and its deduplicated usage in USD |
| `estimated_run_count` | Runs flagged by JSON `true` in `cost_is_estimate` on the run or a matching usage row, or in `charged_ceiling` on a matching charge |
| `unmetered_run_count` | Runs with no positive reported cost and no matching usage row. A zero-cost usage row counts as evidence. |

Within each run, the highest charge for one execution ID counts once across budgets.
Only nonblank JSON strings identify executions. The comparison uses the original text.
Usage rows without an execution ID count separately, even with the same trace ID.
An execution ID cannot merge a charge with a separate usage record whose ID has the same text.
The total excludes reservations, charges without a matching run and costs on other work items.
Company metrics also include usage without a run. Their ceiling charge count excludes paid calls marked only with `cost_is_estimate`.
A run with several estimates counts once. A flagged run can also lack metering, so the two counts can overlap.
Some calls without a budget record only an amount. Zero flagged runs cannot establish that a provider measured every cost.

A failed $0.10 estimated attempt and a $0.02 measured retry give two runs, one estimate and $0.12 in recorded costs.
A zero total with unmetered runs leaves the final cost unknown.
All four fields share one database read. Activity entries can reflect an earlier read during a concurrent update.
Older servers omit `cost_summary`. Treat a missing summary as unknown.

### Retry a manual wakeup

Direct clients can send an `Idempotency-Key` header on `POST /agents/{agent_id}/wake`.
Use a fresh opaque value of 1 to 128 printable ASCII characters without spaces for each intended execution.
Keep personal data and secrets out of the key. An invalid value returns HTTP 422.
Upgrade all API replicas first and verify that the proxy forwards the header.
Older servers ignore it. Calls without the header start separate requests.

Keep the same company, key, operator, agent, work item, goal and input when you retry.
An omitted goal and a null goal are equivalent.
When you supply a goal or work item ID, use a nonempty ID without leading or trailing whitespace.
The service returns HTTP 422 `invalid_wakeup_link` for blank or padded IDs on keyed calls.
A trace ID helps locate the request. It does not deduplicate calls.
Keys belong to the company and the manual wakeup route.
The work item `/run` and `/retry` routes cannot consume a manual wakeup approval.

If you receive HTTP 403 `execution_approval_required`, inspect the pending `manual_wakeup` approval.
Check the parameters, owners, adapter, cost ceiling and expiry before you approve.
Resolve the review in the Control Plane. Generic sensitive actions cannot approve, reject or reuse it.
A retry that finds the same pending review leaves the linked work and its status unchanged.
After approval, repeat the original POST with the same header.
An unexpired pending or approved request reserves the key for that intent.
Using the key for a different request returns HTTP 409 `idempotency_key_conflict`.
If the approval expires or an operator rejects it before execution, a new attempt can request a new review.
A linked request whose owners cannot be recorded for review returns HTTP 409 `work_item_owner_unreviewable`.

Once the service claims the execution, the key identifies that attempt while its lease record exists.
Changing the request or the executor configuration can return HTTP 409 `idempotency_key_conflict`.
A matching retry can return the stored success or HTTP 409 `previous_attempt_failed`.
For `execution_in_progress`, check the existing run.
For `execution_recovery_required`, [reconcile the run](../runbooks/product-governance.md#check-a-previous-work-item-execution) before another attempt.
Do not switch keys to bypass a conflict or an uncertain result.

### Page through approval requests

Use `GET /approvals?status=pending&limit=200` to read the newest pending requests.
The default limit is 50. Each request accepts a limit from 1 to 200.
The response keeps the `approvals` array and adds `next_cursor`.
Pass that value as `cursor` with the same company and filters to read the next page.
Stop at `null`. Older servers omit the field and return only the first page.

The server orders requests by creation time, then approval ID, both descending.
It returns only rows strictly below the last pair on the previous page.
The ID breaks ties, so a fixed set of requests appears exactly once across a complete scan.
Each page reads current data. A decision can remove a request from the pending list.
The cursor still works after a decision. Restart from the first page to see new arrivals.

An unknown cursor or one outside the selected company or supplied `run_id`, `trace_id` or `work_item_id` returns HTTP 400 with `approval_cursor_invalid`.
An empty cursor, a cursor longer than 48 characters or one containing a null character returns HTTP 422.
Listing requests grants no permission to approve them.

### Approve a work item execution

New `/run` and `/retry` requests with a complete, unredacted owner snapshot set `metadata.execution_namespace` to `work_item_run`.
A keyed manual wakeup linked to work sets this field to `manual_wakeup`.
The `execution_work_owner` object records the agent and user owners at submission.
Either value can be null. The requested executor in `source_agent_id` can differ from the agent owner.

Use the existing `POST /approvals/{approval_id}/approve` request.
The service rechecks expiry after it acquires the locks.
If the request expired while waiting, the service returns HTTP 404 with `approval_expired` and leaves the request pending.
The service checks both owners under the same company lock that protects reassignment.
If the handoff commits first, approval returns HTTP 409 with `work_item_owner_changed`.
The service records `approval.review_denied` and leaves the approval pending. The operator can still reject it.
If approval commits first, the service checks the execution request again before dispatch.

The comparison uses owner values. It cannot detect a change that restores both original values before the check.
The owner check does not apply to earlier records without the marker, unkeyed manual wakeups, scheduled heartbeats or native plan reviews.

### Review a native OpenProject plan

`GET /approvals` includes the ordered plan in `metadata.native_wbs_review`
for new native work breakdown structure (WBS) requests.
Readers need `control-plane:read` for the company.
The [version 1 schema](../../shared/schemas/native_delivery.py) contains
the project, parent work package, stories, nested tasks, estimated hours and intent hash.

1. Verify the company, goal, work item and intake run.
2. Verify the project and parent work package.
3. Review each story, task and estimate in order.
4. Send `POST /approvals/{approval_id}/approve` with `reviewed_intent_hash` set to the plan's `intent_hash`.

The authenticated operator needs `approval:resolve`.
The development fallback cannot confirm a native plan.
The approval must reference a successful Requirement Manager intake for the same company, goal and work item.
The Control Plane verifies the intake receipt and matches the approval trace to the intake trace.
A missing or mismatched confirmation returns HTTP 409 with `native_wbs_review_mismatch`.
An invalid intake or expired native plan returns the same conflict. Native plans usually have no deadline.
The request remains pending. The denial audit omits the submitted value.
Rejection uses the existing reject endpoint without a digest.

Approval alone creates no OpenProject children.
The [separate delivery command](../runbooks/native-executor.md#review-a-native-requirement-manager-intake)
requires `work:execute` and reserves the delivery budget.
PJM compares the confirmed plan with its stored write operations before release.
Older requests without the version marker retain their original review path.

### Active budget policies

Each company can have one active policy per scope, scope ID and period.
Company scope has no scope ID. Paused policies can share a scope and period.
Concurrent creates and activations use the same check.
If the first writer commits, a conflicting request receives HTTP 409 with `active_budget_policy_exists`.
If the first writer rolls back, the waiting request checks the available scope again.
Only creation can initialize a missing company.
A patch outside the selected company receives HTTP 404 with `budget_policy_not_found`.

At PostgreSQL `READ COMMITTED`, each policy writer locks the company before reading the policy.
A later statement sees committed changes, even when the session already loaded the policy.
The lock covers the policy and its audit through commit or rollback.
Execution claims also refresh the locked policy before checking its limit.

Upgrade all writers before relying on this ordering.
Review existing duplicates with the budget owner.
Direct database writes and older replicas can bypass the check.
The upgrade preserves historical policies and charges.

### Scheduled HTTP wakeup review

The scheduler marks required HTTP `wakeup` reviews with `metadata.heartbeat_review_version` equal to `1`.
Read the pending request through `GET /approvals` for the selected company.
Review the company, source agent, adapter, action, cost ceiling and expiry.
`metadata.reviewed_parameters` contains the trigger, UTC start and interval in seconds.
`metadata.cost_ceiling_usd` is a string with six decimal places.

Use a configured operator with `approval:resolve` for the company.
After confirmation, send the displayed request's `metadata.execution_intent_hash` as `reviewed_intent_hash` to `POST /approvals/{approval_id}/approve`.
The server records the authenticated operator and confirmed hash. The development fallback cannot confirm this review.
Missing or mismatched confirmation on a pending versioned review returns HTTP 409 with `heartbeat_review_mismatch`.
The same response applies to older scheduled HTTP requests without an action marker.
Only the requesting scheduler can replace those requests on its next poll.
Expired scheduled requests return HTTP 404 with `approval_expired`.
Both review cards interpret timestamps without offsets as UTC.
At expiry, the cards clear consent and disable approval. Rejection remains available.
New scheduled HTTP requests for other actions carry `metadata.heartbeat_custom_action` equal to `true`.
They retain the ordinary approval flow without exposing the configured action.
The denial audit records the reason without the submitted value.
Read the current request again before retrying.
Rejection and unrelated decisions require no hash.

Scheduler approvals cannot authorize an evolution proposal.
Linking one through a proposal command returns HTTP 400 with `approval_not_found`.
An earlier link cannot authorize canary or active rollout.
The [approval tests](../../tests/control_plane/test_api.py) check direct resolution and event replay.

### Evaluation evidence

An evaluation result cannot set both `accepted` and `policy_denied` to true.
The evaluation endpoint returns HTTP 422 for a contradiction in either batch.
The operator form checks this rule before submitting the request.

Each result includes all attempt costs, including failed attempts, denials and retries.
Version 1 parses numbers as floats. The evaluator uses each parsed value's shortest round-trip decimal representation for cost and quality comparisons.
It cannot recover digits lost during parsing.
The evaluator compares totals and means before rounding the displayed metrics.
For example, costs of 0.1 and 0.2 exactly meet a budget of 0.3.
A positive overrun can fail a gate even when the displayed total equals the limit.
The endpoint returns HTTP 422 before storage if a batch total cannot fit in a finite float.

Canary and promotion require both an eligible stored report and a successful comparison under its original policy.
The service checks both batches before dispatch, including retries.
Invalid evidence returns HTTP 403 with `evaluation_release_gates_failed`.
After the frozen configuration matches, this check precedes deployment state validation.
Review the [release recovery procedure](../runbooks/product-governance.md#evolution-and-audit-evidence) before replacing a pending command.

### Governed skill execution

The optional task-time selection endpoints use the same `/api/v1/evolution`
prefix and require `X-Internal-Key`:

| Method | Path | Contract |
|--------|------|----------|
| `POST` | `/skill-executions/resolve` | Accepts frozen `company_id`, `agent_id`, `skill_id`, and task `trace_id`; returns the selected release configuration with deployment/experiment IDs, version, SHA-256 configuration hash, expiry, and HMAC signature. Returns `404` when there is no governed active/canary selection. |
| `POST` | `/skill-executions/results` | Accepts a frozen selection plus bounded score and success result; verifies selection signature/hash and records task-local evidence against the selected version. |

The feature is opt-in through `EVOLUTION_SKILL_EXECUTION_ENABLED`, default
`false`. During a traced agent task, the LLM gateway maps its requested skill
as `agent_id:task_type.replace("_", "-")`. It resolves the frozen prompt,
target model and supported parameters before budget estimation/reservation and
before calling a provider. When a governed selection is returned, model
fallback is disabled for that call so observations remain attributable to the
selected version. An unrouted task continues without a governed selection and
does not produce a live canary score.

Implementation boundaries: [`skill_execution_contract.py`](../../shared/evolution/skill_execution_contract.py),
[`skill_execution_routes.py`](../../shared/capabilities/evolution/app/skill_execution_routes.py),
[`skill_execution_store.py`](../../shared/evolution/db/skill_execution_store.py), and
[`llm_gateway.py`](../../shared/infra/llm_gateway.py).

Release reconciliation only accepts an existing receiver acknowledgement; it
does not resubmit a missing or uncertain command. The explicit `/release/recover`
path can replace a command only after it has expired and the native receiver
definitively returns `404`. A receiver acknowledgement is recorded instead of
replaced when lookup finds the prior command. Transport errors, server errors,
or other unknown outcomes do not authorize resubmission. Recovery compares the
persisted command ID and payload hash under owner locks, and rechecks the
snapshot-bound approval required for non-shadow actions.
The Control Plane implementation is in
[`evolution_releases.py`](../../shared/control_plane/api_routes/evolution_releases.py)
and [`evolution_deployment_store.py`](../../shared/control_plane/evolution_deployment_store.py).

Budget policy endpoints enforce one active policy per
`company_id + scope + scope_id + period`. Company-scoped policies must not set
`scope_id`; goal, agent, and work-item scoped policies must set it. Supported
policy statuses are `active`, `paused`, and `archived`.

The WebUI compatibility surface also exposes
`GET /api/v1/agents/{agent_id}/prompt-config` and
`PUT /api/v1/agents/{agent_id}/prompt-config` with the same response shape for
catalog-managed runtime agents such as `requirement-manager`, `pjm-agent`, and
`dev-agent`.

`AgentRole` create/list/read payloads include the event-boundary contract:
`subscribed_events` and `published_events`. These fields document how an agent
participates in EventBus communication without importing another agent's
internal implementation.

`AgentRole.status` accepts `active`, `paused`, `disabled`, `inactive`,
`retired`, and `terminated`. Only `active` roles are runnable by wakeup and
heartbeat execution; `retired` and `terminated` are terminal lifecycle states.

In the agent create and edit forms, advanced execution policy settings include
opt-in recurring runs. `adapter_config.heartbeat_enabled` enables the schedule
when set to `true`. `adapter_config.heartbeat_interval_seconds` sets the minimum
spacing between runs, with a default of 300 seconds and a minimum of 60 seconds.
Recurring runs follow the role's permissions, budget, and approval policy.
`escalation_policy.approval_required: true` requires human approval for all
executions by the role, including recurring runs.

The role editor submits `expected_updated_at` from the definition it opened. If
the role changed, the API returns `409 agent_role_changed`. Reload the current
definition before applying the intended edits. Clients can omit
`expected_updated_at` to use an unconditional update. The status endpoint
controls lifecycle transitions separately and also returns
`409 agent_role_changed` if the role changes during a transition request.
Forbidden lifecycle transitions return `400 invalid_agent_status_transition`.

`agent_kind` accepts `organization_role`, `business_runtime_agent`,
`capability_module`, `integration_gateway`, and `system_worker`. Business
runtime agents include Chat, Requirement Manager, PJM, QA,
and Dev. Capability modules are support boundaries such as sync, analysis, and
evolution.

Updating a role requires `agent:write` for the company in the definition or its configured default.
New roles can use direct interaction only for `organization_role` or `integration_gateway`.
The [runtime catalog](../../shared/control_plane/agent_catalog.py) registers `chat-agent` as a business runtime with direct interaction.
A PUT can preserve that pair when the same company already stores it for Chat.
Selecting the Chat role label alone does not grant direct interaction.
If the stored kind or interaction mode differs, the API rejects a request to adopt that pair.
It returns HTTP 422 with `invalid_agent_role_contract` and sets `X-Error-Code` to `control_plane.invalid_agent_role_contract`.
Send the current `updated_at` as `expected_updated_at` to detect competing updates.
Reload the definition after a 409 response.

### Budget hold recovery

A call hold reserves a model or tool estimate. The [recovery procedure](../runbooks/product-governance.md#recover-an-open-call-hold) covers operator evidence and rollout.
`GET /budgets/holds` requires `control-plane:read` for the selected company.
It returns `items` ordered by creation time and attempt ID, oldest first.
`limit` defaults to 50 and accepts 1 through 100. Only open holds appear.
Each full page returns the last attempt ID as `next_cursor`. A shorter page returns `null`.
Pass the value as `cursor` to continue after that entry, even after settlement.
An unknown cursor or one from another company returns HTTP 400 with `budget_hold_cursor_invalid`.
Restart from the first page to find new holds created during a scan.

`POST /budgets/holds/{attempt_id}/reconcile` requires an identified operator with `budget:write`.
Reservation IDs use 1 to 64 ASCII letters, digits or characters from `-._~`.
A single dot or double dot cannot identify a reservation.
The matched route determines the required permission. Words inside the attempt ID do not change it.
The development board fallback cannot reconcile a hold.
The following synthetic request records a verified charge.

```json
{
  "company_id": "cmp_example",
  "action": "charge",
  "cost_usd": 0.125,
  "input_tokens": 64,
  "output_tokens": 32,
  "dispatcher_stopped": true,
  "reason": "Matched the final invoice",
  "evidence_ref": "receipt-42"
}
```

A charge requires a nonnegative JSON amount that round-trips through the ledger.
Send an explicit zero for a verified zero charge. Optional token counts default to zero.
A release must omit the amount and both counts.
The [OpenAPI definition](../api/openapi/control-plane-v1.json) describes these actions as separate alternatives.
Both decisions require a nonblank reason and evidence reference. Set `dispatcher_stopped` to the literal `true`.
The response includes `attempt_id`, `state` and `usage_id`. A release has no usage ID.
An exact replay returns the same receipt. Changed settlement facts or a different actor return HTTP 409.
Unknown attempts within the authorized company return HTTP 404. Invalid decisions and duplicate JSON fields return HTTP 422.

## Requirement Manager API

Use the `/api/v1` prefix.

The compatibility route redirects unmatched legacy `/api` paths with HTTP 307.
The [OpenAPI snapshot](../api/openapi/requirement-manager-v1.json) lists the `Location` header. The redirect has no JSON body.
It preserves the method and query string for `GET`, `POST`, `PUT`, `DELETE`, and `PATCH`.
For example, `/api/requirements` redirects to `/api/v1/requirements`.
The request path determines the destination. A request to `/api?path=x` redirects to `/api/v1?path=x`.
An encoded question mark or number sign in an identifier stays in the path.
An unknown path under `/api/v1` returns HTTP 404.
Unsupported methods on existing routes return HTTP 405 with an `Allow` header.

| Method | Path | Purpose |
|--------|------|---------|
| `POST` | `/ingest/upload` | Ingest uploaded meeting content |
| `POST` | `/ingest/feishu` | Ingest a Feishu meeting payload |
| `GET` | `/requirements` | List requirements |
| `GET` | `/requirements/{requirement_id}` | Read one requirement |
| `PUT` | `/requirements/{requirement_id}` | Update requirement fields |
| `DELETE` | `/requirements/{requirement_id}` | Delete a requirement and related vector data |
| `GET` | `/requirements/search` | Semantic requirement search |
| `GET` | `/requirements/{requirement_id}/similar` | Find similar requirements |
| `POST` | `/requirements/check-conflict` | Classify new/update/conflict/duplicate relation |
| `PUT` | `/requirements/{requirement_id}/confirm` | Confirm a requirement |
| `PUT` | `/requirements/{requirement_id}/reject` | Reject a requirement |
| `POST` | `/requirements/batch/confirm` | Confirm multiple requirements |
| `POST` | `/requirements/batch/reject` | Reject multiple requirements |
| `POST` | `/requirements/{requirement_id}/analyze` | Analyze an existing requirement |
| `POST` | `/requirements/analyze-text` | Analyze raw requirement text |
| `GET` | `/requirements/{requirement_id}/history` | Read change history |
| `GET` | `/requirements/{requirement_id}/diff` | Compare change-history points |
| `GET` | `/requirements/{requirement_id}/context` | Read related context |
| `POST` | `/questions/{question_id}/answer` | Answer an open question |
| `GET` | `/questions/open` | List open questions |
| `GET` | `/meetings` | List ingested meetings |
| `GET` | `/stats` | Basic requirement statistics |
| `GET` | `/stats/enhanced` | Extended statistics and trend data |
| `GET` | `/export/prd` | Export PRD JSON payload |
| `GET` | `/export/prd/download` | Download generated PRD |
| `GET` | `/export/questions` | Export questions; `status=open`, `answered`, or `all` |
| `GET` | `/export/questions/download` | Download questions; `status=open`, `answered`, or `all` |
| `GET` | `/messages/search` | Search message/session content |
| `GET` | `/messages/session/{session_id}` | Read a message session |
| `GET` | `/admin/llm-usage` | LLM usage summary |
| `GET` | `/admin/circuit-breaker` | LLM circuit breaker state |
| `POST` | `/admin/circuit-breaker/reset` | Reset LLM circuit breaker |
| `GET` | `/agents` | List agent runtime summaries |
| `GET` | `/agents/{agent_id}/status` | Read one agent runtime summary |

### Agent runtime status

The list reads up to 200 runs and 500 work items for the company.
The detail view applies those limits to one agent. The two views can therefore cover different histories.
Both report `running` if any loaded run is pending or running, even after a newer run finishes.
Otherwise, a failed or timed-out latest run or any failed work item takes precedence over a stopped role.
The list applies the status filter after loading the requested roles.
The [route tests](../../tests/unit/test_webui_compat_api.py) check both views and the running filter.

### Meeting intake outcomes

The upload source accepts 32 characters. The Feishu meeting ID accepts 64.
Both the upload title and the Feishu topic accept 256.
Longer fields return HTTP 422 before extraction.
The same check rejects embedded null characters in submitted text, source identifiers and participant names.

An explicit empty requirements list can produce HTTP 200 with zero requirements.
An unavailable extractor or unusable response returns HTTP 500 with code `internal.error`.
The synchronous `/agent/request` ingest action returns `status: error` with
`requirement_extraction_failed` or `invalid_meeting_metadata` for these failures.

Repeat a Feishu submission with its original nonblank meeting ID.
The response identifies the stored meeting and reports zero new requirements and questions.
General uploads have no replay key.
See [intake recovery](../runbooks/product-governance.md#recover-requirement-intake) before retrying an ambiguous response.

## Project Management Capability API

| Method | Path | Purpose |
|--------|------|---------|
| `GET` | `/api/v1/pm/config` | Read project-management config |
| `POST` | `/api/v1/pm/config/refresh` | Refresh config from OpenProject |
| `GET` | `/api/v1/pm/alerts` | List current alerts |
| `POST` | `/api/v1/pm/report/daily` | Trigger daily report generation |
| `POST` | `/api/v1/pm/report/weekly` | Trigger weekly report generation |
| `POST` | `/api/v1/pm/decompose/{wp_id}/retry` | Requeue a pre-write failure or rejection, renew an eligible old review, or reconcile an approved write |
| `GET` | `/api/v1/pm/decompose/{wp_id}` | Read decomposition status |
| `POST` | `/api/v1/pm/decompose/{wp_id}/approve` | Approve the reviewed proposal with `operator` and `proposal_id` |
| `POST` | `/api/v1/pm/decompose/{wp_id}/reject` | Reject the proposal with `operator` and `proposal_id`. An optional `reason` records the rationale. |

Decomposition status responses use these workflow states:

| Status | Meaning |
|--------|---------|
| `pending` | Decomposition is waiting for human approval before OpenProject writes |
| `writing` | PJM has approval and resolves the remaining OpenProject writes |
| `approved` | PJM confirmed the children and committed the Dev handoff |
| `rejected` | Human rejected the proposed decomposition |
| `failed` | Decomposition generation failed before approval |
| `write_failed` | PJM cannot verify an approved write or its parent |

### Review a PJM proposal

These decisions apply to non-native work. Native delivery requires the separate Control Plane release.
Send the service credentials in `X-API-Key` and `X-Internal-Key`.
Read the current plan with `GET /api/v1/pm/decompose/{wp_id}`.
Send the exact `decompose_result.proposal_id` with the human operator ID after review.
Each new review has a different ID, even when the work package and plan text match.
The server rejects a missing or stale ID on a pending proposal with HTTP 403.

An HTTP 200 response can contain `success=false`.
Check `success`, `action` and `wp_id` before reporting completion.
The counts include only confirmed stories and tasks.
Read the saved status after a timeout or an uncertain result.

| State before `POST /api/v1/pm/decompose/{wp_id}/retry` | Result |
|---|---|
| `failed` or `rejected` before writing | `retrying` reserves a retry and queues a new decomposition in one transaction. |
| Old `pending` without a proposal ID | With verifiable ownership, PJM issues a fresh proposal for review. No write occurs. |
| `writing` or `write_failed` with saved progress | PJM rechecks the approval and receipts. Only a complete handoff returns `success=true`. |
| Old write without progress, current pending review, or completed work | PJM refuses to replace the plan. |

PJM checks the complete retry payload against the consumer's configured input limits before reserving an event.
An oversized description returns HTTP 400. The previous decision and outbox remain unchanged.
Correct the OpenProject description before requesting another retry.

Read `decompose_result.retry_event_id` on the status route to identify a pending retry.
The status remains `failed` or `rejected` during planning. Another retry returns HTTP 400 on the PM route.
The status route hides the draft until PJM publishes the replacement for review.
The retry binds the company, OpenProject endpoint, child types and approval requirement before the first delivery.
The status response omits this private binding and any earlier closed approval ID.
An orphaned draft or conflicting ownership blocks a new retry before PJM reads OpenProject.
The event ID grants no approval. A new plan requires a new decision.
Ordinary `sync.task-needs-decompose` delivery preserves rejections, reservations, pending reviews, outstanding writes and approved records.
It also preserves a failure when PJM found a closed approval during recovery. Use an explicit retry after reconciliation.
See [exhausted retry recovery](../runbooks/product-governance.md#recover-an-exhausted-pjm-retry) if broker delivery stops.
Follow the [recovery procedure](../runbooks/product-governance.md#recover-an-approved-pjm-write) before any manual repair.

## Chat Agent and User Interaction Gateway API

| Method | Path | Purpose |
|--------|------|---------|
| `POST` | `/api/v1/chat-agent/requests` | Execute an internal normalized chat-agent request through the service boundary |
| `GET` | `/api/v1/chat-agent/conversation/{user_id}` | Read conversation history through the chat-agent boundary |
| `GET` | `/api/daily-progress` | List daily progress records through the chat-agent boundary |
| `POST` | `/api/bitable/confirm` | Confirm a proposed Bitable update through the chat-agent boundary |
| `POST` | `/api/bitable/reject` | Reject a proposed Bitable update or creation |
| `POST` | `/api/bitable/create` | Confirm a proposed Bitable create through the chat-agent boundary |
| `POST` | `/webhook/feishu`, `/api/feishu/webhook` | Receive Feishu callbacks at the Rust gateway |

The Rust gateway sends only signed private user text to the Chat Agent after checking for requirement commands.
The gateway removes leading Feishu mention tokens from private chat text.
It excludes slash commands and recognized requirement commands from the normalized text sent to the model.
Stripping a mention cannot activate a command.
The gateway requires a nonempty user ID, chat ID and message ID without surrounding whitespace.
It rejects the reserved values `anonymous` and `unknown` regardless of letter case.
The [private reply](../runbooks/product-governance.md#verify-private-feishu-replies) goes to the verified user's `open_id`.
An acknowledgement with `code: 0` does not confirm delivery.

Use the `chat_user_assistant` action for a gateway message.
Supply `message`, `user_id`, `chat_id` and `chat_type` from the verified event.
An empty or whitespace-padded user or chat ID produces an empty reply without a model call.
The same rule applies to `anonymous` and `unknown` in any letter case.
Only `chat_type=p2p` allows the sender's daily progress in the model context.
The [assistant](../../agents/chat_agent/README.md#gateway-assistant) cannot run tools or read stored conversations.
Never forward an external action name to this internal endpoint.

### Feishu commands and reviewers

The Rust gateway requires a user sender and a valid `open_id` for matched
commands, including `/list`. Both card formats require the operator's
`open_id` for actions and pagination. The gateway rejects blank and
whitespace-padded IDs. It also rejects `anonymous` and `unknown` in any case.

Requirement Manager accepts the operator ID from the signed card envelope.
Its Python handler rejects conflicting nested and legacy IDs. Single, list
and batch decisions now pass the exact ID to the requirement workflow.
Displayed names can change without changing reviewer identity.

The direct Python bot requires a user sender with a valid nested
`sender.sender_id.open_id` before listing, exporting or extracting requirements.
Confirmation logs use `confirmed_by_hash`. The workflow still records the exact ID.
The Rust gateway hides backend details on failed confirmation and rejection cards.
Check the requirement state before retrying an uncertain decision.

Python batch cards count each result returned by Requirement Manager.
The toast indicates success when every item succeeds, information for mixed
results and an error when every item fails. The card reports both counts.
Individual errors stay out of the card. The bot omits backend details from
list, export and extraction failure replies.

PRD generation omits the reviewer field from the model input. The
requirement keeps its confirmation time and reviewer for audit purposes.
Review the underlying text for personal data before export.

### Bitable card decisions

The gateway verifies Feishu callbacks before forwarding decisions to the Chat Agent.
Configure `X-API-Key` and `X-Internal-Key` on this private service boundary.
Each decision requires the card's `action_id` and the operator's `user_id`.
The reject route also requires `action_type` with value `create` or `update`.
The compatibility proxy passes the same proposal ID through both decisions.

The proposal binds the original user, operation, effective table, record for updates and approved field values.
The agent omits top-level null fields before review. It rejects nested null values and empty changes.
Callback fields and target IDs cannot override those values.
An unmatched or expired decision cannot write a record.
Inspect the returned card before reporting success.
Follow the [recovery procedure](../runbooks/product-governance.md#recover-a-bitable-decision) if the result is uncertain.

### Optional Python callback

The [Python gateway](../../services/gateways/user_interaction/README.md#optional-python-callback) exposes `POST /webhook/feishu`.
Signature verification covers the original request body.
Supply `X-Lark-Request-Timestamp`, `X-Lark-Request-Nonce` and `X-Lark-Signature`.
Missing or invalid signatures return HTTP 403 before parsing.
Malformed JSON and invalid challenges return HTTP 400.
Disabling verification permits development challenges and disables message dispatch.

Only signed private human text can start a `chat_user_assistant` request.
The Python route ignores encrypted envelopes. It does not decrypt event payloads.
HTTP 200 with `{"code":0}` acknowledges the callback, including duplicates and ignored messages.
HTTP 503 indicates unavailable claim storage or exhausted capacity.
Check [delivery status](../runbooks/product-governance.md#operate-the-python-feishu-callback) separately.

## OpenProject sync results

`POST /api/v1/sync/openproject/trigger` reads every page visible to the configured OpenProject user before it writes Bitable records.
Sync keeps the original query scope and requests a stable sort.
OpenProject uses one-based page numbers and reports the total collection size. [OpenProject work packages](https://www.openproject.org/docs/api/endpoints/work-packages/)

| HTTP | Status | Operator result |
|---|---|---|
| 200 | `success` | All selected records completed. An empty collection has a count of zero. |
| 200 | `partial_failure` | Some records completed. The response includes the committed count and row diagnostics. |
| 502 | `failed` | The source read failed or every selected record failed. |
| 200 | `skipped` | Another sync holds the lock. |

`total_processed` counts completed projections. A provider can accept a write before the local mapping commits.
`GET /api/v1/sync/mappings?pending_create=true` lists work packages whose mapping lacks a Bitable record ID.
The default query omits new reservations and preserves the existing view of legacy mappings.
See [projection recovery](../runbooks/product-governance.md#recover-an-openproject-projection).

## Analysis, Sync, Quality, Development, and Evolution APIs

| Module | Method | Path | Purpose |
|--------|--------|------|---------|
| Analysis | `POST` | `/api/v1/analysis/daily` | Generate daily report |
| Analysis | `POST` | `/api/v1/analysis/weekly` | Generate weekly report |
| Analysis | `GET` | `/api/v1/analysis/risks` | Check project risks |
| Sync | `POST` | `/api/v1/sync/trigger` | Trigger compatibility full synchronization |
| Sync | `POST` | `/api/v1/sync/openproject/trigger` | Trigger OpenProject-to-Bitable projection sync |
| Sync | `POST` | `/api/v1/sync/feishu-bitable/trigger` | Trigger Feishu Bitable-to-OpenProject progress sync |
| Sync | `GET` | `/api/v1/sync/status` | Read sync status |
| Sync | `GET` | `/api/v1/sync/mappings` | List sync mappings |
| QA | `POST` | `/api/v1/qa/run` | Start QA acceptance |
| QA | `GET` | `/api/v1/qa/runs/{run_id}` | Read one QA run |
| QA | `GET` | `/api/v1/qa/runs` | List QA runs |
| QA | `GET` | `/api/v1/qa/stats` | Read QA acceptance statistics |
| Development | `GET` | `/api/v1/dev/tasks` | List development tasks |
| Development | `GET` | `/api/v1/dev/tasks/failed` | List failed tasks |
| Development | `GET` | `/api/v1/dev/tasks/{wp_id}` | Read task detail |
| Development | `POST` | `/api/v1/dev/tasks/{task_id}/retry` | Retry task |
| Development | `POST` | `/api/v1/dev/tasks/{task_id}/cancel` | Cancel task |
| Development | `POST` | `/api/v1/dev/tasks/{task_id}/approve` | Approve task; body may include `operator` and `approval_id` for control-plane approval evidence |
| Evolution | `POST` | `/analyze` | Trigger global evolution analysis |

The Dev runtime accepts these internal-key actions at `POST /agent/request`:

| Action | Required input | Result |
|--------|----------------|--------|
| `get_task_status` | `wp_id` | Task ID, task status, and the stored `qa_handoff` when available |
| `refresh_qa_handoff` | `task_id`, `expected_qa_trigger_event_id` | `qa_requested` with the new trigger, `not_staged`, or `qa_handoff_trigger_conflict` |

The accepted result includes the QA run ID, verdict, and source evidence.
The source evidence includes the project, IID, head SHA, trigger, runtime
package, checked file count, report digest, manifest digest, and scope.
Supply the current trigger as `expected_qa_trigger_event_id`. Use `null`
before the first handoff. A stale trigger returns `qa_handoff_trigger_conflict`.
Dev checks the current MR before it stages a new trigger.

The optional `qa_handoff.recovery_reason` is one of these values.

| Reason | Meaning |
|--------|---------|
| `qa_source_unavailable` | QA reported a temporary source failure. |
| `gitlab_mr_unavailable` | The GitLab verifier, MR, or head is temporarily unavailable. |
| `gitlab_mr_invalid` | Dev could not verify the MR identity or revision. |
| `gitlab_head_changed` | GitLab reported a different head for the verified MR. |

Refresh can stage an available or changed head. It can also stage the same
head for either temporary failure after Dev verifies the live MR.
The optional `supersede_reason` accepts 1–240 printable characters after trimming.
Use it with the exact current trigger after legacy QA consumes a request without a verified receipt.
Supersession requires a waiting handoff, matching task and runtime, and a verified unchanged head.
Dev returns `qa_handoff_invalid_supersede_reason` for an invalid reason.
The new handoff's `supersession` records the prior trigger and reason.
A task with no stored GitLab project requires operator review.
See the [Dev QA rollout procedure](../runbooks/roadmap-delivery-retention.md#dev-qa-correlation-rollout).

## Gateway and Integration APIs

| Surface | Method | Path | Purpose |
|---------|--------|------|---------|
| Rust Gateway | `GET` | `/health` | Gateway liveness |
| Rust Gateway | `GET` | `/ready` | Gateway readiness |
| Feishu integration | `POST` | `/api/feishu/webhook` | Shared Feishu webhook route |
| Feishu integration | `GET` | `/api/feishu/health` | Feishu integration health |
| WeCom integration | `GET` | `/api/wecom/webhook` | WeCom verification |
| WeCom integration | `POST` | `/api/wecom/webhook` | WeCom event callback |
| WeCom integration | `GET` | `/api/wecom/health` | WeCom integration health |
| Channel Gateway | `GET` | `/health` | Public liveness |
| Channel Gateway | `GET` | `/health/adapters` | Internal-key adapter health |
| Channel Gateway | `GET` | `/api/admin/adapters` | Internal-key adapter inventory |
| Channel Gateway | `GET` | `/api/admin/adapters/{channel_id}` | Internal-key adapter detail |

## DSAR Endpoints

Mounted by shared API helpers when enabled:

| Method | Path | Purpose |
|--------|------|---------|
| `POST` | `/api/dsar/export` | Export user data |
| `POST` | `/api/dsar/delete` | Dry-run user data deletion; `confirm=true` requires an approved `approval_id` |

DSAR routes require internal authentication and must be audited. Confirmed
deletion is a legal/privacy-sensitive destructive action and must carry a
control-plane approval id when approval enforcement is enabled.

## A2A and MCP Protocol Routes

Wisdoverse Cell includes shared protocol route helpers:

- A2A server routes under the configured A2A prefix, including agent-card,
  task, send, and stream endpoints.
- MCP server routes under the configured MCP prefix, including initialize,
  tools, resources, prompts, and call endpoints.

These protocol routes are optional per service and should be documented in the
owning deployment manifest when enabled.

## AgentClient Pattern

Use typed clients from `shared.infra.agent_client` for synchronous inter-agent
calls. Do not import another deployable agent's Python module directly.
Configure `PJM_AGENT_URL` for the deployment. The PJM client sends the API key only to that configured service.

```python
from shared.infra.agent_client import PMAgentClient

client = PMAgentClient()

async def submit_review(wp_id: int, operator: str, reviewed_proposal_id: str) -> bool:
    result = await client.approve_decomposition(
        wp_id=wp_id, operator=operator, proposal_id=reviewed_proposal_id
    )
    return (
        isinstance(result, dict)
        and result.get("success") is True
        and result.get("action") == "approve"
        and type(result.get("wp_id")) is int
        and result["wp_id"] == wp_id
    )
```

For asynchronous collaboration, publish an EventBus event and include `trace_id`
when one already exists.

`POST /agent/request` accepts `X-Trace-ID`; the shared runtime copies it into
the request payload when the JSON body does not already contain `trace_id`.
