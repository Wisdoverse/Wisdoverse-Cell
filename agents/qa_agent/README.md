# QA Agent

Automated acceptance verification for AI-generated code. Wisdoverse Cell's 7th agent.

Canonical agent ID: `qa-agent`.
See [`docs/architecture/module-boundaries.md`](../../docs/architecture/module-boundaries.md) §2.5 for the bounded context catalog entry.

## Bounded Context

| Field | Value |
|-------|-------|
| Runtime owner | `agents/qa_agent/` |
| Owned tables | `qa_acceptance_*`, `qa_agent_event_outbox` |
| Aggregate root | `AcceptanceRun` (`core/domain/acceptance_run.py`) — requested/running/completed lifecycle aggregate with completion invariants and `AcceptanceRunCompleted` domain event |
| Value object | `AcceptanceVerdict` (`core/domain/acceptance_verdict.py`) — frozen dataclass with `__post_init__` validation, `from_summary()`, and `is_blocking` / `is_clean` properties |
| Vocabulary | `core/domain/acceptance_vocabulary.py` wraps the shared Published Language in `shared/core/qa_acceptance.py` with QA-domain names: `GATE_VALUES`, `L1_STATUS_VALUES`, `L2_STATUS_VALUES`, `FINDING_STATUS_VALUES`, `FINDING_LEVELS` plus gate/finding classification helpers |
| State machine | `AcceptanceRunStatus` models requested → running → completed transitions. The runtime still persists the completed projection only until QA needs durable in-flight runs. |
| Domain events | `AcceptanceRunCompleted` raised by the aggregate and translated to `qa.acceptance-completed` / `qa.gate-failed` integration events by the application use case. |
| ACL | `adapters/acceptance_request_acl.py` translates `code.committed` and `qa.run-requested` payloads into QA-local `QAAcceptanceRequestEnvelope`, `QARunRequest`, `GitLabMergeRequestContext`, and optional `OpenProjectWorkPackageContext` |
| Unit of work | `core/unit_of_work_ports.py` `QAUnitOfWorkFactory` |

## Ubiquitous Language

| Term | Meaning |
|------|---------|
| **Acceptance Run** | One execution of the acceptance framework against a specific target (`agent_name`, optional `mr_iid`, optional `diff_ref`). Triggered by `code.committed` or `qa.run-requested`. Identified by a `run_id`. |
| **Verdict** | The immutable outcome of an acceptance run, captured as the `AcceptanceVerdict` value object. Combines `l0_gate`, `l1_status`, `l2_status` outcomes. |
| **L0 / L1 / L2** | Acceptance check tiers. L0 is the merge-blocking gate; L1 is the warning band; L2 is informational. |
| **Gate** | The L0 decision (`PASS` / `FAIL` / `ERROR`) that determines whether the run blocks a merge request. |
| **Finding** | One observation produced by an acceptance check. Has `level`, `category`, `check`, `status`, optional `details` / `file` / `line` / `severity`. |
| **Blocking finding** | A finding whose `(level, status)` combination would fail the L0 gate. See `is_blocking_finding` in `acceptance_vocabulary.py`. |
| **Idempotency key** | A `trigger_event_id` recorded on the persisted run so a re-delivered trigger event does not produce a duplicate run. |

Cross-link to the company-wide vocabulary:
[`docs/overview/glossary.md`](../../docs/overview/glossary.md).

## Domain Model

QA models `AcceptanceRun` as the aggregate root for the run lifecycle.
The aggregate owns requested → running → completed transitions,
completion invariants, `AcceptanceRunCompleted`, and the event buffer
drained before the application layer stages `qa.acceptance-completed` /
`qa.gate-failed` integration events. The synchronous runner still
persists only the completed projection, but the application must create
the aggregate and its events before writing the database row.

**What is modeled**:

- `AcceptanceRun` (aggregate) — owns `run_id` identity, target shape,
  lifecycle transitions, non-negative counts/duration, blocking-finding
  selection, and the completion event buffer.
- `AcceptanceVerdict` (value object) — owns the rules for what
  constitutes a clean, warning, or blocking outcome.
- `acceptance_vocabulary` (constants + helpers) — wraps the shared
  QA acceptance Published Language and owns the QA-domain names for
  classification rules (`is_failing_gate`, `is_blocking_finding`,
  `is_warning_finding`, `is_informational_finding`).
- `QAAcceptanceRequestACL` (adapter ACL) — translates inbound
  source-system event payloads into QA-local request/context objects
  before core event use cases run acceptance.

If QA's run flow grows in-place transitions, the aggregate should be
extended with an explicit requested/running/completed state machine.

## Context-Map Relationships

Per [`module-boundaries.md`](../../docs/architecture/module-boundaries.md) §2.5:

- **Upstream / downstream**: Customer/Supplier to Dev Agent (consumes `code.committed`; emits `qa.acceptance-completed` and `qa.gate-failed`).
- **Conformist** to Control Plane on AgentRun / Approval / AuditEvent Published Language.
- **Anti-Corruption Layer** to GitLab / OpenProject context via `adapters/acceptance_request_acl.py`.


## Events

| Event | Direction | Description |
|-------|-----------|-------------|
| `code.committed` | Subscribe | Triggers acceptance on new code |
| `qa.run-requested` | Subscribe | Manual/Dev Agent triggered run |
| `qa.acceptance-completed` | Publish | Always — full report |
| `qa.gate-failed` | Publish | Only on L0 FAIL |

## API

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/v1/qa/run` | POST | Trigger acceptance run |
| `/api/v1/qa/runs` | GET | List run history |
| `/api/v1/qa/runs/{id}` | GET | Run detail |
| `/api/v1/qa/stats` | GET | Aggregated stats |
| `/health` | GET | Liveness |
| `/health/ready` | GET | Readiness |
| `/metrics` | GET | Prometheus |

## Configuration

| Env Var | Default | Description |
|---------|---------|-------------|
| `GITLAB_API_URL` | - | GitLab API base URL |
| `GITLAB_PROJECT_ID` | - | Numeric project ID for verified delivery |
| `GITLAB_QA_TOKEN` | - | Token that can read MR and repository data and write MR comments |
| `QA_RUNNER_TIMEOUT_SECONDS` | 120 | Runner subprocess timeout |
| `QA_FEISHU_WEBHOOK_URL` | - | QA-specific Feishu webhook |
| `QA_HIGH_SEVERITY_CHECKS` | - | Comma-separated L1 checks that trigger Feishu |

## Run scope and verdicts

For API and event requests, use a runtime ID from the [runtime catalog](../../shared/control_plane/agent_catalog.py).
QA also accepts underscore spellings and the legacy capability aliases in the catalog.
A non-Dev request without delivery metadata checks the runtime package in the QA environment.
For local CLI runs, use a source file or directory inside the checkout.

Delivery QA reads an open MR from the configured GitLab API and numeric project.
The source and target projects must both match that project.
A Dev request must include the expected full SHA, the project, and the MR IID.
QA binds the result to the original Dev QA request event ID.
A manual API request can inspect the provider's current MR head without a Dev event binding.
Its completion event keeps the MR IID in the receipt and omits the top-level MR IID.
Any supplied SHA, source branch, or file list must agree with GitLab.
Delivery QA accepts a full SHA in the commit field and uses provider tree data for the change scope.

QA compares the immutable base and head trees.
Every change must add or modify a regular Python file in the selected runtime package.
QA fetches and checks all regular Python files in that runtime at the verified head.
The pinned tree supplies project import paths and test-directory presence.
The installed runner and Ruff configuration control the checks.
A delivery run performs static L0 only, including when the request specifies `all`.
Use the [GitLab merge request API](https://docs.gitlab.com/api/merge_requests/#retrieve-a-merge-request) and
[repository API](https://docs.gitlab.com/api/repositories/) to inspect the provider data.

The pinned-source reader limits the tree inventory to 8,000 entries per revision.
It reads up to 256 Python files, 512 KiB per file, and 8 MiB total.
The run stores the checked paths in lexical POSIX order with their Git blob IDs and SHA-256 hashes.
The completion event includes the verified binding, file count, and report and manifest digests.
Read the full evidence in `GET /api/v1/qa/runs/{run_id}`.
Static L0 covers the verified Python package.
Business acceptance also requires the applicable runtime, approval, and outcome evidence.

An unverified or unsupported delivery produces `ERROR`.
Unverified completions omit the outer MR IID, project ID, and commit SHA.
The QA run keeps the request identifiers for audit.
The report sets `source_retryable` when GitLab revisions or source reads are temporarily unavailable.
For Dev requests, this diagnostic includes the original `qa_trigger_event_id`.
A replay of the same event returns its stored result.
A failed transaction leaves the request pending for broker redelivery.
Source reads can repeat before a commit. A replay after commit uses the stored
receipt and skips the source reads and notifications.
A checker failure records an L0 `ERROR` diagnostic.
Runner durations must be finite and non-negative. A verified delivery report
that cannot be sealed as strict JSON follows the existing unverified
`ERROR` path. Once the runner recovers, request a fresh QA handoff for that
delivery. If result validation rejects the duration, QA saves no receipt
or completion event. Recovery then depends on broker redelivery and a valid
runner report, or a new direct API run.
A replay of a historical delivery verdict without a checked binding returns `ERROR`.
The historical row remains available for audit.
After GitLab recovers, use Dev's `refresh_qa_handoff` command to request QA on the same head.
Dev stages a new trigger and preserves the task's code rework budget.
For a manual inspection, submit a new API run after GitLab recovers.

### Deployment order

1. Deploy the Dev consumer that validates the project, MR, head, and trigger receipt.
2. Verify that Dev rejects historical completions without a verified receipt.
3. Enable verified source QA after the Dev checks pass.

Keep the Dev receipt checks active during QA rollback. Historical completions can
still arrive from a pending outbox row or a broker redelivery.

Use `--diff` to limit a local run to changed Python files within the target.
The runner reads the current checkout.
Use a local Git revision as the base.
If you specify a range, its right revision must resolve to the checked-out commit.
Use `--format both` to include Markdown in JSON from the same check results.

L0 reports `PASS` after source checks run without a blocking finding or execution error.
Missing files, invalid diffs, and skipped L0 checks cannot produce a passing verdict.
An L0 finding returns `FAIL` and exit code 1.
A scope or execution error returns exit code 2.
A valid L1-only or L2-only CLI run returns exit code 0 and records L0 `ERROR`.
Treat local checks as diagnostic evidence for the selected checkout.
Business acceptance requires evidence from the immutable delivery revision.

## Development

```bash
# Run locally
make qa-dev  # uvicorn --reload on port 8014

# Run tests
pytest agents/qa_agent/tests/ -v

# Self-acceptance
python .acceptance/runner.py --target agents/qa_agent --level all
```

Real-child acceptance runner tests use the production default runner budget
(120 seconds). The unit timeout test injects expiry and verifies the configured
deadline, process kill, and cleanup without waiting for wall-clock time.
The verified-source restart test keeps the production handler and reclaim
budgets. After the failed consumer shuts down, it ages the same pending
Redis entry so the replacement can reclaim it without waiting several minutes.

## Architecture

```
code.committed → QAAgent.handle_event()
                      ↓
              AcceptanceRunnerService (subprocess: .acceptance/runner.py)
                      ↓
              QAReportStore (persist to PostgreSQL)
                      ↓
              QANotifier (EventBus + Feishu + GitLab MR)
```

Port: 8014 | Redis DB: 5
