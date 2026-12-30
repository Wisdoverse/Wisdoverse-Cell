# Testing Strategy

Last updated: 2026-12-27

Status: Foundation document.

This document defines the testing contract for the backend. It is binding for
every PR that touches backend code. The strategy maps the senior-architect
brief's 10-item list to the current repository layout, and adds rules for
mocking, data, and CI gates.

The authoritative test surface today is documented in:

- `tests/` (cross-cutting tests)
- `tests/unit/test_architecture_boundaries.py` (executable architecture
  rules; 7240 LOC, architecture-boundary rule families)
- `agents/*/tests/` (service-local tests)

---

## 1. Test Pyramid

```text
                 ┌────────────────────────┐
                 │   E2E (golden paths)   │   slow, few
                 ├────────────────────────┤
                 │   Contract (HTTP/Event)│
                 ├────────────────────────┤
                 │   Integration (DB,     │
                 │   external mocks)      │
                 ├────────────────────────┤
                 │   Use-case (ports      │
                 │   mocked)              │
                 ├────────────────────────┤
                 │   Domain unit (pure)   │   fast, many
                 └────────────────────────┘
```

Aim for many fast tests at the bottom; few slow tests at the top. CI's
default regression gate is the union of domain unit + use-case +
contract + selected integration tests. Full e2e runs on release branches.

---

## 2. Test Types and Targets

### 2.1 Domain Unit Tests

- Location: `agents/<a>/tests/unit/domain/`.
- Purpose: verify aggregate invariants, value object equality, FSM
  transitions, domain error raising.
- Requirements:
  1. Pure Python. No I/O. No DB. No HTTP.
  2. No mocks. Use real domain objects.
  3. Cover every state-machine transition (allowed + illegal).
  4. One test file per aggregate.

AgentRun coverage enumerates all 216 two-step sequences across all starting
statuses and transition targets. A pending run may start,
fail before execution, or be cancelled. A running run may succeed, fail, time
out, or be cancelled. Finished runs reject later transitions. An AgentRun
rejects a transition to its current status. The tests retain the pre-start
failure edge. [AgentRun test](../../shared/control_plane/tests/test_agent_run_aggregate.py)
[fe938b7](https://github.com/Wisdoverse/Wisdoverse-Cell/commit/fe938b74ea16b96167005cd92ef33873ccd0364d)

ApprovalRequest coverage enumerates all 125 two-step sequences. Only a
pending request can become approved, rejected, expired, or cancelled.
Repeating the current status is a no-op. Both tests check state after each
attempt and drain the ordered event list after the second attempt. Rejected
attempts preserve the record and any previously queued events.
[ApprovalRequest test](../../shared/control_plane/tests/test_approval_request_aggregate.py)

Run `make test-lean` to check the [formal models](../../proofs/README.md) against Python examples.
The state machine proofs bound events over arbitrary finite traces.
QA completion prepares its event before updating the run.
A failed copy leaves the run available for another completion attempt.

### 2.2 Use-Case Tests

- Location: `agents/<a>/tests/unit/use_cases/`.
- Purpose: verify orchestration, transaction boundary, port interactions,
  emitted events.
- Requirements:
  1. Mock at the port boundary only (`*_ports.py`).
  2. Assert the sequence of port calls; assert the events written to the
     fake outbox.
  3. Cover happy path + at least one failure path per port.

The delivery handoff regression crosses all eight work-item statuses and
the legacy `done` value with all eight combinations of company and goal
matches across the two replies. Separate cases change or omit each returned
resource ID, vary the status field and replace each object with a different
JSON type. The HTTP adapter runs against a mock transport. A rejection must
leave both the receipt store and the event queue empty.
[Handoff test](../../tests/unit/test_delivery_handoff.py)
[0477f53](https://github.com/Wisdoverse/Wisdoverse-Cell/commit/0477f535f4867337f0059383d21e020f9621efaf)

### 2.3 Repository / Store Integration Tests

- Location: `agents/<a>/tests/integration/db/` or `tests/integration/db/`.
- Purpose: verify SQL against real Postgres.
- Requirements:
  1. Real Postgres in CI (testcontainers preferred).
  2. No mocking of SQLAlchemy.
  3. One test per store method.
  4. Transactions are explicit; tests assert rollback on error.

QA, PJM, and requirement-manager repository fixtures create a private schema
for each test. The requirement-manager E2E database fixture uses the same
isolation. Give the fixture role `CONNECT` and `CREATE` on the test database.
The migration job runs these fixtures before checking the migrated QA server
defaults in `public`.

The [execution tests](../../tests/control_plane/test_execution_governance.py) switch an agent between process and HTTP after a run starts.
They check pause, resume and terminate with the saved adapter, the start audit or both.
A fresh SQLite session checks the original lease, owner, run, stored action and requesting operator.
The poll result alone cannot distinguish a termination request from a lost lease.
Each refusal preserves the previous action without recording a control request.
These checks stop at the store. They do not signal a live process.

The [close replay test](../../tests/control_plane/test_outcome_acceptance.py)
checks 12 sequential retries across completed, failed, and cancelled work
items. Each retry independently keeps or changes the original actor and
reason. The test checks the committed status, timestamp, and original audit
entry through the SQLAlchemy store on SQLite. The PostgreSQL test in the
same file covers concurrent review and close.

The [native delivery tests](../../tests/control_plane/test_parent_delivery.py)
extend the review replay checks from `039beb8` to persisted artifact identity.
SQLite and PostgreSQL exercise all eight artifact types with PJM, Dev and an absent creator.
Each phase varies only these fields on the original artifact, leaving the evidence hash intact.
Only a PJM walkthrough passes delivery lookup, first acceptance, identical replay and closure.
For each invalid pair, the tests compare saved work, review records and audit identifiers before and after the request.

The [execution tests](../../tests/control_plane/test_execution_governance.py) make SQLite reject the final `execution.denied` audit.
The failed transaction must leave no pending approval, heartbeat review link, work status change, audit or pending event.
On retry, the runner raises `AgentWakeupError` with status code 403 and records one approval and both execution audits.
Neither attempt may start an executor or reserve budget.

### 2.4 API Contract Tests

- Location: `tests/contract/http/<runtime>/`.
- Purpose: verify HTTP request and response shape per route.
- Requirements:
  1. Each public route has at least one request + one response snapshot.
  2. OpenAPI snapshot per agent committed under
     `docs/api/openapi/<runtime>-v1.json`.
  3. Snapshot diffs are part of PR review.
  4. Tests cover the documented error envelope (code, message, trace_id,
     `X-Error-Code`, `X-Trace-ID`).

The [command rollback tests](../../tests/control_plane/test_api.py) inject a commit failure after the database flush for company, goal and work item creation.
An unrelated commit on the same session must leave the failed entity, its audit and any outbox entry absent.
A fresh reader checks the retry and its recorded effects.

The [template import tests](../../tests/control_plane/test_company_template_routes.py) vary 11 required fields across 12 invalid requests.
Each request must return 422 and preserve the row counts in five tables. A corrected retry must succeed.
The [field tests](../../shared/control_plane/tests/test_company_template.py) isolate blank values from reference checks.

### 2.5 Message Consumer Tests

- Location: `tests/contract/events/<runtime>/`.
- Purpose: verify each consumer handles the published payload shape and is
  idempotent.
- Requirements:
  1. One producer test per integration event (asserts payload matches the
     Pydantic model in `shared/schemas/event_payloads.py`).
  2. One consumer test per (consumer × event_type).
  3. Idempotency test: same `event_id` consumed twice yields the same
     observable state.

### 2.6 Migration Tests

- Location: `tests/integration/migrations/`.
- Purpose: verify Alembic up and down on a clean database.
- Requirements:
  1. CI runs `alembic upgrade head` and `alembic downgrade base` against a
     test database.
  2. Tests assert that no migration leaves orphan data.
  3. Per-runtime migration directories (after Stage 4) each get their own
     up/down test.

### 2.7 Critical Flow E2E Tests

- Location: `tests/e2e/`.
- Purpose: end-to-end golden paths (meeting → requirement → PRD →
  decomposition → delivery → QA).
- Requirements:
  1. One golden-path test per quarter, minimum.
  2. Per-runtime smoke: `/agent/<id>/request` accepts a wakeup and returns
     a valid response.
  3. Uses real services in a docker-compose test stack.

Run `make docker-test` for the [gateway smoke suite](../../tests/integration/test_docker_integration.py).
Compose builds the Rust gateway and unified agents image.
It migrates PostgreSQL and starts Requirement Manager, Redis and an isolated runner.
The runner mounts only the smoke module. The command fails if the runner fails.
The default test project is `wisdoverse-cell-smoke`.
Set a unique `COMPOSE_PROJECT_NAME` for concurrent runs. The Make target adds the `-smoke` suffix.
Remove only that test project after inspecting its results.

The seven checks cover both health endpoints, a live gRPC health call, two callback checks, a requirement list and statistics.
Gateway readiness must report a healthy Requirement service with a version.
The statistics check requires HTTP 200 from `/api/v1/stats` and verifies the counts.
The unsigned Feishu challenge uses a test gateway with signature verification disabled.
WeCom expects HTTP 503 without verification settings.
For a separate gateway with synthetic WeCom settings, set `INTEGRATION_WECOM_VERIFICATION_MODE=configured` in the runner.
That check expects HTTP 403 for its invalid signature.

The [gateway component tests](../../rust/gateway/src/routes.rs) send signed Feishu and encrypted WeCom confirmations to a recording gRPC service.
Each duplicate pair produces one command and one recorded reply.
Live platform delivery requires separate evidence.

### 2.8 Regression Tests

- Location: beside the related unit/use-case test.
- Purpose: ensure every fixed bug stays fixed.
- Requirements:
  1. Every bugfix PR adds a regression test that fails before the fix and
     passes after.
  2. The test name references the issue or PR number.

### 2.9 Mocking Strategy

- Mock at the port boundary only. Never mock SQLAlchemy, httpx, or other
  framework primitives directly.
- Mocks live in `tests/fakes/` or beside the test file, never inside the
  production package.
- Mocking the LLM Gateway is allowed; mocking individual provider SDKs
  (`anthropic.*`, `openai.*`) is forbidden — go through the gateway port.
- In [gateway unit tests](../../shared/tests/test_llm_gateway.py), isolate usage counters from Redis.
  A simulated model response can still trigger a background counter update.
  For retry tests, record the requested delays with jitter set to zero.
  Check the attempts on each model and count one breaker failure per exhausted call.

### 2.10 Test Data Strategy

- Factories live under `tests/factories/`.
- Use deterministic IDs from `shared.core.ids` to keep snapshots stable.
- Per-test isolation: each test gets its own DB transaction and rolls back
  on teardown.
- No production data in fixtures. No real secrets, tokens, or PII.


### 2.11 Test Isolation

- Scope optional SDK stubs to fixture imports. Restore the original module entries when the import completes.
- Give each HTTP test its own rate-limit identity and connection. Let Redis expire the test's keys.
- Use a test-local logger for event assertions. Restore the original logger during teardown.
  A cached logger can keep its original processors after a test replaces the global configuration.
  The [outbox checks](../../tests/unit/test_outbox_dispatcher_plugins.py) capture structured fields on each delivery or dispatcher instance.

---

## 3. Architecture-Boundary Tests

`tests/unit/test_architecture_boundaries.py` is the executable form of the
architecture rules. Treat it as a first-class test, not infrastructure.

- New boundary rules ship with new assertions in this file.
- The file must stay readable. Group assertions by rule category and keep
  comments concise.
- Failures in this file block merge regardless of which agent caused them.

### Runtime outbox dispatchers

Run `make test-public` to check outbox reconstruction across 16 metadata combinations.
The migration job also checks all four combinations of omitted and supplied QA JSONB fields.
The [delivery field evidence](../evidence/roadmap-engineering-baseline-2026-12-01.md#persisted-delivery-fields) describes the tested values and failure controls.

The shared dispatcher schedules calls to each runtime's own outbox operation.
The [dispatcher tests](../../tests/unit/test_outbox_dispatcher_plugins.py)
check the ten service app registrations, their dispatch methods, and the shared
health and metrics contract through the runtime factory.

| Transition | Expected observation |
|---|---|
| Before startup | The dispatcher health is `down`. |
| Missing dispatch method | The dispatcher reports `dispatcher_not_available` and waits for the next tick. |
| Dispatch raises | Health and error metrics use the exception class. The duration records the failed attempt. |
| Dispatch succeeds | Health reports the returned counts. Outcome counters advance by the nonzero counts. |
| Task exits | The dispatcher health is `degraded`. |

A tick resolves the method from `runtime.agent` before dispatch. The
lifecycle test adds the method through a replacement agent after the first
tick. Caching the original agent would prevent recovery.

The [PostgreSQL receipt tests](../../tests/integration/test_outbox_delivery.py) check both late-result orders across 12 outbox implementations.
They compare each staged row with its original event after reopening the session.
The cases distinguish retry counts from delivery attempts, trace IDs from correlation IDs and JSON numbers from booleans.
They compare all stored fields and pending IDs after rollback, retry and publication.
The cases vary pending timestamps and query limits. Equal timestamps sort by event ID.
The tests also check staging return values and error lengths around the 1,000-character limit.
The shared SQLAlchemy repository uses each runtime's model and session.
Two Channel transactions also compete on one pending event after loading the original attempt count.
The [HTTP confirmation case](../../tests/integration/test_requirement_delivery_handoff.py) delays a failed publication until a second dispatcher publishes through Redis.
It checks the response, persisted receipt, Redis stream entry and next dispatch.
Run `make test-roadmap` with isolated PostgreSQL and Redis services.

### Bitable decisions

The [approval tests](../../tests/integration/test_bitable_approval.py) use disposable Redis and the real card renderer and HTTP routes.
Provider calls, operation logs and denial tracking use test doubles.
The tests cover both operations, expiration, repeated delivery, changed member mappings and competing decisions.
The [gateway tests](../../rust/gateway/src/routes.rs) check signed callbacks and both credentials with local HTTP endpoints.

### PJM decomposition replay and retry

The architecture check verifies the dependency on the PJM domain policy.
Public workflow cases verify that blocked replays preserve existing records.
Retry checks status and native handoff lineage before and after the
OpenProject read. Both denial paths preserve the row and stage no event.
[PJM workflow tests](../../agents/pjm_agent/tests/test_decomposition_approval.py)

The PostgreSQL acceptance case makes two retries of a pre-write failure wait on the same row.
Both read OpenProject before locking the row again.
Only one transaction can reserve a retry ID and stage its event. The other preserves the reservation.
The [PostgreSQL delivery tests](../../tests/integration/test_requirement_delivery_handoff.py) exercise delayed intake, rejection, failed replacement and competing operator recovery after publication.
They check the old decision, new review, outbox records and absence of additional provider writes.
Two cases lose the approval reply after commit, rotate the delivery ID and restart PJM.
The replacement uses the same plan and approval without another model call.
The tests change the company, OpenProject destination and approval requirement between attempts.
They check that neither a worker nor the recovery command can move a reservation to another scope.
They also reject or expire an approval after a lost reply.
Ordinary intake preserves the failure. An explicit retry creates one fresh proposal and approval without sending work to Dev.
The [approval tests](../../tests/control_plane/test_approval_gate.py) race two PostgreSQL sessions on one approval ID.
Matching requests share a receipt. A boolean and an integer in the same metadata field represent different requests.
The [runtime checks](../../tests/unit/test_runtime_timeout.py) separate a retry deadline from shutdown and ordinary dead-letter handling.
The native uncertain-write case verifies that replay and retry preserve provider IDs and issue no additional creates.

For non-native work, the same suite drives the authenticated PJM routes with a single database connection.
It checks plan identity, competing human decisions, type availability, lost acknowledgements and recovery after a local commit fails.
The [writer tests](../../agents/pjm_agent/tests/unit/test_openproject_write_workflow.py) exercise the confirmed prefix, outstanding marker and final outbox commit.
One PostgreSQL case pauses the original sender immediately after its first reservation commits.
An early retry must leave that reservation intact. The sender then creates all three children and dispatches once.
The [OpenProject evidence](../evidence/pjm-approved-writes.md) identifies the conditions required for safe recovery.

---

## 4. Coverage Targets

- Domain unit: 100% of state transitions covered.
- Use-case: each use case has at least one happy-path test and one failure
  test per declared failure mode.
- Contract: every route + every integration event covered.
- Repository: every store method exercised by at least one integration
  test.
- E2E: at least one golden path per business flow.

Line coverage is not the gate; transition and contract coverage are.

---

## 5. CI Gates

The [CI workflow](../../.github/workflows/ci.yml) runs Ruff, type checks, dependency checks,
`make test-public`, `make test-roadmap` and selected broker tests.
The migration job requires PostgreSQL acceptance and a clean Alembic round trip.
The workflow also checks the gateway, agent image, frontend and browser flows.
CodeQL runs separately.

Run `make test-python-full` for the wider Python regression suite.
Check the OpenAPI snapshot diff when a public HTTP contract changes.
Keep deployment checks, real-provider tests and business acceptance separate.

---

## 6. Performance and Load Tests

- `make load-smoke` runs a k6 smoke (10 VUs) against the gateway. Use it
  before release.
- Per-route P95/P99 SLOs are tracked in the observability dashboard
  (see [`observability-guidelines.md`](./observability-guidelines.md)).
- Load tests are not part of the default regression gate.
- The [intake benchmarks](../evidence/requirement-intake-recovery.md#http-measurements)
  also run as correctness checks with timing disabled in the PostgreSQL job.
  The job rejects missing or skipped cases.

---

## 7. Forbidden Patterns

- Mocks at the SQLAlchemy or httpx level.
- Tests that depend on real external services (Feishu, GitLab,
  OpenProject) in the default regression gate.
- Tests that reuse fixtures across files without an explicit factory.
- Tests asserting on log strings as the primary contract — use structured
  events or function return values instead.
- Hand-written contract tests when an OpenAPI snapshot would do the same
  job.

---

## 8. Maintenance

When this document changes:

- Update `docs/guides/agent-development.md` testing section.
- Update CI workflow files in `.github/workflows/` if a new gate is
  introduced.
