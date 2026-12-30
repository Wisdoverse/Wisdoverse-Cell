# Lean checks for Cell

Install the repository's Python test dependencies.
Use Lean 4.37.1 from [lean-toolchain](lean-toolchain).
Run `make test-lean` from the repository root.
CI verifies the Linux release archive against its pinned SHA-256 digest.

The [test driver](../tests/lean_conformance.py) runs Python and sends observed results to Lean as equality checks.
It compiles each model with warnings as errors.
It checks the dependencies of each public theorem against `propext`, `Classical.choice` and `Quot.sound`.
Declare public theorems at the start of a line inside the matching `Cell` namespace.

| Model | What Lean checks | What the Python examples exercise |
|---|---|---|
| [Review](Review.lean) | Terminal states and event bounds over finite command lists. Closed work requires replay. Replay rechecks the same evidence as an open review. | Approval, agent run and QA decisions, plus 320 executor review comparisons across all eight work-item statuses. |
| [Delivery](Delivery.lean) | Audit and receipt IDs agree on the first valid commit. Receipt stability, reported batch counts and cancellation. A retained native key grants dispatch at most once. Typed roster bounds precede authorization. A Feishu success requires HTTP 2xx and platform code zero. | SQLite checks eight publication sequences, 16 audit retries and five native admission decisions. Feishu receipt checks cover 78 SDK response shapes. |
| [Delivery context](DeliveryContext.lean) | Two well-formed replies identify at most one eligible company, goal and work item triple. A triple matches exactly when all five returned IDs match and the status permits handoff. | The HTTP adapter reads two mock responses. Each of five IDs can match or differ. All 32 combinations run against ten status values, including `done` and `unknown`. |
| [Evidence](Evidence.lean) | Scope, local writes, order and the 100-row limit. Newer visible runs displace earlier runs. A stale receipt blocks guarded completion. | SQLite checks page scope, six run orderings, five receipt changes or retained values and twelve closure decisions. |
| [Evaluation](Evaluation.lean) | Rational costs, quality, policy flags and trace ownership after input validation. Grouped decimal totals and cap preservation over finite reservation histories. Retained attempt IDs admit at most once. | Both stamp modes across 16 combinations of top-level and nested ownership claims. SQLite grouped charges, exact limits, outstanding holds, denials, and repeat attempts. |
| [Heartbeat](Heartbeat.lean) | Integer slot containment and key equality for positive intervals. | Signed UTC offsets around three interval boundaries. |
| [Transcript](Transcript.lean) | Incremental byte removal agrees with full rescans. Trimming retains a suffix after leading orphan removal. | Eight JSON byte limits with multibyte content and tool messages. |

## Counterexamples and assumptions

- A goal and a work item can agree on the company and still refer to different targets.
  The [handoff verifier](../agents/requirement_manager/adapters/delivery_context.py) used to accept a different work item under the requested goal.
  The model covers string fields in the two replies. It does not assume the two reads share a database snapshot.
  [Handoff tests](../tests/unit/test_delivery_handoff.py) separately cover malformed replies and check for writes after rejection.
- Two reviews of the same artifact can produce different receipts.
  Once receipt A is replaced or cleared, a guarded close with A preserves completion status and adds no closure audit.
  This holds for every finite review history that never writes A again.
  Omitting the guard or silently substituting B can close the work under B.
  The model assumes a valid completion transition, one scoped work item and no active lease.
  The [closure checks](../docs/evidence/roadmap-engineering-baseline-2026-12-01.md#closing-work-after-a-replacement-review) cover database locks and browser behavior separately.
- A Feishu response can report code zero with HTTP 500. The model rejects this pair.
  Missing and non-integer fields map to `none`. Python checks this mapping against the [SDK adapter](../shared/integrations/feishu/client.py).
- A failed event copy once completed a QA run without emitting its event.
  [QA now prepares the event first](../agents/qa_agent/core/domain/acceptance_run.py).
  [Both failing fields](../agents/qa_agent/tests/unit/test_acceptance_run_aggregate.py) leave the run retryable.
- Two reads can split one external commit. One statement still permits each page to hide older rows.
  [Database tests](../tests/control_plane/test_run_evidence_order.py) check query count, ordering and concurrent changes.
- A lost staging reply can leave a pending event. A lost receipt write can allow two positive publisher replies.
  [Outbox tests](../tests/integration/test_outbox_delivery.py) check persisted transitions.
  Broker effects and crash recovery require separate observations.
- Native claims assume validated input, serialized commits, opaque identity values and retained records.
  A lost claim reply can leave zero dispatches. Envelope validation alone grants no authority.
  Losing the stored response blocks replay. Losing the whole row allows a second dispatch.
  The model counts permissions. The [receiver tests](../tests/integration/test_native_executor_postgres.py) count handler calls for each owner.
- A singleton may exceed its transcript byte limit. The model takes encoded widths and orphan classification as inputs.
- Two decimal amounts of `1e308` sum above the largest finite binary64 value.
  [BudgetGuard](../shared/control_plane/budget_guard.py) refuses to convert this total in `check`. The reservation fails with `budget_exceeded` and creates no hold.
  Lean checks the integer bound. Python exercises the conversion.
- A rounded cost can hide an overrun. Cost comparisons use a positive common scale and positive accepted counts for ratios.
- Grouped budget amounts assume exact decimal inputs and correct row counts within the supported arithmetic range.
  The reservation history uses a fixed limit, fixed charges, and visible committed holds.
  Two decisions from the same stale snapshot can both admit amounts that exceed one limit together.
  A later provider charge can exceed its estimate.
  The [PostgreSQL budget tests](../tests/control_plane/test_budget_holds.py) cover lock and commit behavior.
- Different intervals can share a legacy slot number. Canonical payload and review metadata checks remain in Python.

The proofs cover these models. Finite comparisons can expose differences between Python and Lean.
They leave database isolation, interpreter behavior, external services and unmodeled inputs outside the proof.
