# PJM Agent

Real business runtime agent for project management. Decomposes confirmed
requirements into delivery-ready work items, prepares approvals, surfaces
project reports and alerts.

Canonical agent ID: `pjm-agent`.
See [`docs/architecture/module-boundaries.md`](../../docs/architecture/module-boundaries.md) §2.3 for the bounded context catalog entry.

## Bounded Context

| Field | Value |
|-------|-------|
| Runtime owner | `agents/pjm_agent/` |
| Owned tables | `pjm_agent_*` (decomposition records, alert log, config cache, event outbox) |
| Aggregate root | `Decomposition` (`core/domain/decomposition.py:58-108`) |
| State machine | `core/domain/lifecycle/decomposition_lifecycle.py:45-52` `VALID_TRANSITIONS` table; `Decomposition.transition_to()` enforces and raises `InvalidDecompositionTransitionError` on illegal moves |
| Domain events | `DecompositionStatusChanged` raised by aggregate; drained by use case and persisted to outbox |
| Unit of work | `core/decomposition_ports.py` `PJMDecompositionTransaction` Protocol (explicit transaction boundary) |

## Ubiquitous Language

| Term | Meaning |
|------|---------|
| **Decomposition** | Breaking one confirmed Requirement (work item) into one or more delivery-ready sub-items. Modeled as an aggregate keyed on `wp_id` (OpenProject work-package ID). |
| **Work Package** (`wp_id`) | The OpenProject identifier for the unit of delivery. PJM maintains a `Decomposition` per `wp_id`. |
| **Decomposition state** | `pending → writing → approved` (or `write_failed`, `failed`, `rejected`). Each transition is FSM-enforced and emits a `DecompositionStatusChanged` event. |
| **Approval preparation** | The step where a Decomposition is queued for human-in-the-loop approval (per `architecture-principles.md` §4 human gates) before it reaches Dev / QA. |
| **Alert** | A reportable condition (overdue task, decomposition failure, sync conflict). Logged to `pjm_agent_alert_log` and published via `pm.alert-triggered`. |
| **Config cache** | Per-project decomposition prompt / threshold configuration; refreshed lazily and stored in `pjm_agent_config_cache`. |

Cross-link to the company-wide vocabulary:
[`docs/overview/glossary.md`](../../docs/overview/glossary.md).

## Consistency Rules

- PJM keeps one meaningful `Decomposition` per `WorkPackageId`.
- Ordinary intake can replace only an unreserved pre-write failure.
- A rejection stands until an operator requests another review.
- An explicit retry reserves one event ID and retains the old decision until PJM saves the new proposal.
- Delivery and operator recovery must match the reserved company, OpenProject destination, child types and approval settings.
- With Control Plane approvals enabled, PJM saves the retry plan and approval ID before requesting review.
- If the OpenProject subject is blank, the approval reason identifies the work package by ID. The retry event retains the original subject.
- PJM preserves the original delivery trace across retries. It applies the approval model's whitespace rules only when checking the receipt.
- Retry recovery refuses padded, empty or overlong owner IDs. It also refuses traces longer than the outbox limit of 64 characters.
- Redelivery reuses that plan and ID. A retry receipt never authorizes an OpenProject write.
- Follow [retry recovery](../../docs/runbooks/product-governance.md#recover-an-exhausted-pjm-retry) if the broker exhausts delivery.
- Each non-native review names one `proposal_id`. The review binds the plan, owner, destination and source context.
- PJM saves each create marker before it sends the request to OpenProject.
- Recovery checks the saved receipts and the original approval. It never repeats an uncertain create.
- PJM commits `approved`, the completion event and the Dev event together. Dev receives the confirmed OpenProject task IDs.

See the [recovery procedure](../../docs/runbooks/product-governance.md#recover-an-approved-pjm-write) for old records and uncertain results.

`DecompositionWorkflowPolicy` controls intake and requeue.
`OpenProjectWritePlan` orders the approved work. `OpenProjectWriteProgress` records the confirmed IDs and the outstanding marker.

## Context-Map Relationships

Per [`module-boundaries.md`](../../docs/architecture/module-boundaries.md) §2.3:

- **Upstream**: Customer/Supplier to Requirement Manager (consumes `requirement.*`) and Coordinator (consumes `decomposition.request`).
- **Downstream**: Customer/Supplier to Dev Agent, QA Agent, and Sync capability (emits `decomposition.*` events).
- **ACL** to OpenProject through the PJM writer. Sync owns the Bitable projection.
- **Conformist** to Control Plane on AgentRun / AuditEvent Published Language.

## Events

| Event | Direction | Description |
|-------|-----------|-------------|
| `sync.completed` | Subscribe | Sync run finished (consumes for progress / re-trigger) |
| `analysis.risk-detected` | Subscribe | Risk signal from Analysis capability |
| `chat.pm-query` | Subscribe | Operator query routed via Channel Gateway |
| `sync.task-needs-decompose` | Subscribe | Sync flagged a work package needing decomposition |
| `coordinator.dispatch` | Subscribe | Cross-boundary dispatch envelope from Coordinator |
| `pm.alert-triggered` | Publish | Project alert (overdue, failed, drift) |
| `chat.pm-response` | Publish | Reply to operator query |
| `pm.decomposition-failed` | Publish | Decomposition could not be produced |
| `decomposition.*` | Publish | Decomposition lifecycle integration events |

Event payloads live in `shared/schemas/event_payloads.py`; the Event Catalog at
[`docs/guides/event-catalog.md`](../../docs/guides/event-catalog.md) is the
authoritative list.

## API

See [`docs/guides/api-reference.md`](../../docs/guides/api-reference.md) for the operator-facing PJM REST surface (decomposition, reports, alerts).

## Development

```bash
pytest agents/pjm_agent/tests/ -v
```

## Architecture

Layered per `architecture-principles.md`:

```
api/        FastAPI routers — thin handlers
app/        create_agent_app() wiring + outbox dispatcher plugin
core/
  application_facade.py — composes use cases for the service shell
  domain/   Decomposition aggregate + state machine
  *_use_cases.py — orchestration only; depends on ports
  decomposition_orchestrator.py — multi-step workflow composition
  *_ports.py — outbound port interfaces
db/         SQLAlchemy stores; returns domain models
adapters/   External SDK / HTTP clients (e.g. Feishu cards)
service/    BaseAgent subclass
models/     Pydantic DTOs
```

DDD compliance: see
[`docs/architecture/ddd-compliance-audit.md`](../../docs/architecture/ddd-compliance-audit.md) §4.3.

## Native Parent Delivery

The control plane calls `GET /api/v1/pm/decompose/{wp_id}/delivery` with
`company_id`, `goal_id`, `work_item_id` and `intake_run_id`. An optional
`delivery_run_id` narrows the lookup to the run already claimed by PJM.
The route returns 404 for a lineage mismatch. Both delivery routes require
`X-Internal-Key`, the runtime's usual `X-API-Key`, and the control plane's
`X-Delivery-Release-Key`. A missing release credential configuration
disables access.

The projection moves from `pending_approval` to `ready_for_release` when a
human approves the exact WBS in the control plane. Rejected approvals
produce `rejected`. The control plane first reserves the delivery budget and
persists its run, then sends the same selectors, including `delivery_run_id`,
and `wbs_approval_id` to `POST /api/v1/pm/decompose/{wp_id}/delivery/release`.
PJM checks the approval against the WBS content, parent, project and intake.
The legacy approve and reject operations refuse native decompositions.

PJM claims the release under a row lock before writing to OpenProject. A
repeat of the same claim reads its progress, while another run conflicts
with it. `writing` means the claim exists without a committed task roster.
`released` includes the actual provider task IDs in `child_wp_ids` and the
committed outbox identity in `dev_handoff_event_id`. The event preserves
the intake context and adds the OpenProject project ID, WBS approval ID, and
delivery run ID. PJM commits the frozen event and the outbox entry together.
The projection uses `reconciliation_required` for ambiguous writes and
historical rows that lack the evidence required by this contract. A restart
or repeat request never automatically repeats an ambiguous provider write.
