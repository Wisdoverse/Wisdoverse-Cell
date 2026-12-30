# Wisdoverse Cell Event Catalog

Last updated: 2026-10-01

This catalog documents event names, producers, consumers, and payload
expectations. English is the primary documentation language. Event names remain
stable runtime contracts and should not be renamed without a migration plan.

## 1. Event Contract

Events are immutable, fire-and-forget messages. They must carry a stable event
type, source agent, schema version, and trace context when available.

```python
Event(
    event_id="evt_{ulid}",
    event_type="{domain}.{action}",
    source_agent="agent-id",
    payload={...},
    schema_version="1.0",
)
```

Naming convention:

| Segment | Rule | Examples |
|---------|------|----------|
| `domain` | Lowercase business or platform domain | `requirement`, `sync`, `pm`, `agent_run` |
| `action` | Lowercase action, hyphenated when needed | `created`, `completed`, `risk-detected` |

Prefer past-tense actions for facts that already happened. Use command-like
actions only when the event intentionally requests work, such as `sync.trigger`.

`shared.schemas.event.event_from_outbox_row` rebuilds the immutable event
envelope from its stored ID, timestamp, schema version, payload, and retry
metadata. Each runtime owns its publication and acknowledgment behavior.
See [outbox table ownership](../architecture/event-guidelines.md#outbox-table-ownership) for the shared columns and local transaction boundaries.
Each outbox preserves its first committed publication receipt. Consumers must tolerate duplicate deliveries with the same event ID.

The native executor is a synchronous HTTP request/receipt boundary, not an
EventBus protocol. Its addition defines no new bus events. Requirement Manager now has a default-off reviewed mapping to existing
OpenProject project/work-package IDs, emitting the existing
`sync.task-needs-decompose` through its local outbox. A `requirement.confirmed`
event alone is not consumed by PJM as a decomposition request. Live platform
execution and accepted business delivery remain separate verification.

## 2. Active Event Overview

| Event type | Producer | Consumers | Purpose |
|------------|----------|-----------|---------|
| `requirement.extracted` | requirement manager agent | Event observers | Requirements were extracted from source content |
| `requirement.confirmed` | requirement manager agent | Event observers | Requirement was confirmed |
| `requirement.rejected` | requirement manager agent | Event observers | Requirement was rejected |
| `requirement.changed` | requirement manager agent | Event observers | Requirement fields changed |
| `requirement.deleted` | requirement manager agent | Event observers | Requirement was deleted |
| `project.created` | external project system or gateway | requirement manager agent | Project context became available for requirement association |
| `project.updated` | external project system or gateway | requirement manager agent | Project context changed |
| `sprint.started` | external project system or gateway | requirement manager agent | Sprint context started |
| `sprint.completed` | external project system or gateway | requirement manager agent | Sprint context completed |
| `meeting.uploaded` | external meeting source or gateway | requirement manager agent | Meeting content is ready for requirement ingestion |
| `sync.started` | sync capability | Event observers | Synchronization started |
| `sync.completed` | sync capability | project management, analysis | Synchronization completed |
| `sync.failed` | sync capability | Event observers | Synchronization failed |
| `sync.trigger` | chat agent or scheduler/API | sync capability | User or scheduler requested sync |
| `sync.progress-updated` | sync capability | Event observers, analysis | Feishu Bitable progress was pushed back to OpenProject |
| `sync.task-needs-decompose` | sync capability, reviewed requirement handoff, or PJM retry path | project management | Existing work package needs decomposition |
| `report.daily-generated` | analysis capability | Event observers | Daily report generated |
| `report.weekly-generated` | analysis capability | Event observers | Weekly report generated |
| `analysis.risk-detected` | analysis capability | project management | Project risk detected |
| `analysis.quality-evaluated` | analysis capability | Event observers | Quality evaluation completed |
| `pm.alert-triggered` | project management | Event observers | Project-management alert created |
| `pm.decompose-completed` | project management | Event observers | Decomposition completed |
| `pm.decomposition-failed` | project management | Event observers | Decomposition failed |
| `pm.approval-timeout` | project management | Event observers | Decomposition approval timed out |
| `pm.prd-ready` | requirement manager or external PRD workflow | coordinator | PRD is ready for downstream decomposition planning |
| `pm.tasks-ready-for-dev` | PJM agent | Dev agent | PJM releases approved OpenProject tasks. |
| `chat.pm-query` | chat agent | project management | User asked a PM-related question |
| `chat.pm-response` | project management | chat agent | PM query answer produced |
| `coordinator.command` | chat agent or control-plane API | coordinator | User or operator intent requires orchestration |
| `coordinator.response` | coordinator | chat agent | Coordinator response for the requesting surface |
| `coordinator.dispatch` | coordinator | runtime agents or capability modules | Coordinator dispatched work to a target boundary |
| `task.notification` | runtime agents | coordinator | Agent task completion or failure notification |
| `task.progress` | runtime agents | coordinator | Agent progress heartbeat for long-running work |
| `a2a.task.submitted` | A2A bridge | Event observers | External A2A task was submitted |
| `a2a.task.working` | A2A bridge | Event observers | External A2A task is running |
| `a2a.task.input-required` | A2A bridge | Event observers | External A2A task requires input |
| `a2a.task.completed` | A2A bridge | Event observers | External A2A task completed |
| `a2a.task.failed` | A2A bridge | Event observers | External A2A task failed |
| `a2a.task.canceled` | A2A bridge | Event observers | External A2A task was canceled |
| `a2a.task.error` | A2A bridge | operators and Event observers | A2A routing or bridge failure occurred |
| `qa.run-requested` | dev agent or coordinator | QA agent | QA acceptance was requested for a code change |
| `qa.acceptance-completed` | QA agent | project management and dev agent | Acceptance run completed |
| `qa.gate-failed` | QA agent | project management | Acceptance gate failed with failure details |
| `dev.workflow-created` | dev agent | Event observers | AgentForge workflow was created for a task |
| `dev.mr-created` | dev agent | Event observers | Merge request was created |
| `dev.task-completed` | dev agent | Event observers | Development task completed |
| `dev.task-failed` | dev agent | Event observers | Development task failed |
| `channel.message.inbound` | channel gateway | Event observers | External message received |
| `channel.message.outbound` | agents or services | channel gateway | Request delivery to an external channel |
| `channel.message.delivered` | channel gateway | Event observers | Message delivery result recorded |
| `channel.message.edited` | channel gateway | Event observers | Message edited |
| `channel.message.deleted` | channel gateway | Event observers | Message deleted |
| `channel.reaction.added` | channel gateway | Event observers | Reaction added |
| `channel.reaction.removed` | channel gateway | Event observers | Reaction removed |
| `channel.read.receipt` | channel gateway | Event observers | Read receipt received |
| `channel.typing.started` | channel gateway | Event observers | Typing indicator started |
| `channel.adapter.status` | channel gateway | Event observers | Adapter status changed |
| `identity.user-created` | identity/user service | Event observers | Unified user identity created |
| `identity.platform-linked` | identity/user service | Event observers | Platform account linked to unified user |
| `identity.user-activated` | identity/user service | Event observers | Unified user resolved through a platform |

## 3.0 Control Plane Domain

Control-plane events connect the durable ledger with independently deployed
agents. They should include `company_id`, `trace_id`, and the most specific
available IDs among `goal_id`, `work_item_id`, and `run_id`.
Each persisted `AgentRole` should declare `subscribed_events` and
`published_events` so the control plane can review cross-agent communication
without coupling runtime packages.
Aggregate-raised Control Plane events are first recorded in the audit ledger
and staged in `control_plane_event_outbox`; dispatcher delivery must preserve
the `audit_event_id` as correlation evidence.

Recent execution, knowledge, outcome-acceptance, and release transitions add
action-specific `AuditEvent` records (for example `execution.*`,
`knowledge.published` / `knowledge.revised` / `knowledge.deleted`,
`outcome.accepted` / `outcome.rejected`, and `evolution.release_requested` /
`evolution.release_applied`). Those records use the audit ledger only; they do
not introduce new EventBus event types or new outbox payload schemas. Existing
typed `WorkItemStatusChanged` and `EvolutionRolloutStatusChanged` aggregate
events continue through the established audit mapping and
`control_plane_event_outbox` contract, unchanged.

| Event type | Producer | Consumer | Purpose |
|------------|----------|----------|---------|
| `company.created` | control-plane API | operator console | Company context created |
| `company.updated` | control-plane API | operator console | Company context metadata changed |
| `goal.created` | control-plane API | operator console | Durable company goal created |
| `goal.updated` | control-plane API | operator console | Goal status or progress changed |
| `work_item.created` | control-plane API | operator console | Durable work item created |
| `work_item.updated` | control-plane API | operator console | Work item status or owner changed |
| `decision.created` | control-plane API | operator console | Durable decision created |
| `decision.updated` | control-plane API | operator console | Decision status changed |
| `agent_role.created` | control-plane API | operator console | Agent role definition created |
| `agent_role.updated` | control-plane API | operator console | Agent role definition metadata or communication contract changed |
| `agent_role.status-updated` | control-plane API | operator console | Agent role status changed |
| `agent.prompt-config-updated` | control-plane API / WebUI compatibility API | operator console | Agent system-prompt override changed |
| `agent.wakeup-requested` | control-plane API | agent runtime adapter | Manual wakeup requested |
| `agent.wakeup-completed` | control-plane runner | operator console | Manual wakeup finished |
| `agent_run.started` | runtime plugin or runner | operator console | AgentRun started |
| `agent_run.succeeded` | runtime plugin or runner | operator console | AgentRun succeeded |
| `agent_run.failed` | runtime plugin or runner | operator console | AgentRun failed |
| `budget_policy.created` | Control Plane | operator console | Initial policy snapshot |
| `budget_policy.updated` | Control Plane | operator console | Resulting policy snapshot and changed fields |
| `budget.usage-recorded` | Control Plane, LLM gateway or tool registry | operator console | One usage record |
| `artifact.created` | agents | operator console | Artifact produced |
| `audit.event-recorded` | control-plane ledger | operator console | Audit event appended |
| `evolution_proposal.created` | evolution capability or control-plane API | operator console | Self-evolution proposal created |
| `evolution_proposal.updated` | control-plane API or approval gate | operator console | Proposal approval or rollout state changed |
| `dlq.failed` | EventBus or agent runtime | operator console / operations | Failed or malformed event was moved to the dead letter queue |

Malformed event payloads must not be copied into `dlq.failed`. Use payload
length and a SHA-256 fingerprint for correlation instead of storing raw event
content.

Example `agent.prompt-config-updated` payload:

```json
{
  "company_id": "cmp_wisdoverse_cell",
  "agent_id": "requirement-manager",
  "updated_by": "human:operator",
  "prompt_length": 128,
  "metadata_keys": ["source"]
}
```

Example `agent.wakeup-requested` payload:

```json
{
  "company_id": "cmp_wisdoverse_cell",
  "agent_id": "ops-runner",
  "run_id": "run_...",
  "actor_id": "human:operator",
  "trace_id": "trace_...",
  "goal_id": "goal_...",
  "work_item_id": "work_...",
  "input": {}
}
```

Example `agent_run.failed` payload:

```json
{
  "company_id": "cmp_wisdoverse_cell",
  "agent_id": "ops-runner",
  "run_id": "run_...",
  "trace_id": "trace_...",
  "goal_id": "goal_...",
  "work_item_id": "work_...",
  "status": "failed",
  "adapter_type": "http",
  "error_category": "network",
  "error_message": "upstream timeout"
}
```

### Budget event snapshots

The Control Plane stages new v1 budget events in the transaction that appends the audit.
The [outbox mapper](../../shared/control_plane/domain_event_outbox.py) validates each payload against its registered contract.
The audit ID links the event to the operator or system action.
Reloading an audit alone cannot create a new budget event.

Policy events include the scope, period, limit, warning threshold, status and model allowlist at the time of the change.
Updates preserve the status transition and changed field names under `detail`.
The event excludes policy metadata values.
A usage event carries the usage ID, budget ID, model, cost, token counts and available run and trace references.

The Control Plane outbox stores pending records. Staging alone gives no delivery guarantee.
The LLM gateway and tool registry can also publish usage directly under a different event ID.
Use the company and usage ID to identify a repeated charge notification.
Older pending records may lack required fields. The upgrade leaves those records intact.
Do not reconstruct a historical change from the current policy.

## 3.1 Identity / User Events

Identity events are produced by the inbound user-service path after the
`User` aggregate raises a domain event. They are staged in
`identity_event_outbox` before the user transaction commits. Payloads
must stay PII-safe: pass `user_id`, platform names, occurrence time, and
contact-presence booleans; do not include raw name, email, phone, or
platform-user identifiers.

| Event type | Producer | Consumer | Purpose |
|------------|----------|----------|---------|
| `identity.user-created` | identity/user service | Event observers | Unified user identity created |
| `identity.platform-linked` | identity/user service | Event observers | Platform account linked to a unified user |
| `identity.user-activated` | identity/user service | Event observers | User identity resolved through a platform |

## 3.2 Channel Gateway Domain

`channel.message.outbound` is a delivery command event. Producers publish a
`MessageOutboundPayload` with an `OutboundMessage`; `channel-gateway` resolves
the registered adapter by `message.channel_id`, calls the adapter boundary, and
publishes one `channel.message.delivered` event with a `DeliveryResult`.
Missing adapters and adapter exceptions are represented as failed delivery
results so operators can inspect the failed step without losing the event
chain.

Inbound platform state notifications such as message edits, deletes, reactions,
read receipts, and typing indicators are optional channel gateway events. They
must use the `channel.*` event names declared by the shared channel event
models, even when only a subset is implemented by a specific adapter.

Example `channel.message.outbound` payload:

```json
{
  "message": {
    "message_id": "msg_...",
    "channel_id": "feishu",
    "target_chat_id": "oc_...",
    "content": "Requirement review is ready.",
    "attachments": [],
    "reply_to_platform_message_id": null,
    "parse_mode": "plain",
    "silent": false,
    "trace_id": "trace_..."
  }
}
```

## 3.3 Requirement Context Events

`project.*`, `sprint.*`, and `meeting.uploaded` are external work-context
events consumed by the requirement manager agent. Producers may be the Rust
gateway, a platform webhook gateway, a scheduler, or another deployed service
that has crossed a documented HTTP or EventBus boundary.

The requirement manager consumes these events without importing producer
internals. `meeting.uploaded` can also be invoked through the authenticated
`POST /agent/request` boundary with `{"action": "ingest", ...}` when a
deployed caller needs synchronous ingestion.

For Feishu retries, send the original nonblank `source_id` and use `feishu` or `feishu_meeting`.
The consumer passes the source ID and context to the same workflow as direct requests.
The `native_executor` source is reserved for executor submissions.
Invalid metadata and unusable extraction results raise a safe error for dead-letter handling.
The original event can contain private content.
Follow the [intake recovery procedure](../runbooks/product-governance.md#recover-requirement-intake) before replay.

Example `meeting.uploaded` payload:

```json
{
  "content": "Discuss login requirements and acceptance criteria.",
  "source": "feishu",
  "title": "Sprint planning",
  "meeting_date": "2026-05-03T10:30:00Z",
  "participants": ["Alice", "Bob"],
  "context": "Auth workstream",
  "source_id": "meeting_001"
}
```

Example `channel.message.delivered` payload:

```json
{
  "message_id": "msg_...",
  "channel_id": "feishu",
  "result": {
    "success": true,
    "platform_message_id": "om_...",
    "error_code": null,
    "error_message": null,
    "delivered_at": null
  }
}
```

## 3.4 Sync Capability Events

`sync.trigger` is a command event consumed by the sync runtime. Its payload may
include `scope=full`, `scope=openproject`, or `scope=feishu_bitable`; the
hyphenated alias `feishu-bitable` is accepted only for inbound compatibility.
If no scope is provided, the sync runtime runs the compatibility full sync.
The chat agent exposes separate deferred tools for these
boundaries: `sync_now` emits `scope=full`, `sync_openproject` emits
`scope=openproject`, and `sync_feishu_bitable` emits `scope=feishu_bitable`.
These tool commands are staged in `chat_agent_event_outbox` before the
post-commit EventBus publish attempt. The chat-agent outbox dispatcher retries
pending `sync.trigger` commands when immediate publish fails; the
user-interaction gateway keeps only a compatibility dispatch path during the
ADR-0010 cutover.

`sync.started`, `sync.completed`, and `sync.failed` always include the resolved
`scope` so project-management and analysis consumers can tell whether the event
came from the full sync, the OpenProject projection, or the Feishu Bitable
progress sync.

For an OpenProject run, `sync.completed` reports the committed count and row errors.
A partial run emits this event so consumers can process the successful projections.
A failed read or a run with only failed rows emits `sync.failed`.
Lock contention produces a skipped run metric.

Sync lifecycle events, Feishu progress-update events, and OpenProject-to-PJM
decomposition handoff events are staged in `sync_agent_event_outbox` before
publishing. `sync.started`, `sync.completed`, and `sync.failed` are staged
through the Sync application service; `sync.progress-updated` is staged in the
Feishu Bitable projection transaction after the OpenProject parent progress
write succeeds; `sync.task-needs-decompose` is staged in the OpenProject
projection transaction before the post-commit publish attempt. The Sync runtime
outbox dispatcher retries pending rows when immediate EventBus publish fails.

Sync requires a project ID before it checks whether a work package needs decomposition.
A work package without that ID can still appear in Bitable.
For eligible work, Sync and the [batch check](../../scripts/batch_task_check.py) derive `assignee_id` from the [OpenProject assignee link](https://www.openproject.org/docs/api/endpoints/work-packages/).
A missing link, a missing `href` or a null `href` means unassigned.
Cell accepts `/api/v3/users/{id}` with an ASCII decimal ID from 1 through 2,147,483,647 and no leading zeros.
PJM stores this value as a signed integer and uses it to request a user.
Cell rejects [group links](https://www.openproject.org/docs/api/endpoints/principals/) even when the numeric ID fits.

Sync rejects the affected row before it writes to Bitable or stages the event.
The batch check skips that task and continues.
It sends an empty string for a missing or null assignee name and keeps any valid user ID.
Its total counts successful publications. It does not confirm that PJM processed each task.

Example `sync.trigger` payload:

```json
{
  "triggered_by": "chat_tool",
  "scope": "openproject"
}
```

Example `sync.progress-updated` payload:

```json
{
  "parent_op_id": 123,
  "progress_percent": 50,
  "subtask_count": 2,
  "completed_subtask_count": 1,
  "scope": "feishu_bitable"
}
```

## 3.5 Analysis and Project Management Events

`analysis.risk-detected` and `analysis.quality-evaluated` payloads are
serialized from Analysis-owned risk and quality value objects before leaving the
runtime. `analysis.quality-evaluated` carries a compact list of quality
evaluation records in `evaluations`. Analysis report/risk/quality events are
staged in `analysis_agent_event_outbox` before EventBus delivery; the runtime
dispatcher retries pending rows if the immediate post-commit publish attempt
fails. Daily and weekly report events are constructed by the Analysis
report-delivery command boundary after report generation and chat push complete.
`pm.decomposition-failed` and `pm.approval-timeout` are failure-evidence events;
both should keep the workflow trace when one is available so the Coordinator and
operator surfaces can connect the failure to the original work.
The Coordinator observes `pm.prd-ready` when the product document is available.
Only PJM releases development work through `pm.tasks-ready-for-dev`.
Dev requires `source_agent=pjm-agent` and `schema_version=1.0`.
The source field identifies the declared publisher. Broker access controls must restrict who can publish.

The batch contains 1 to 100 tasks. The parent and all children have distinct positive 32-bit signed OpenProject IDs.
Each task needs a nonblank title of at most 200 characters. Descriptions can contain up to 5,000 characters.
Dev rejects a malformed batch before planning any task.
Native markers require the native authority checks, including the hash of each original task.
The [upgrade procedure](../runbooks/product-governance.md#upgrade-the-approval-path) covers messages retained across versions.

`pm.decompose-completed` reports the current state of a decomposition.
The `status` field can be `pending`, `approved`, `rejected`, `failed` or `write_failed`.
A first Feature generation failure emits `failed` with zero counts after PJM saves the failure.
Only a human decision can produce `rejected`. A Task detail check failure records the error without a completion event.
PJM stores `writing` internally while it writes approved work to OpenProject.
Ordinary `sync.task-needs-decompose` delivery can replace only an unreserved pre-write failure without a closed retry approval.
PJM checks the failure again under lock before removing it.
A rejection requires an explicit retry. PJM reserves the new event ID and retains the old decision.
Ordinary deliveries see the reservation until the replacement commits.
Only the matching PJM delivery can replace that record with a new proposal.
PJM includes the company in retry events even when the work has no requirement lineage.
Both delivery and operator recovery check the reserved company, destination, child types and approval requirement.
With Control Plane approvals enabled, PJM commits a private plan and approval request before submitting that request.
The Control Plane reuses the saved approval ID only when the original request matches.
Redelivery after a lost reply uses the same plan, handoff and approval ID.
Operator requeue changes the broker event ID. The saved plan retains its original handoff ID.
A terminal planning failure clears its reservation without a completion event.
For a failed Feature retry, PJM attempts one sanitized notification after clearing the reservation.
The [PJM retry API](api-reference.md#review-a-pjm-proposal) resumes a saved non-native write without another decomposition request.

The native Requirement Manager handoff adds an optional `native_intake`
object to `sync.task-needs-decompose` with `control_plane_run_id` and
`native_request_hash`. The requirement hash, company ID, goal ID, parent
Control Plane work item ID, and original trace identify the reviewed mapping.
PJM retains that context in the WBS. After a successful approved OpenProject
write it includes the same provenance in
`pm.tasks-ready-for-dev.delivery_context.native_intake` with the handoff event
ID. Every task ID in that native event comes from the OpenProject response.
An incomplete or uncertain write remains available for operator reconciliation
through the WBS and emits no native Dev handoff. The explicit PJM retry action
preserves the native WBS.

For a governed release the context also includes the OpenProject
`project_id`, human `wbs_approval_id`, and parent `delivery_run_id`. Its
envelope has a distinct event ID. PJM persists the exact envelope before
publication. Dev verifies each input against the owner's frozen task hash
and the current reserved parent. Repeating the event preserves the same
child intent. A Dev completion notification alone cannot produce a parent
artifact. The Control Plane reads the released roster and current Dev QA
receipts before settling the delivery.

For a non-native approval, PJM emits `pm.tasks-ready-for-dev` only after it verifies every OpenProject child.
Each task carries its provider ID. The event retains the original trace and any requirement context.
The marker and the progress record stay with PJM. An unresolved create can yield a completion with `status=write_failed` and no Dev event.
Recovery can later produce one successful completion and one logical Dev event. Broker redelivery can repeat that event ID.

PJM decomposition API actions that mutate local decomposition state stage their
cross-boundary events in `pjm_agent_event_outbox` in the same local transaction
before publishing. The runtime outbox dispatcher retries pending PJM events when
the broker is unavailable during the immediate post-commit publish attempt.
PJM service-level notifications that do not mutate decomposition state, such as
`pm.decomposition-failed` from orchestration exceptions and
`pm.approval-timeout` from stale approval scans, also stage events in
`pjm_agent_event_outbox` before the EventBus publish attempt.

Example `pm.decompose-completed` payload:

```json
{
  "wp_id": 12345,
  "status": "write_failed",
  "user_story_count": 0,
  "task_count": 0
}
```

Example `pm.decomposition-failed` payload:

```json
{
  "error": "LLM timeout",
  "requirement_title": "Login flow",
  "trace_id": "trace_..."
}
```

## 3.6 Coordinator, Development, and QA Events

Coordinator events are orchestration contracts, not direct package imports.
`coordinator.command` enters the coordinator boundary, `coordinator.dispatch`
routes work to a target runtime boundary, and `coordinator.response` returns a
compact response to the requesting gateway. The Coordinator can request QA through `qa.run-requested`.
It discards decisions targeting Dev before recording or publishing them.
It stages accepted commands in `coordinator_event_outbox` before EventBus delivery.
The runtime dispatcher retries pending rows if the immediate publish attempt fails. Runtime agents can
report back through `task.notification` when a dispatched task finishes or
fails, and `task.progress` during long-running work.

QA acceptance completion events are staged in `qa_agent_event_outbox` in the
same local transaction that writes `qa_acceptance_runs` and
`qa_acceptance_results`. `qa.acceptance-completed` is always staged for a
persisted run; `qa.gate-failed` is also staged when the L0 gate fails. The
gate, L1/L2, finding, and public API status vocabulary exposed by these events
is the shared Published Language in `shared/core/qa_acceptance.py`, so
downstream contexts such as Dev classify QA results without importing QA Agent
internals. The QA runtime outbox dispatcher retries pending rows if immediate
post-commit publish fails. A failed transaction leaves the request pending for
broker redelivery. Retrying an uncommitted request can repeat bounded source reads.
An existing committed run prevents another report or completion event.

A verified GitLab result adds `source_evidence` to `qa.acceptance-completed`
and, for an L0 failure, `qa.gate-failed`. The outer `run_id` identifies the QA
run. A verified Dev result includes the outer GitLab project ID, MR IID,
and commit SHA. Manual and other inspection results retain identity in
`source_evidence` and in QA history.

| `source_evidence` field | Value |
|---|---|
| `scope` | `runtime-python-l0` |
| `gitlab_project_id`, `mr_iid`, `head_sha` | Verified same-project MR and full head SHA |
| `qa_trigger_event_id` | Original Dev QA request event ID, or null for an inspection |
| `runtime_target` | Verified catalog package path |
| `files_checked` | Number of Python files passed to the installed L0 runner |
| `manifest_sha256` | SHA-256 of the complete checked manifest |
| `report_sha256` | SHA-256 of the canonical report and verified binding |

The stored report contains the complete manifest in lexical POSIX path order.
An unverified delivery produces an L0 `ERROR` diagnostic without an outer MR IID,
project ID, or commit SHA.
The stored QA run retains the request identifiers.
Incomplete GitLab revisions, transport timeouts, HTTP 408, 429, and 5xx are retryable.
The completion event sets `source_retryable: true` for these source failures.
For Dev requests, it also sets the top-level `qa_trigger_event_id` to the failed request ID.
The diagnostic omits `source_evidence` and leaves the task in review.
A Dev operator can request a fresh QA trigger for the same verified head with `refresh_qa_handoff`.
Replaying an old trigger preserves its original receipt and the code rework budget.
A verified manual inspection keeps the project, MR, and SHA in the receipt.
Its receipt has a null QA trigger.
Deploy the Dev consumer that checks the receipt before enabling verified source QA.
Legacy outbox events can still exist after this change.
See the [QA run scope](../../agents/qa_agent/README.md#run-scope-and-verdicts).

The dev agent publishes workflow-created, merge-request-created, task-completed,
and task-failed evidence, and may request QA with `qa.run-requested` after
creating a merge request. The QA agent consumes `qa.run-requested` and
publishes acceptance facts through `qa.acceptance-completed` and
`qa.gate-failed`.

Example `qa.run-requested` payload:

```json
{
  "agent_name": "dev-agent",
  "level": "all",
  "commit_sha": "abc1234abc1234abc1234abc1234abc1234abc12",
  "files_changed": ["agents/dev_agent/service/agent.py"],
  "mr_iid": 137,
  "gitlab_project_id": 42,
  "requested_by": "dev-agent"
}
```

Example `task.notification` payload:

```json
{
  "task_id": "task_...",
  "agent_id": "dev-agent",
  "status": "completed",
  "summary": "Merge request created",
  "result": {"mr_iid": 137},
  "usage": {"llm_tokens": 1200}
}
```

Example `task.progress` payload:

```json
{
  "task_id": "task_...",
  "agent_id": "dev-agent",
  "tool_use_count": 4,
  "llm_token_count": 3200,
  "last_activity": {"phase": "tests"},
  "recent_activities": [{"phase": "implementation"}]
}
```

## 3.7 A2A Bridge Events

The A2A bridge is a protocol adapter boundary between internal EventBus events
and external A2A agents. Internal agents must not import A2A agent
implementations directly. Route work through bridge mappings, typed HTTP/A2A
clients, or EventBus events.

When used through `handle_event()`, the bridge returns `a2a.task.*` events to
the runtime so the runtime publisher or runtime outbox owns delivery. Direct
`route_event_to_a2a()` callers must publish only through the bridge's
`EventPublisher` port.

Task state events share this payload:

```json
{
  "task_id": "task_...",
  "context_id": "trace_...",
  "status": "completed",
  "message": "Done",
  "artifacts": [
    {
      "artifact_id": "art_...",
      "name": "result.json",
      "description": "Analysis result"
    }
  ]
}
```

`a2a.task.error` uses a separate failure payload:

```json
{
  "error": "routing failed",
  "original_event_type": "requirement.extracted"
}
```

## 4. Payload Guidelines

Payloads should be small, versioned, and reconstructable from durable storage.
Do not put secrets, credentials, raw prompt text, or unredacted PII in events.

Required or recommended fields:

| Field | Requirement |
|-------|-------------|
| `company_id` | Required for control-plane events |
| `trace_id` | Required when the workflow already has one |
| `goal_id` | Recommended when the event advances goal work |
| `work_item_id` | Recommended when the event advances a durable work item |
| `run_id` | Recommended for runtime execution evidence |
| `schema_version` | Required on the Event object |

## 4.1 Idempotency Contract

EventBus delivery is at-least-once. Every consumer MUST be idempotent.
Two keys are involved:

1. **`event_id`** (envelope key). Stable per published event with the
   `evt_` prefix; generated by the producer from
   `shared.core.ids.generate_id(IDPrefix.EVENT)`. A replay of the same
   `event_id` is a no-op for the consumer.
2. **Domain idempotency key** (payload field). The natural business
   identifier that lets the consumer say "I have already applied
   this." Required when the event drives a mutation in the consumer's
   own durable state.

Per-event domain idempotency keys (target contract):

| Event type | Domain idempotency key | Consumer-side check |
|------------|------------------------|---------------------|
| `requirement.extracted` | `requirement_id` | Refuse insert if record exists |
| `requirement.confirmed` | `requirement_id` | Read-then-write; transition through aggregate (`Requirement.transition_to(CONFIRMED)`) |
| `requirement.rejected` | `requirement_id` | Same as above |
| `requirement.updated` | `requirement_id` + `change_set_hash` | Skip if hash already recorded |
| `sync.completed` | `sync_run_id` | Skip if a sync row exists with that id |
| `sync.task-needs-decompose` | `wp_id` and reserved PJM `event_id` for retries | PJM preserves active decisions. Requirement Manager keeps one mapping per requirement and company/project/wp. |
| `pm.decompose-completed` | `wp_id` | Aggregate `Decomposition.transition_to(...)` rejects illegal moves |
| `pm.decomposition-failed` | `wp_id` | Same |
| `pm.tasks-ready-for-dev` | Child OpenProject ID (`tasks[].id`) | Dev creates one task per child. A native replay must also match the stored binding and input. |
| `dev.workflow-created` | `task_id` | QA skips if acceptance run already exists for the task |
| `dev.task-completed` | `task_id` | Aggregate `Task.transition_to(COMPLETED)` rejects illegal moves |
| `dev.task-failed` | `task_id` | Aggregate `Task.transition_to(FAILED)` rejects illegal moves |
| `qa.run-requested` | `trigger_event_id` | QA store has `get_by_trigger_event_id` |
| `qa.acceptance-completed` | `run_id` | Consumer reads run record; idempotent verdict propagation |
| `qa.gate-failed` | `run_id` | Same |
| `agent_run.started` / `.succeeded` / `.failed` | `run_id` | `AgentRunLifecycle.transition_to(...)` rejects illegal moves |
| `approval.requested` / `.approved` / `.rejected` | `approval_id` | Resolve once; subsequent resolves are no-ops |
| `identity.user-created` | `user_id` | Consumer upserts by unified user id |
| `identity.platform-linked` | `user_id` + `platform` | Consumer ignores already-seen link projection |
| `identity.user-activated` | `user_id` + `platform` + `occurred_at` | Consumer keeps the newest activity timestamp |
| `evolution.proposal-emitted` | `proposal_id` | Proposal store deduplicates |
| `chat.pm-query` | `message_id` | Gateway dedupes by inbound message id |
| `coordinator.dispatch` | `event_id` (no domain key) | Coordinator state-store records processed event_ids |

Rules:

- A new event MUST declare its idempotency key in the catalog row in
  the same PR that introduces it.
- A consumer that cannot apply the natural domain key MUST fall back
  to the envelope `event_id`. State-store-based dedup is allowed for
  coordination events that do not mutate business records.
- Replays from `dlq.failed` MUST be re-checked against the
  idempotency key; the architecture-principle is that a replay
  produces no second side-effect.

See [`docs/architecture/event-guidelines.md`](../architecture/event-guidelines.md)
§5 for the broader idempotency policy and
[`docs/architecture/observability-guidelines.md`](../architecture/observability-guidelines.md)
§6 for the DLQ alert that fires when consumers cannot apply the key.

## 5. Producer and Consumer Matrix

| Agent/module | Publishes | Subscribes |
|--------------|-----------|------------|
| requirement manager agent | `requirement.*` | `project.*`, `sprint.*`, `meeting.uploaded`, `coordinator.dispatch` |
| sync runtime | `sync.*` with `scope=full`, `openproject`, or `feishu_bitable` | `sync.trigger`, scheduler/API trigger paths |
| analysis capability | `report.*`, `analysis.*` via `analysis_agent_event_outbox` | `sync.completed` |
| PJM agent | `pm.*`, `chat.pm-response`, retry `sync.task-needs-decompose` | `sync.completed`, `sync.task-needs-decompose`, `analysis.risk-detected`, `chat.pm-query`, `coordinator.dispatch` |
| chat agent | `chat.pm-query`, `coordinator.command`, `sync.trigger` via `chat_agent_event_outbox` | `chat.pm-response`, `coordinator.response` |
| user interaction gateway | inbound webhook/chat transport events during ADR-0010 compatibility cutover | chat-agent rendered-message events after the read/write cutover |
| coordinator | `coordinator.response`, `coordinator.dispatch`, `qa.run-requested` via `coordinator_event_outbox` | `coordinator.command`, `task.notification`, `task.progress`, `pm.prd-ready`, `pm.decompose-completed`, `pm.decomposition-failed`, `analysis.risk-detected` |
| channel gateway | `channel.message.inbound`, `channel.message.delivered`, `channel.message.edited`, `channel.message.deleted`, `channel.reaction.added`, `channel.reaction.removed`, `channel.read.receipt`, `channel.typing.started`, `channel.adapter.status` via `channel_gateway_event_outbox` | `channel.message.outbound`, adapter-specific platform callbacks |
| QA agent | `qa.acceptance-completed`, `qa.gate-failed` | `code.committed`, `qa.run-requested` |
| Dev agent | `dev.workflow-created`, `dev.mr-created`, `dev.task-completed`, `dev.task-failed`, `qa.run-requested` via `dev_agent_event_outbox` | `pm.tasks-ready-for-dev`, `qa.acceptance-completed` |
| A2A bridge | `a2a.task.*` | mapped EventBus events |
| evolution capability | `evolution.*` via `evolution_event_outbox` | `evolution.cycle-triggered`, `evolution.human-feedback`, `evolution.pattern-approved`; reads persisted execution traces |
| control plane | `goal.*`, `work_item.*`, `agent_run.*`, `audit.*` | runtime evidence and operator actions |
| identity/user service | `identity.*` via `identity_event_outbox` | platform directory adapters and inbound identity resolution requests |

## 6. Evolution Events

Execution traces are currently persisted by the runtime wrapper and read by the
evolution capability from storage. Do not document `execution.traced` as an
active EventBus contract until a publisher and consumer are wired.
Evolution proposal events are staged in `evolution_event_outbox` before EventBus
delivery; the runtime dispatcher retries pending rows if the immediate publish
attempt fails.

| Event type | Producer | Consumer | Purpose |
|------------|----------|----------|---------|
| `evolution.cycle-triggered` | scheduler/API | evolution capability | Start global analysis cycle |
| `evolution.skill-proposed` | evolution capability | human review | Skill optimization proposal; include `control_plane_proposal_id` when the control-plane ledger is enabled |
| `evolution.human-feedback` | gateway/admin UI | evolution capability | Human feedback on proposal; include `user_id` or `resolved_by` when an approval id is present |
| `evolution.pattern-proposed` | evolution capability | human review | Collaboration pattern proposal; include `control_plane_proposal_id` when the control-plane ledger is enabled |
| `evolution.pattern-approved` | gateway/admin UI | evolution capability | Review a collaboration pattern. Include `pattern_id` and supply `user_id` when an approval ID is present. |

For `evolution.human-feedback` and `evolution.pattern-approved`, send `approved` as a JSON boolean.
The [version 1 payloads](../../shared/schemas/event_payloads.py) default to rejection when the field is absent.
The [consumer](../../shared/capabilities/evolution/core/event_use_cases.py) ignores invalid payloads before resolving an approval or changing a pattern.
The [event tests](../../shared/capabilities/evolution/tests/test_event_use_cases.py) cover strings, numbers, nulls and containers.

## 7. QA Events

| Event type | Producer | Consumer | Purpose |
|------------|----------|----------|---------|
| `code.committed` | CI pipeline or GitLab webhook | QA agent | Code commit available for acceptance |
| `qa.run-requested` | dev agent or coordinator | QA agent | Acceptance run requested |
| `qa.acceptance-completed` | QA agent | project management and dev agent | Acceptance run completed |
| `qa.gate-failed` | QA agent | project management | Acceptance gate failed with failure details |

## 8. Dev Agent Events

| Event type | Producer | Consumer | Purpose |
|------------|----------|----------|---------|
| `pm.tasks-ready-for-dev` | PJM agent | Dev agent | PJM releases approved OpenProject tasks. |
| `dev.workflow-created` | Dev agent | Event observers | AgentForge workflow was created |
| `dev.mr-created` | Dev agent | Event observers | Merge request was created |
| `dev.task-completed` | Dev agent | Event observers | Development task completed after QA |
| `dev.task-failed` | Dev agent | Event observers | Development task failed |

Workflow polling stages Dev result-collection events with the task and workflow
log updates in one transaction. It attempts publication after commit.

Dev resolves one open GitLab merge request in its configured project.
It verifies the same-project branches `dev/wp-{wp_id}` and `main` and requires
a full, unambiguous head SHA. Dev stages `qa.run-requested` with that SHA.
The task stores the workflow, work package, project, IID, QA trigger ID,
expected runtime package, and head. The GitLab head identifies the QA input.
Dev records Forge source provenance as unverified.

Dev checks the verdict in `qa.acceptance-completed` before locking the task.
A supplied `l0_failures` must be a nonnegative integer. Omission retains the v1 default of zero.
A `PASS` requires zero failures. Supplied findings must have recognized levels and statuses.
An L0 failure or an explicit blocking flag contradicts a pass. Ordinary L1 warnings remain compatible.
Dev ignores contradictory passes without recording an outcome or consuming a retry.
A corrected event with a new event ID can still address the current trigger.
If QA already stored a contradictory run, supersede the waiting trigger through the existing operator workflow.
Historical completions require separate review.

For a usable verdict, Dev locks the task by project and IID.
It applies an L0 `PASS` or `FAIL` from `qa-agent` only in `reviewing`. Dev checks
the QA-owned run ID and the source evidence against the current attempt.
It requires scope `runtime-python-l0`, a positive checked-file count, and
SHA-256 digests for the report and manifest. Dev reads the MR head again
before applying the result. An unverified callback cannot complete the task
or start rework. Any supplied top-level commit SHA must match the evidence.

An event-triggered L0 `ERROR` can carry `source_retryable: true` and
`qa_trigger_event_id`. This diagnostic carries no source evidence, project, IID,
or head. Dev records `qa_source_unavailable` for the current handoff and runtime.
If a verified callback arrives during a temporary GitLab failure, Dev
records `gitlab_mr_unavailable`. Both paths preserve the reviewing task and
its rework budget. An operator can refresh against the current trigger to
request QA again after Dev verifies the live head. The refresh stages a new
trigger ID.

When a matching completion arrives without a configured GitLab verifier, Dev records
`gitlab_mr_unavailable` for the current attempt. The lookup and matching checks run first.
An operator can supersede a waiting legacy attempt on the same verified head.
The replacement `qa.run-requested` records `superseded_qa_trigger_event_id` and `reason`.

Dev records the accepted result and stages any resulting terminal event in
`dev_agent_event_outbox` in the same transaction as the task transition.
A replay against a terminal task stages no additional event.
A temporary Dev database failure leaves the QA input pending for redelivery.

After commit, Dev attempts publication and sends a best-effort Feishu notification.
Interruption can skip the notification. A repeated callback preserves the committed verdict.
The [PostgreSQL tests](../../tests/integration/test_dev_qa_delivery.py) cover competing callbacks, rollback, cancellation and lost commit acknowledgements.

The Dev dispatcher checks pending rows every 30 seconds by default.
A broker can accept an event before Dev records its receipt.
If the receipt is missing, the dispatcher publishes the same event ID again.
Consumers must deduplicate by event ID. The dispatcher does not resend notifications.

The [delivery rules](../architecture/event-guidelines.md) define how Dev records broker failures and reports receipt errors.

## 9. Reserved Events

These names are reserved for future implementation. Do not reuse them for a
different meaning.

| Domain | Event types |
|--------|-------------|
| `code` | `code.reviewed` |
| `feature` | `feature.completed` |
| `test` | `test.passed`, `test.failed` |
| `deployment` | `deployment.started`, `deployment.completed` |
| `device` | `device.online`, `device.offline`, `device.alert` |
| `lead` | `lead.qualified` |
| `deal` | `deal.won` |
| `ticket` | `ticket.created` |
| `approval` | `approval.requested`, `approval.granted`, `approval.rejected` |
| `evolution` | `execution.traced`, `evolution.pattern-shadow-complete` |
| `dev` | `dev.workflow-completed` |

## 10. External Producer Boundaries

These events are consumed by the repository runtime, but their producers are
external systems, gateways, schedulers, or deployment-specific integration
services. Wire producers only through HTTP or EventBus boundaries.

| Event type | Subscriber | Status |
|------------|------------|--------|
| `project.created` | requirement manager agent | Consumer implemented; producer is external or deployment-specific |
| `project.updated` | requirement manager agent | Consumer implemented; producer is external or deployment-specific |
| `sprint.started` | requirement manager agent | Consumer implemented; producer is external or deployment-specific |
| `sprint.completed` | requirement manager agent | Consumer implemented; producer is external or deployment-specific |
| `meeting.uploaded` | requirement manager agent | Consumer implemented; can also use `/agent/request` ingest |
| `pm.prd-ready` | coordinator | Consumer implemented; producer is a PRD generation boundary or deployment-specific workflow |

When implementing a new producer for these events, update this catalog, add
payload tests, and include migration notes if consumer behavior changes.

## Reviewed delivery lineage (additive version 1.0)

The reviewed Requirement Manager producer adds optional `company_id`,
`requirement_id`, `requirement_hash`, `goal_id` and `work_item_id` to
`SyncTaskNeedsDecomposePayload`; legacy Sync/PJM producers remain valid. The
stable RM event ID derives from the requirement ID and frozen command hash;
receipt and outbox insertion are one owner-local transaction. The trusted
operator review fixes the existing external project/wp IDs; no platform write
occurs at this boundary. Consumers use `wp_id` for the decomposition lifecycle,
not the optional Control Plane work-item ID.

PJM rejects a supplied foreign company before invoking the decomposition engine.
For reviewed requirements it retains `delivery_context` in the decomposition
result, includes that context in snapshot-bound approval, and forwards it in
`pm.tasks-ready-for-dev`. A persistence error aborts before a success event or
approval card. The same `metadata.trace_id` continues into Dev's durable local
workflow-log metadata; it is excluded from AgentForge workflow payloads. On
restart, Dev recovers that trace for QA requests, MR notifications and final
success/failure events. QA already propagates the incoming trace to acceptance
events. Trace linkage does not authorize automatic acceptance of a Goal.
