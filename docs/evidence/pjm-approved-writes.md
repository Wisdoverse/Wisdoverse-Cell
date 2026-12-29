# PJM approval and recovery

On 2026-12-25, the M2 checks followed an approved plan through OpenProject to the Dev handoff.
The parent work package was already present. The scenarios used synthetic plans and reviewers.
The [operator procedure](../runbooks/product-governance.md#recover-an-approved-pjm-write) covers upgrade and recovery.

## Reproduced failures

The starting revision was [71b11c2](https://github.com/Wisdoverse/Wisdoverse-Cell/commit/71b11c28e8fd25a206fd73fc329e631242767cc7).
The authenticated PJM route used PostgreSQL, Redis and an HTTP provider fixture.

| Input | Observation before the change | Required result |
|---|---|---|
| OpenProject returned task ID `3115` | Dev received `20001`. | Use the confirmed task ID. |
| The provider refused the task with HTTP 422 | The route reported success and released a task. | Report incomplete work and withhold the Dev event. |
| The provider committed the task and returned HTTP 503 | The writer submitted the task twice. | Read the matching receipt before continuing. |
| The database pool allowed one connection | Approval returned HTTP 500 before any create. | Release the PJM connection before approval or provider calls. |

## Assignee checks on 2026-12-30

At `8dbda924`, PJM could release a task with an unverified assignee.
The local HTTP fixture returned a different user, a null link, no assignee or a numeric link.
We tried each result on creation, on a read after a short reply and on recovery after a lost reply.
Eight approvals released work immediately. Four retries released work after a restart.

The updated writer held all 12 cases. Two retries per case left the marker intact and sent no new create request.
After the fixture restored the requested user, PJM completed the original plan with one Dev event per case.
A short reply followed by a matching read also succeeded.

The [recovery test](../../tests/integration/test_requirement_delivery_handoff.py) changes the assignee on a confirmed story while a child awaits reconciliation.
The [writer tests](../../agents/pjm_agent/tests/unit/test_openproject_write_workflow.py) cover direct tasks and omitted assignments.
The checks used PostgreSQL, Redis and an HTTP fixture. They cannot detect an external edit after the last read.

## Dev release boundary

On [e2377f1](https://github.com/Wisdoverse/Wisdoverse-Cell/commit/e2377f16cb050f4438c9055bda6f8974589da657), a Coordinator decision could launch work after a rejected proposal.
The reproduction used a synthetic decision, PostgreSQL, Redis Streams and a local Forge HTTP fixture.
Reclaiming the unacknowledged event exercised the same handler after a simulated consumer loss.

| Input | Observed on the starting revision | Required outcome |
|---|---|---|
| Coordinator release with a valid child | One workflow started. | No planning, task row or Forge request. |
| PJM batch with one valid child and one missing ID | Two workflows started, including one for the parent. | Reject the whole batch. |
| PJM release with one valid child, delivered twice | One workflow started. | Retain one task, one start and the original trace. |
| A verified provider ID of 2,147,483,648 | PJM reported approval. | Hold the write for reconciliation. Dev stores signed 32-bit IDs. |
| A task title with 201 characters | PJM accepted a plan that Dev could not store. | Reject the plan before any create request. |

The [replay cases](../../tests/integration/test_dev_qa_delivery.py) check recorded task IDs, planning calls, workflow logs and HTTP requests.
All three cases passed on Redis Streams. A separate local JetStream run used the same inputs and assertions.
The JetStream consumer disconnected before acknowledgment. Its replacement received one redelivery per case.
Only the valid PJM child started a workflow. The other cases made no Forge requests.
The [writer cases](../../agents/pjm_agent/tests/unit/test_openproject_write_workflow.py) cover the largest valid ID and a 200-character title.
The [native checks](../../agents/dev_agent/tests/unit/test_event_use_cases.py) preserve the hash of each original task before defaults.
An active write with an oversized ID stops for reconciliation. A completed release remains readable without another write.
These checks assume trusted broker publishers. They cannot establish the provenance of a historical PJM event.
Follow the [upgrade procedure](../runbooks/product-governance.md#upgrade-the-approval-path) before replaying retained work.

## Authenticated decisions

The router alone accepted the internal key. The full PJM application also required an API key.
Before the client fix, the Python request returned HTTP 401 and the Rust gateway could not approve or reject a proposal.

The local test sent a Python client request and signed Feishu callbacks through a compiled Rust gateway.
Both approval paths completed three creates and committed one Dev event each.
Rejection and a stale proposal created no children. A lost acknowledgement left the plan in `write_failed`.
None of these three paths released a Dev event.
The [HTTP tests](../../tests/integration/test_requirement_delivery_handoff.py) also remove each credential separately and require HTTP 401 before any create.

## Local OpenProject

The disposable instance ran OpenProject 18.0.3 on loopback.
Its projects used type `6` for User story and type `1` for Task.
A request for an unavailable type returned HTTP 201 and created a Task with type `1`.
The receipt check detected the substitution. The subsequent type check prevented that request.
The [work package API](https://www.openproject.org/docs/api/endpoints/work-packages/) supplied child links and the raw description.

The test used the PJM router, one PostgreSQL connection, a Control Plane approval, Redis and the real provider client.
For each lost acknowledgement, the client discarded the second successful create response.
A new PJM agent and HTTP client then reused the database and provider.
The test checked the project collection, the PJM record, the committed event ID and the Redis queue.

| Plan | Provider child IDs | Dev task IDs | Result |
|---|---|---|---|
| Unavailable types | None | None | No child request or pending marker |
| One story and one task | 48, 49 | 49 | Approved |
| Same shape with lost acknowledgement | 51, 52 | 52 | Incomplete, then approved after recovery |
| Two direct tasks | 54, 55 | 54, 55 | Approved |
| Two direct tasks with lost acknowledgement | 57, 58 | 57, 58 | Incomplete, then approved after recovery |

Each successful case committed one Dev event. A stale proposal ID returned HTTP 403 before any child request.
The local run did not use a live Feishu tenant, paid inference, a production project or a business reviewer.
The [browser scenarios](../../frontend/e2e/native-requirement-intake-real-api.spec.ts) use separate loopback providers.

## Why recovery preserves the approved prefix

Assume one authoritative PostgreSQL row per parent and one provider effect per accepted POST.
Assume stable provider IDs, complete reads and no external edits to the markers or child links during reconciliation.

1. A human decision for the current plan commits an empty list of confirmed IDs and no marker.
2. With no marker, one locked update can reserve the next position. Only the successful caller may issue that POST.
3. Other callers can look up the marked child. A failed lookup leaves the sender's reservation intact.
4. A verified receipt appends one distinct ID and clears the marker in the same transaction. A stale save cannot replace a longer prefix.
5. Induction over the ordered plan gives at most one PJM create request per position. Task positions select their parent from the confirmed prefix.
6. Only a complete prefix permits the final transaction. The state, completion event and Dev event commit together. The terminal state blocks another release.

The proof concerns logical events. A broker can deliver the same event more than once.
A crash after reservation but before transmission can leave a marker with no provider result.
An accepted request with an invisible result can leave the same evidence.
Repeating the create in the second case can produce two children, so recovery waits for evidence in both cases.
An externally copied marker or an incomplete collection can defeat identification. Operators must retain the original audit evidence.

A concurrent retry exposed a separate race. The original sender had committed the marker and had yet to send its POST.
The retry saw no child and changed the row to `write_failed`. The sender then stopped with zero creates.
Only the sender can record a failed create. A retry that confirms an existing child still prevents another create.

The [writer property](../../agents/pjm_agent/tests/unit/test_openproject_write_workflow.py) covers all 36 acknowledgement-loss subsets for two direct tasks and a five-position work breakdown.
The second plan repeats task titles across two stories.
The [database and HTTP cases](../../tests/integration/test_requirement_delivery_handoff.py) exercise races, missing types, uncertain writes, rollback and lost commit acknowledgements.
Run `make test-roadmap` with isolated `TEST_DATABASE_URL` and `TEST_REDIS_URL` services.
Run `python -m pytest -q agents/pjm_agent/tests` for writer and approval checks.

## Test order

The Bitable unit fixture left a mock SDK on the service class. Five later operator cases failed before sending a create request.
The fixture now restores the SDK property after every test. All 22 cases passed together in the original order.

```sh
python -m pytest -q shared/integrations/feishu/tests/test_bitable.py \
  tests/integration/test_requirement_delivery_handoff.py -k 'test_bitable or test_openproject_operator_sync'
```
