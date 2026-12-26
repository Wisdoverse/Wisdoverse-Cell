# Reviewed delivery and physical retention

Last updated: 2026-10-01

These contracts complete additional engineering paths. Synthetic local and CI
checks do not establish external platform delivery, observed recurring work,
live model improvement, production erasure or R0 staging acceptance.

## Reviewed requirement delivery

Keep `DELIVERY_HANDOFF_ENABLED=false` until the configured company, operator
grants, Control Plane URL and internal service key have been reviewed in the
target environment. `DELIVERY_CONTEXT_BASE_URL` points to the independently
deployed Control Plane origin. No direct Control Plane table access is used.
The HTTP verifier forwards the operator token and server-configured
`X-Internal-Key`, has a 10-second timeout per GET, disables redirects and makes
one attempt per resource. Unavailability fails closed with a redacted error.

1. Confirm the requirement through its existing lifecycle. Read
   `GET /api/v1/requirements/{id}/delivery-review` with company-scoped
   `work:execute`. Review the returned content and retain its hash.
2. Select an existing OpenProject project/work-package and a company-local
   Control Plane Goal/WorkItem. Verify external identifiers on the platform;
   the mapping API verifies the Control Plane links only. Record a review reason.
3. Submit the version 1.0 mapping using
   `Idempotency-Key: requirement-delivery:{id}` and a bounded `X-Trace-ID`.
   Save the immutable queued receipt. A changed snapshot or mapping is a conflict;
   another requirement cannot reuse that company/project/work-package tuple.
4. Observe the RM outbox dispatcher and PJM decomposition. PJM approval remains
   required. Follow the trace through Dev's workflow log, QA acceptance and final
   task events; inspect artifacts and explicitly accept the business outcome.

Rollback disables the handoff flag and stops new submissions. It does not cancel
already-committed outbox messages or downstream work. Reconcile those through
their owning runtime and normal approval/cancellation procedures; do not delete
the receipt or replay an uncertain external action. Monitor dispatcher failures,
decomposition failures and HTTP context-verification errors using the existing
runtime logs/readiness and tracing. Logs omit tokens and reviewed content.

## Dev QA correlation rollout

Pause new Dev intake during the rollout. Stop all legacy QA consumers of
`qa.run-requested` before starting receipt-aware Dev. Stop their outbox dispatchers.
Dev reconciliation can stage QA requests for existing work while intake is paused.
Stop any legacy Dev callback consumer that accepts verdicts by IID. Record the
Dev task, Forge workflow, GitLab MR, and latest QA run for each affected work package.
Confirm each Forge workflow and MR state at the provider before resuming work.

1. Confirm that the legacy QA consumers have stopped. Apply the shared Alembic migration `20261001_dev_qa_handoff`.
2. Deploy the receipt-aware Dev consumer from the combined Dev and QA release.
   Confirm that legacy callbacks leave the task awaiting QA.
3. Deploy the verified-source QA producer from the same release. Confirm the
   QA outbox emits evidence for the same project, IID, head, and Dev trigger.
4. Verify one approved delivery through the GitLab read, QA run, and Dev status.
   Confirm the stored evidence after a Dev restart. Resume intake after the operator accepts the result.

This release builds on broker redelivery (#476), atomic Dev outcomes (#477),
the operator ingress route (#475), and the shared outbox lifecycle (#483). The
[broker acceptance test](../../tests/integration/test_dev_qa_delivery.py) uses
PostgreSQL 18, Redis Streams, and synthetic GitLab data served on loopback.
It checks restart, same-head recovery, verified receipts, and replay.
Requirement Manager → PJM → Dev → QA delivery via the operator workbench remains open.
Live provider delivery and M1 acceptance also remain open.

A Dev consumer that runs before its database initializes leaves valid QA callbacks
pending for redelivery. A database-free process can inspect QA reports through the QA API.
Run the Dev delivery consumer only with its task database configured.
When Dev has storage and its GitLab verifier is unavailable, a locally matched callback
records `gitlab_mr_unavailable`. Restore the verifier before refreshing that handoff.

After the migration, use the Dev owner's read-only database access to inventory old tasks.
Use the Dev API to change individual tasks.

```sql
BEGIN READ ONLY;
SELECT id, wp_id, status, workflow_id, gitlab_project_id, mr_iid, mr_url
FROM dev_agent_tasks
WHERE status IN ('mr_created', 'reviewing')
  AND (gitlab_project_id IS NULL OR qa_handoff IS NULL OR qa_handoff = 'null'::jsonb)
ORDER BY wp_id;
COMMIT;
```

For a task with a stored project and no handoff, check the project, work package,
and the intended runtime with the delivery owner. With the verified-source QA producer
running, call [`refresh_qa_handoff`](../../agents/dev_agent/README.md#refresh-qa-for-an-existing-merge-request)
with a null expected trigger. Dev checks the project and IID against the live, open
MR. It verifies source branch `dev/wp-{wp_id}`, target branch `main`, and the head SHA.
After `qa_requested`, record the new trigger ID. Use `get_task_status` to verify the
accepted run. For `not_staged`, inspect the MR and Dev status before another request.

Legacy QA can consume a request before cutover and leave a task still waiting on its current head.
Confirm in QA history and broker state that legacy QA consumed the current trigger without a verified receipt.
Confirm that the verified-source QA producer runs. Read the current trigger with `get_task_status`.
Call `refresh_qa_handoff` with that trigger and a `supersede_reason` that identifies the operator decision.
Dev verifies the unchanged MR and head. It records the reason and prior trigger in the handoff and outbox.
Supersession requires an undecided handoff. A changed head or stored recovery reason requires the regular refresh procedure.

For a task with a null project, Dev lacks the identity required to refresh.
Review the work package, Forge workflow, and GitLab history with the delivery owner.
Resolve in-flight external work through its provider before changing the Dev task.
Record the technical approval and disposition in the work package. Cancel the old
Dev task with `POST /api/v1/dev/tasks/{task_id}/cancel`. Confirm `failed` with
`GET /api/v1/dev/tasks/{wp_id}`. Cancellation changes the Dev record and leaves the
external workflow, branch, and MR under their existing owners.

If the work is still required, submit an approved replacement work package through
the normal requirement and PJM delivery flow. Link it to the old work package.
Record how to handle the original MR. Dev assigns one task per work package.
`retry_task` schedules another Forge execution and can run with only a title if
no original task input exists. Dev uses the original sanitized input and trace when they exist.
Approval uses the most recent plan. Conflicting tied or undated logs stop a start or approval.
The [history check](../evidence/roadmap-engineering-baseline-2026-12-01.md#dev-history-identity-on-2026-12-26) distinguishes `true`, `1` and `1.0`.
An ambiguous plan returns `workflow_plan_ambiguous` on approval.
An ambiguous intake can leave a native dispatch pending or send a repeated handoff to the dead-letter queue.
Inspect the matching Dev records before replaying a handoff.
Review the original input and plans before resuming the task. Use the replacement path for cutover.
Keep the original row and callback history. Each replacement must pass the normal
approval and QA gates.

If rollout verification fails, pause intake and the verified QA producer.
Use the approved fail-closed compatibility consumer, if available.
Otherwise keep the Dev callback consumer stopped. Retain the additive schema and
outbox records. Reconcile pending requests by their stored triggers before resuming.
The global migration refuses downgrade while any Dev project or QA handoff field holds durable data.

## Physical audit and knowledge retention

`CONTROL_PLANE_RETENTION_ENABLED=false` is the default. Preview does not require
enabling apply. The dedicated operator scope is `audit:retention`; company scope
must match exactly. Set `CONTROL_PLANE_AUDIT_RETENTION_DAYS` to 90–3,650; the
server determines the UTC cutoff. A batch inspects at most 1,000 audit records
and 1,000 knowledge pointers. This endpoint is an explicit operation, not an
automatically enabled background purge.

1. Back up the target database through the deployment's existing procedure and
   verify restore access. Confirm legal holds and the retention policy.
2. Preview `POST /api/v1/control-plane/retention` with
   `{"company_id":"cmp_example","batch_size":100,"dry_run":true}`.
   Inspect eligible counts and cutoff. Pending outbox messages and artifacts
   referencing `metadata.evidence.audit_events` pin their audit evidence.
3. Enable apply only for the reviewed deployment. Submit the same company and
   batch with `dry_run=false` and a unique 1–48-character `Idempotency-Key`.
   Archive the count-only receipt; an identical retry returns that receipt,
   while changing the body under the same key conflicts.
4. Inspect the `retention.applied` audit entry and remaining eligible counts.
   Repeated batches need new keys. Monitor pinned/pending backlog through the
   existing audit/outbox inspection tools. Do not release evidence pins without
   the responsible owner's retention decision.

The transaction serializes by company, deletes eligible audit detail and its
published outbox payload, and retains compact audit receipts with hashed
idempotency keys. Those permanent receipts prevent a replay from re-emitting an
old domain event; they retain business IDs, action, timestamps and a detail hash,
not original actor identity or raw detail. Historical timeline/export queries
do not include purged detail. New events and pinned evidence remain intact.
Expired knowledge pointers or deletion records beyond the audit age threshold
are removed with permanent knowledge tombstones. The source artifact remains.
Knowledge creation takes the same company lock before checking tombstones.

Disable the apply flag to stop further cleanup. Deletion of detail cannot be
undone by a flag: recovery requires a verified backup restore and reconciliation
of events/receipts created since that backup. Do not remove replay tombstones
to regain storage. PostgreSQL MVCC, VACUUM, WAL, replicas and backups need their
own retention/erasure policy; this API makes no physical-media erasure claim.
Native executor ledgers are outside this cleanup contract.

## Schema rollout and rollback

Migration `20261001_delivery_retention` follows
`20261001_native_executor_receipts`. It adds the RM mapping, two Control Plane
receipt tables, the mapping uniqueness constraint and a PostgreSQL GIN index for
artifact evidence pins. Deploy the additive schema before enabling either flag.
Existing runtime health/readiness, graceful shutdown and external configuration
remain unchanged. The legacy global Alembic chain is retained; this change does
not promote the separate Dev migration candidate to production cutover.

Empty-schema upgrade/down/up is tested. Downgrade checks all three receipt tables
before dropping anything and refuses if any contains durable state. Use feature
rollback with the additive schema retained after real traffic. Schema removal
requires separately reviewed archival/restore procedures; never clear durable
tables just to force downgrade.
