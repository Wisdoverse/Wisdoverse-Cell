# Roadmap Engineering Measurement Baseline

The inventory and counting rules below freeze the starting public `main` at `a6a653e22c3bbf0838b86b54784c2fc23cee693b` (#478). It records source size, existing regression coverage, and the measurements required for the performance target.

## Source size

The tree contains 2,219 tracked paths. The count method below finds 2,214 text files and five non-text or symlink paths. It counts physical lines with Python `splitlines()`, including comments and blank lines. The extension list approximates implementation size. The deployment can include other file types.

| Disjoint text bucket | Files | Lines | Rule |
|---|---:|---:|---|
| Implementation-source candidate | 1,307 | 148,662 | Listed source extensions, outside test, documentation, and recognized generated paths |
| Tests and test fixtures | 694 | 118,596 | A `tests`, `test`, `e2e`, or `__tests__` directory, or a filename matching a test pattern below |
| Generated code recognized by path/name | 3 | 337 | Source extension under `generated`/`gen`, or protobuf generated filename |
| Documentation text | 101 | 35,202 | Any `docs/` path or Markdown/reStructuredText file |
| Lock files | 3 | 19,145 | `package-lock.json`, `Cargo.lock`, `requirements-lock.txt` |
| Other text | 106 | 14,859 | Remaining text, including manifests and configuration |
| **Tracked text total** | **2,214** | **336,801** | Binary files and symlinks have no line count |

Python accounts for 117,491 implementation lines, followed by TSX (15,677), Rust (7,708), TypeScript (4,949), HTML (1,138), and shell (816). SQL contributes 247 lines, Protobuf 228, JavaScript modules 214, and CSS 194. No `.js`, `.jsx`, or `.cjs` production lines occur under these filters. Test classification includes frontend e2e files, so they do not inflate the implementation-source denominator. The generated bucket contains two Requirement Manager protobuf modules and `shared/grpc/generated/__init__.py`. Other generation conventions can be missed.

Run this count from the repository root with Python 3 and Git.

```python
import collections, subprocess, tarfile

rev = "a6a653e22c3bbf0838b86b54784c2fc23cee693b"
source = set(".py .rs .ts .tsx .js .jsx .mjs .cjs .css .html .sql .proto .sh".split())
locks = {"package-lock.json", "Cargo.lock", "requirements-lock.txt"}
totals = collections.defaultdict(lambda: [0, 0])
source_lines = collections.Counter()
proc = subprocess.Popen(
    ["git", "archive", "--format=tar", rev],
    stdout=subprocess.PIPE,
)
paths = nontext = 0
with tarfile.open(fileobj=proc.stdout, mode="r|") as archive:
    for item in archive:
        if item.isdir():
            continue
        paths += 1
        if not item.isfile():
            nontext += 1
            continue
        data = archive.extractfile(item).read()
        if b"\0" in data:
            nontext += 1
            continue
        path, name = item.name, item.name.rsplit("/", 1)[-1]
        parts = path.lower().split("/")
        ext = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""
        test = bool({"tests", "test", "e2e", "__tests__"}.intersection(parts))
        test = test or name.startswith("test_") or ".test." in name or ".spec." in name
        generated = ext in source and bool({"generated", "gen"}.intersection(parts))
        generated = generated or name.endswith(("_pb2.py", "_pb2_grpc.py", ".pb.go", ".pb.rs"))
        docs = "docs" in parts or ext in {".md", ".mdx", ".rst"}
        lines = len(data.decode("utf-8", "surrogateescape").splitlines())
        if generated:
            bucket = "generated"
        elif test:
            bucket = "tests"
        elif docs:
            bucket = "docs"
        elif name in locks:
            bucket = "locks"
        elif ext in source:
            bucket = "source"
            source_lines[ext] += lines
        else:
            bucket = "other"
        totals[bucket][0] += 1
        totals[bucket][1] += lines
        if bucket == "tests" and ext in source:
            totals["test_code"][0] += 1
            totals["test_code"][1] += lines
if proc.wait():
    raise SystemExit("git archive failed")
print("tracked paths", paths, "non-text paths", nontext)
totals["tracked_text"] = [
    sum(v[0] for k, v in totals.items() if k != "test_code"),
    sum(v[1] for k, v in totals.items() if k != "test_code"),
]
for bucket, count in sorted(totals.items()):
    print(bucket, "files", count[0], "lines", count[1])
print("source lines by extension", dict(sorted(source_lines.items())))
```

A 50% reduction in the implementation source would leave **74,331 lines or fewer** under the same rules. Publish the test, documentation, lock file, and other text totals alongside each new source count.

### Private frontend components

The same counter measured the following revisions before documentation changes.
The test column includes fixtures.

| Revision | Implementation | Tests | Documentation | Locks | Generated | Other | All text |
|---|---:|---:|---:|---:|---:|---:|---:|
| `c98e0985` | 160,808 | 147,429 | 41,291 | 19,134 | 337 | 15,568 | 384,567 |
| `c98e0985` with the private component removal | 159,849 | 147,429 | 41,291 | 18,983 | 337 | 15,565 | 383,454 |

The frontend had no callers for the command palette, form adapter or switch.
Removing those modules and unused component exports saved 959 implementation lines.
The package manifest also dropped `cmdk`, `react-hook-form` and `@hookform/resolvers`.
The lock file preserved every retained package version.

This comparison isolates the deletion from concurrent work.
It leaves 85,518 implementation lines above the original target.
The count measures source size only.

### Default company setup

Seven Control Plane use cases share one default name, mission and lookup rule.
Their stores already provide the same two operations.
Sharing the lookup removed 105 implementation lines across 16 files.
With the first-use conflict handling below, the net reduction is 68 lines across 24 files.
Explicit company creation, template import, role bootstrap and budget locking keep their own rules.

A PostgreSQL check created a default through the goal store and rolled back the transaction.
A fresh session found no company.
After a commit, repeated setup preserved the default and a custom company, including its metadata.

The original lookup and insert had a race under concurrent first use.
Hold two transactions after both read the same missing company through the goal and work item stores.
Release them together and commit each successful insert.
One transaction committed, and the other received PostgreSQL unique violation `23505`.
After rollback, the second transaction could reuse the winner.

Default setup now ignores an insert conflict only on the exact company ID.
The caller still owns the transaction.
An explicit company keeps its original name, mission, metadata and audit event.

The [PostgreSQL test](../../tests/control_plane/test_company_use_cases.py) observes the second writer waiting before the first transaction finishes.
The first transaction creates a goal or an explicit company, then commits or rolls back.
The second creates an independent work item.
The two commit cases previously failed with `23505`.
All four cases now reload one company and exactly the committed work and audit records under `READ COMMITTED`.
Higher isolation can still require a transaction retry.
SQLite checks cover caller rollback, an unrelated unique constraint and a padded identifier that collides with an existing key.

The seven SQLAlchemy stores also share the company setup and audit methods.
This removes another 91 implementation lines across eight files.
The [adapter tests](../../tests/control_plane/test_company_store.py) check each store in the caller's transaction.
They verify that a repeated default preserves the first company and a repeated audit preserves the first event.
Rollback removes both. Only the company store exposes company listing and updates.

## Invariant seed and current evidence

The five checks below separate the model from the code that runs in Cell.
[Lean conformance](../../proofs/README.md) compares selected Python results with the models.
The theorems hold under the assumptions in each model. The comparisons exercise selected inputs.

| Invariant | Executable evidence | Proof or limit |
|---|---|---|
| A QA run starts from `requested` and completes from `running`. It raises at most one completion event. | The [QA tests](../../agents/qa_agent/tests/unit/test_acceptance_run_aggregate.py) exercise [729 three-action histories](#qa-completion-and-retry), including failed event preparation. | The [review model](../../proofs/Review.lean) bounds the event count for finite histories and permits a retry after preparation fails. |
| An approval cannot leave a resolved state. | The [approval tests](../../shared/control_plane/tests/test_approval_request_aggregate.py) cover all 25 status pairs. Each pair has five possible follow-up commands, for 125 histories. | The [review model](../../proofs/Review.lean) proves terminal states persist and a history emits at most one transition event. |
| A retained native claim permits at most one dispatch. | The [PostgreSQL cases](../../tests/integration/test_native_executor_postgres.py) exercise four owners with synthetic handlers. A missing stored response blocks replay. Deleting the row permits a second invocation. | The [delivery model](../../proofs/Delivery.lean) counts permissions to dispatch. It includes a row-loss counterexample. It does not guarantee a single external effect. |
| A new handoff requires the confirmed snapshot and matching company, goal and work item IDs in an eligible state. | [Handoff tests](../../tests/unit/test_delivery_handoff.py) cover changed snapshots, 72 status and relationship combinations and 14 invalid replies. A rejected request leaves no receipt or event. | The [scope model](../../proofs/DeliveryContext.lean) accepts at most one ID triple for two replies. The verifier matches 320 cases with string fields. Two HTTP reads can observe different database states. |
| Trimming keeps a suffix and removes leading orphaned messages. | The [transcript tests](../../agents/chat_agent/tests/test_conversation_aggregate.py) enumerate 341 histories of up to four messages and compare UTF-8 suffix sizes at the byte limits. | The [transcript model](../../proofs/Transcript.lean) proves the message bound and the byte bound for results with at least two messages. It gives a counterexample for a single oversized message. |

No Hypothesis, Proptest, or QuickCheck import, macro, or `@given` decorator was found. Reproduce the scan with `git grep -n -I -E '(^|[[:space:]])(from hypothesis|import hypothesis|proptest!|use proptest|quickcheck!)|@given' a6a653e`. The repository strategy targets transition and contract coverage, not line coverage (`docs/architecture/testing-strategy.md:165-202`). The migration plan reports 22/22 DDD remediation rows closed at code-architecture level (`docs/architecture/migration-plan.md:56`). That count does not establish property-based coverage for every invariant.

### QA completion and retry

The test enumerates all 729 three-step sequences over nine actions.
It covers start, valid completion, an unknown verdict and failures copying either findings or source evidence.
Four more actions pass a negative duration, NaN, positive infinity or negative infinity.
Each rejected call must preserve all fields and queued events. A subsequent valid call must still work when the state allows it.

Before the fix, 12 of the original 125 histories left a completed run without an event after the evidence copy failed.
The normal runner supplies materialized evidence. The counterexample uses a deferred mapping at the domain boundary.

For a fresh run, let `N` count queued and previously drained events. The invariant is `N = 1` exactly when completed, and zero otherwise.
Assume sequential calls, ordinary field assignments and enough memory for list operations.

1. A request starts with zero events. Starting changes only the status and start time.
2. Invalid transitions and input errors occur before mutation. The event constructor also finishes every mapping copy before mutation.
3. Only a running aggregate can complete. It becomes terminal and appends exactly one event.
4. Draining transfers all queued events to the caller without changing `N`.

These cases preserve the invariant by induction over calls. The executable histories drain twice at the end.
Removing the finite duration check broke 46 of the 729 histories.
Skipping the findings copy or the source evidence copy broke 24 histories each.
Persistence and broker delivery have separate tests.

### Execution budget windows

Changing the offset used to express a charge must preserve its instant and the execution decision.
An execution counts charges from the UTC period start, including the boundary.
It also counts every open call estimate and reserved execution amount, regardless of age.
The new ceiling fits when the exact sum is at most the policy limit.
The separate call guard uses all historical charges.

SQLite discarded offsets when storing local time. At midnight UTC on May 17, 2040, the following records reversed the intended decisions.

| Charge time | UTC position | Prior SQLite result |
|---|---|---|
| `2040-05-16T20:00:00-04:00` | At the cutoff | Excluded |
| `2040-05-17T01:59:59.999999+02:00` | One microsecond before | Included |

The [writer](../../shared/control_plane/budget_store.py) converts new offset-aware records to UTC without changing the caller's timestamp.
Naive inputs keep their previous behavior. Stored SQLite rows cannot reveal an offset that was already discarded.

The [admission cases](../../tests/control_plane/test_budget_windows.py) use May 17, May 1, April 1 and the Unix epoch as the four cutoffs.
They cross both instants with three call states, two execution states and two charge orders.
Each of the 96 cases uses the exact required limit and a limit lower by one millionth of a dollar.
The expected amount uses rational arithmetic on the input decimals.

Before the fix, SQLite admitted 48 over-budget cases and denied 48 cases within budget.
PostgreSQL agreed with the model on all 192 decisions.
After the fix, both databases agreed on every decision.
The test reads the exact limit from the database, then lowers it in memory without saving the change.
The [execution tests](../../tests/control_plane/test_execution_governance.py) also vary each offset separately across a batch of 513 policies.
They check approval, denial order and dispatch. These tests cannot establish the amount a provider will bill.

## Historical change evidence

`git log --no-merges --format=%s a6a653e | rg -i '\b(fix(es|ed)?|bug|regression|hotfix)\b' | wc -l` returns 23 of 355 non-merge commit subjects. This is only a title-keyword count. It includes test/tooling and dependency changes, misses behavior changes with other titles, and is not an exhaustive bug ledger.

- `0477f53` (`fix(delivery)`) rejects completed delivery context. Its unit counterexamples check `done`, `completed`, and `cancelled` statuses at `tests/unit/test_delivery_handoff.py:228-256`.
- `07c9ece` (`feat(executor)`, without “fix” in the title) closes duplicate-effect gaps with durable replay and uncertainty handling. The PostgreSQL cases at `tests/integration/test_native_executor_postgres.py:78-145` cover this behavior for four named owners.
- `02c8726` (`fix(ci)`) pins the Rust toolchain after a compiler compatibility failure. This is a tooling fix, not a product-domain invariant; the repository title alone cannot classify bug value.

### Selected regression coverage on 2026-12-01

This follow-up uses public `main` at `dce4ebe`. It maps selected historical
changes to current evidence and identifies open properties.

| Historical changes | Current evidence and scope |
|---|---|
| Requirement and meeting lifecycle, Dev unit of work, QA notifier (`5d7d386`, `68e851a`, `81b9566`) | [Requirement mutation](../../agents/requirement_manager/tests/unit/test_requirement_mutation_workflow.py), [meeting ingest](../../agents/requirement_manager/tests/unit/test_meeting_ingest_workflow.py), [Dev unit of work](../../agents/dev_agent/tests/unit/test_unit_of_work.py), and [QA notifier](../../agents/qa_agent/tests/unit/test_notifier.py) sample individual paths. Commit failure and replay order remain open properties across those flows. |
| Delivery context (`0477f53`) | [Handoff tests](../../tests/unit/test_delivery_handoff.py) sample ownership, goal, and terminal-status rejection. Combinations of these inputs remain open. |
| Native executor receipts (`07c9ece`) | [PostgreSQL replay and ownership tests](../../tests/integration/test_native_executor_postgres.py) exercise four runtime owners. Payload identity and retry ordering are covered by examples. |
| AgentRun consolidation (`fe938b7`) and ApprovalRequest | [AgentRun](../../shared/control_plane/tests/test_agent_run_aggregate.py) and [ApprovalRequest](../../shared/control_plane/tests/test_approval_request_aggregate.py) cover 36 and 25 single-transition enum pairs, respectively. They check records and events. Longer state sequences and persistence remain open. |
| Role lifecycle, runtime display, and role selection (`a57dfbf`, `1e4fb7f`, `9180152`, test-only `36d6bd9`) | [Home runtime status](../../frontend/e2e/home-runtime-status.spec.ts), [live home](../../frontend/e2e/live-cell-home.spec.ts), and [role editor](../../frontend/src/features/agent-definition/ui/agent-edit-dialog.test.tsx) sample the UI. Role state and runtime status combinations remain open. |
| API redirects (`5bd32de`) | [Requirement route tests](../../agents/requirement_manager/tests/test_routes.py) distinguish legacy redirects from versioned paths. Proxy rewrites and other encodings remain open. |
| Observability privacy (`ec45a91`, `c6c58da`) | [Privacy tests](../../shared/observability/tests/test_privacy.py) cover redaction in representative inputs. Nested value shapes remain an open property. |
| Frontend mobile, table, and import boundaries (`57899c7`, `3686ea5`, `527154c`) | [Mobile hook](../../frontend/src/shared/ui/use-mobile.test.ts), [table tests](../../frontend/src/shared/ui/data-table.test.tsx), and the [FSD lint gate](../../frontend/scripts/check-fsd-boundaries.mjs) cover selected behavior and enforce import rules. |
| CI, schema, Compose, lockfiles, and runtime nonces (`02c8726`, `c387877`, `141c721`, `96091c6`, `feeb5ae`, `b186caf`, `4ddfb59`, `7a6022e`, `21c77da`) | [CI](../../.github/workflows/ci.yml), [Compose contracts](../../tests/unit/test_docker_contracts.py), and [QA schema integration tests](../../tests/integration/test_qa_acceptance_runs_defaults.py) check current build, dependency, and configuration contracts. |
| LiteLLM pins (`7344ed4`) | The [Compose contracts](../../tests/unit/test_docker_contracts.py) check one LiteLLM version across the bundled runtime inputs. Provider compatibility needs runtime evidence. |

### Historical boundary follow-up on 2026-12-01

| Historical change | Executable boundary and remaining scope |
|---|---|
| `5bd32de` | [Redirect cases](../../agents/requirement_manager/tests/test_routes.py) exercise seven legacy paths, five methods, and three query shapes. The 307 destination preserves repeated keys, blank values and escaped query separators. Four more cases cover `%3F`, `%23`, `%253F` and a Unicode identifier. Versioned misses return 404. Unsupported methods on the API root return 405. A trailing slash on that root needs one redirect. |
| `5d7d386` | [Repository lifecycle cases](../../agents/requirement_manager/tests/unit/test_requirement_lifecycle.py) exercise all two-decision confirm/reject sequences over the four starting states. Rejected transitions preserve the record and skip flushing. Accepted transitions record the acting reviewer and append one history entry. Persistence calls use a session double. [Existing QA notifier cases](../../agents/qa_agent/tests/unit/test_notifier.py) already assert the outbox summary contract and the absence of a direct EventBus publish. |
| `68e851a` | [Meeting source](../../agents/requirement_manager/tests/unit/test_meeting_source_metadata.py) and [meeting ingest](../../agents/requirement_manager/tests/unit/test_meeting_ingest_workflow.py) already verify immutable source data, boundary copies, and relationships returned by the persistence drafts. The Dev route and service boundary also has [architecture checks](../../tests/unit/test_architecture_boundaries.py). This audit adds no meeting commit-failure or generalized replay claim. |
| `81b9566` | [Dev unit-of-work cases](../../agents/dev_agent/tests/unit/test_unit_of_work.py) inject a commit failure in both session adapters and require rollback before a new unit of work can commit. [Existing PostgreSQL delivery cases](../../tests/integration/test_dev_qa_delivery.py) exercise real reconciliation and outbox recovery. The injected commit failure checks application ordering with a session double. |
| `3686ea5` | [Existing table cases](../../frontend/src/shared/ui/data-table.test.tsx) exercise the headers, rows, pagination and row actions carried through the TanStack migration. Browser layout and sizing under resize remain outside these tests. |

Isolated mutations confirmed that the redirect cases detect dropped query
strings, lifecycle cases reject bypassed decision guards, and both unit of work
adapters detect skipped rollback after commit failure.

### Public fix-subject inventory at `d9cd12628`

Of the 379 non-merge commits reachable from this revision, 29 subjects start
with a conventional fix prefix. The preceding table identifies 22 of those
commits. The seven additions below complete that subject-based inventory.

| Fix | Executable evidence | Coverage boundary |
|---|---|---|
| `039beb8` artifact review and close | [Outcome acceptance](../../tests/control_plane/test_outcome_acceptance.py) | Twelve sequential close replays vary the terminal state, actor and reason. A separate PostgreSQL test exercises concurrent commands. |
| `75a9a07` decomposition retry | [Decomposition approval](../../agents/pjm_agent/tests/test_decomposition_approval.py) and [concurrent handoff](../../tests/integration/test_requirement_delivery_handoff.py) | Status and lineage are rechecked before a failed decomposition is retried. The two-writer schedule exercises competing retries. |
| `27f8d29` workflow history recovery | [PostgreSQL Dev delivery](../../tests/integration/test_dev_qa_delivery.py) | Covers the first intake, latest plan and historical trace, including tied, undated and unrelated rows. |
| `53cd392` login hydration | [Login widget](../../frontend/src/widgets/auth/ui/login-page-widget.test.tsx) | Checks server-rendered form and hydrated submission state. The browser acceptance also signs in. |
| `430bdf8` public workbench ingress | [Operator proxy route](../../frontend/src/app/api/operator/control-plane/%5B...path%5D/route.test.ts) and [Compose contracts](../../tests/unit/test_docker_contracts.py) | Route and configuration regressions. Target ingress acceptance requires a deployed environment. |
| `17d1a91` terminal Dev/QA outcomes | [Dev event tests](../../agents/dev_agent/tests/unit/test_event_use_cases.py) and [PostgreSQL Dev delivery](../../tests/integration/test_dev_qa_delivery.py) | A transient QA write failure rolls back; replay persists the outcome and its events. |
| `916c042` durable input recovery | [Redis](../../tests/integration/test_redis_event_recovery.py) and [JetStream](../../tests/integration/test_nats_event_recovery.py) recovery tests | These broker tests exercise pending delivery and acknowledgements under selected faults. Other failure schedules remain open. |

Reproduce the subject set with
`git log --no-merges --format='%h %s' d9cd12628 | rg -i '^[0-9a-f]+ (fix|bugfix)(\(|:|!)'`.
For example, the durable native receiver fix in `07c9ece` has a feature
subject. Its [receipt properties and retention argument](../runbooks/native-executor.md)
cover canonical request identity and exact replay through a reopened ledger.
Several entries in the inventory are build or dependency repairs whose
observable checks are compilation, migration or dependency resolution.
A commit may also fix several defects. The count measures inspected subjects,
and does not establish a total defect count or property coverage percentage.

### Public fixes through `b0c6bc5c9`

The same subject filter finds 57 more commits in `d9cd12628..b0c6bc5c9`, bringing the public count to 86.
Each link identifies a test file and the behavior inspected.
The seven expanded properties vary inputs against an independent expectation.
Other links include examples, source checks and selected concurrency schedules.
This inventory excludes private history and does not measure total defect coverage.

| PR | Revision | Executable evidence |
|---:|---|---|
| #606 | `b0c6bc5c9` | [Concurrent commits during scorecard reads](../../tests/control_plane/test_operating_metrics.py) |
| #602 | `092b929a6` | [Failed runs and typed adapter errors by company](../../tests/control_plane/test_operating_metrics.py) |
| #601 | `86bec21d6` | [Changed workflow type after restoring Dev evidence](../../tests/integration/test_dev_migration_rehearsal.py) |
| #600 | `f8e7ed2f6` | [Smoke service selection and propagation of runner failure](../../tests/unit/test_docker_contracts.py) |
| #599 | `3a3f76c17` | [Release and rollback use the selected frozen report](../../frontend/src/features/evolution-operations/ui/evolution-evaluation-release-panel.test.tsx) |
| #598 | `f14c7cf86` | [Cost limits across retry costs and result orders, plus exact quality means](../../shared/evolution/tests/test_evaluation_batch.py) · 432 cost comparisons and 13 quality comparisons |
| #593 | `c98e09857` | [Keyboard focus after closing navigation](../../frontend/e2e/focus.spec.ts) |
| #592 | `da853be55` | [Draft changes invalidate permission review](../../frontend/src/features/company-template-management/ui/company-template-panel.test.tsx) |
| #591 | `29c6d1d3d` | [Chat receives both service keys and the trace](../../services/gateways/user_interaction/tests/unit/test_chat_agent_client.py) |
| #590 | `0388330fc` | [Replay validates historical output without repeating effects](../../tests/control_plane/test_execution_governance.py) |
| #589 | `cb76959a1` | [Child cleanup after the process leader exits](../../tests/control_plane/test_process_conformance.py) |
| #588 | `bf08b04eb` | [Pending acknowledgements for the configured JetStream consumer](../../shared/infra/tests/test_nats_event_bus.py) |
| #587 | `1aca54755` | [Redis recovery after an interrupted reclaim](../../tests/integration/test_redis_event_recovery.py) |
| #585 | `8db0d4bbc` | [Publication counts survive receipt write failures](../../shared/capabilities/sync/tests/unit/test_outbox.py) |
| #582 | `aa9c829f3` | [Readiness diagnostics exclude driver details](../../tests/unit/test_database_readiness.py) |
| #579 | `c54b996d8` | [Unsent blocking reasons stay with the selection](../../frontend/src/widgets/control-plane-workbench/ui/control-plane-workbench-page.test.tsx) |
| #578 | `232e7f2b4` | [Approval from a different execution cannot authorize work](../../frontend/src/widgets/control-plane-workbench/ui/control-plane-workbench-page.test.tsx) |
| #575 | `c77c747ac` | [Two policy rows represent one execution charge](../../frontend/src/features/control-plane-operations/model/use-control-plane-workbench.test.ts) |
| #572 | `836ad6b23` | [Version type, agent, cadence and occurrence bind a reviewed HTTP wakeup](../../shared/control_plane/tests/test_agent_wakeup_adapter_domain.py) · 384 review combinations |
| #571 | `52d4a2bf7` | [A committed hold precedes competing paid dispatch](../../tests/control_plane/test_budget_holds.py) |
| #570 | `39cd8340f` | [Foreground cancellation preserves terminal evidence](../../tests/control_plane/test_runtime_plugin.py) |
| #569 | `6263382ff` | [Concurrent event finalizers serialize](../../tests/control_plane/test_runtime_plugin.py) |
| #568 | `ed9e09bee` | [Reflection accepts only three of sixteen ownership pairs](../../shared/evolution/tests/test_integration.py) · 16 ownership pairs and malformed inputs |
| #565 | `ed68913b4` | [OpenAPI distinguishes charges from releases](../../tests/control_plane/test_budget_hold_api.py) |
| #562 | `185b9a318` | [Independent cutoffs and tie ordering for three evidence lists](../../tests/control_plane/test_run_evidence_order.py) |
| #561 | `e78daacd0` | [Original policy and usage facts in budget event receipts](../../tests/control_plane/test_event_outbox_store.py) |
| #560 | `c3b527c85` | [Claims recheck the locked policy after another writer](../../tests/control_plane/test_execution_governance.py) |
| #559 | `1d8ee8a6a` | [Concurrent model and tool usage accumulates](../../tests/control_plane/test_agent_run_store.py) |
| #558 | `8868625d8` | [Retry policy preserves the approved model and request cap](../../tests/unit/test_llm_control_plane_budget.py) |
| #557 | `f88dfcd40` | [Exact positive charges below the displayed balance precision](../../shared/control_plane/tests/test_budget_amount_value_object.py) · 16 balance and charge pairs with a rational sum |
| #556 | `efcbcf1ad` | [Grouped execution charges at the budget boundary](../../tests/control_plane/test_execution_governance.py) |
| #555 | `d2d4ca1e8` | [A conflicting prior acceptance leaves the resumed report unchanged](../../tests/unit/test_first_success.py) |
| #554 | `b9f6c583c` | [Operator termination with a constrained connection pool](../../tests/control_plane/test_execution_governance.py) |
| #553 | `ccaa30f1c` | [HTTP status and platform receipts for Feishu requests](../../shared/integrations/feishu/tests/test_sdk_transport.py) |
| #552 | `b8ca6752e` | [Outbound HTTP logs omit request details](../../shared/observability/tests/test_privacy.py) |
| #551 | `61d71ea99` | [Signed decisions require a verified actor](../../agents/requirement_manager/tests/integrations/feishu/test_handlers.py) |
| #550 | `895ffaf23` | [Runtime request data stays out of metrics and access logs](../../tests/integration/test_runtime_error_contract.py) |
| #549 | `17fd7e8ae` | [Duplicate private callbacks produce one reply](../../rust/gateway/src/routes.rs) |
| #548 | `202825bb3` | [A proposal claim preserves the reviewed fields](../../agents/chat_agent/tests/test_pending_bitable_store.py) |
| #547 | `f289e22be` | [Chat replies survive a rejected forced tool](../../services/gateways/user_interaction/tests/unit/test_chat_service.py) |
| #546 | `b733f2a61` | [Distinct workflow payloads make the history ambiguous](../../tests/integration/test_dev_qa_delivery.py) |
| #545 | `984d3bac2` | [Native acceptance binds the producer and original proof even with identical hashes](../../tests/control_plane/test_outcome_acceptance.py) · Creator and proof link before and after acceptance |
| #544 | `43a2e5887` | [Owner, version and tombstone checks on deletion](../../tests/control_plane/test_knowledge_routes.py) |
| #543 | `694fb820c` | [Denial expectations, acceptance, denial and violation flags](../../shared/evolution/tests/test_evaluation_batch.py) · All 16 flag combinations |
| #542 | `77563b14c` | [Executor evidence shapes, repeated review and closure](../../tests/control_plane/test_outcome_acceptance.py) · 440 evidence combinations and persisted decisions |
| #541 | `3d12bef1e` | [Failed executor results still incur their reported cost](../../tests/control_plane/test_execution_governance.py) |
| #540 | `86d6966e7` | [Invalid extraction can retry before successful replay deduplication](../../agents/requirement_manager/tests/e2e/test_resilience.py) |
| #539 | `69e85f478` | [A published receipt stays terminal under late results](../../tests/integration/test_outbox_delivery.py) |
| #538 | `b34c468ad` | [Invalid task delivery context blocks Dev dispatch](../../agents/dev_agent/tests/unit/test_event_use_cases.py) |
| #537 | `89d4ad657` | [Late settlement preserves operator reconciliation](../../tests/control_plane/test_execution_governance.py) |
| #536 | `e2377f16c` | [Only committed worker events follow human approval](../../agents/pjm_agent/tests/test_decomposition_approval.py) |
| #534 | `71b11c28e` | [Page width, collection size and ordering preserve each record once](../../tests/unit/test_openproject_collection.py) |
| #521 | `45da27acb` | [Source check for work item event ownership](../../tests/unit/test_architecture_boundaries.py) |
| #519 | `c2958ba0d` | [Invalid QA durations preserve the aggregate and its pending events](../../agents/qa_agent/tests/unit/test_acceptance_run_aggregate.py) |
| #510 | `5c3ddcda3` | [Overlapping runs remain visible across encounter orders](../../frontend/src/widgets/home/model/control-plane-home.test.ts) |
| #507 | `48755260c` | [Export limits on portable sections and exclusion of scoped budgets](../../tests/control_plane/test_company_template_routes.py) |
| #506 | `27731f70a` | [Concurrent work item changes survive the command](../../tests/control_plane/test_work_item_use_cases.py) |

The subject filter also misses behavior changes.
For example, [workflow history selection](../../tests/integration/test_dev_qa_delivery.py) limits transferred rows in #504.
[Claim tests](../../tests/control_plane/test_execution_governance.py) cover policy locking in #586 and bounded dependency reads in #595.

### Public fixes through `b3d005adf`

Two further subjects bring the public count to 88 at this revision.
The [one-statement evidence test](../../tests/control_plane/test_run_evidence_order.py) covers #609 at `f9cf6c547`.
The [release reload test](../../tests/integration/test_evolution_loop_acceptance.py) covers #607 at `b3d005adf`.

The [Lean checks](../../proofs/README.md) cover six models and their assumptions.
The QA event preparation counterexample has a [retry regression](../../agents/qa_agent/tests/unit/test_acceptance_run_aggregate.py).
Lean files count as other text under the original source filter.

### Public fixes through `62cb079cf`

The subject filter finds 89 public fixes through #614.
[Acceptance and closure](../../tests/control_plane/test_outcome_acceptance.py) exercise eight stale receipts and four PostgreSQL rerun schedules.
The [paired measurement](control-plane-command-connections.md#isolated-measurement) records statement counts and timing limits.

| Earlier PR | Additional checks |
|---:|---|
| #542 | [Lean and Python](../../tests/lean_conformance.py) compare 80 decisions across adapters, verdicts, work status, replay and five evidence forms. |
| #554 | [Operator polling](../../tests/control_plane/test_execution_governance.py) checks all nine two-action sequences under commit and rollback. Polls release idle connections and preserve caller transactions. |
| #590 | [Terminal replay](../../tests/control_plane/test_execution_governance.py) varies 88 histories after one process effect. Each replay preserves the run, stored history and effect count. |
| #591 | [Chat forwarding](../../services/gateways/user_interaction/tests/unit/test_chat_agent_client.py) crosses two optional keys, trace presence and two destinations in 16 mock requests. |
| #600 | [Launcher checks](../../tests/unit/test_docker_contracts.py) exercise 11 role names under four selection modes. The shell runs with substitute executables. |

[Lean](../../proofs/Review.lean) proves that replay rechecks the requirements for an open review.
Allowing every replay changed eight of the 80 Python decisions. Lean rejected the first changed decision.
These cases supplement the subject inventory. Private history and total defect coverage remain unknown.

The source filter counts 159,005 lines at `62cb079cf`, down 400 from `d5e41669c`.
The original target of 74,331 lines remains 84,674 lines away.

### Audit retries and provider receipts on 2026-12-27

The public inventory now includes 90 fix subjects.
The [audit tests](../../tests/control_plane/test_audit_event_store.py) cover #617 at `b6402a7a7`.
The [transaction measurements](control-plane-command-connections.md#audit-append-and-outbox-staging) report five fewer ORM flushes per workflow.
Seven of 16 latency pairs improved. The 100× target remains open.

The [delivery proof](../../proofs/Delivery.lean) checks the HTTP and platform decision in #553.
The [Python driver](../../tests/lean_conformance.py) compares 78 responses, including missing fields, booleans and floating-point values.
Changing either HTTP boundary changed one decision. Accepting any value equal to zero changed six.
Dropping the platform check changed 18 decisions. Dropping the status range changed four.
Lean rejected a mismatched decision from each change. These comparisons exclude live traffic and token refresh.

Sharing the [agent form](../../frontend/src/features/agent-definition/ui/agent-definition-dialog.tsx) removed 486 implementation lines in #618.
The audit change added six lines. The source count fell from 159,005 to 158,525.
The gap to 74,331 lines is 84,194.

### Publication, reply and error classification properties

The public inventory through `98b2fe992` contains 92 conventional fix subjects.
The [workbench](../../frontend/e2e/control-plane-workflow.spec.ts) in #620 at `f16818148` keeps the reviewer's receipt when another review arrives.
The [cost tests](../../tests/control_plane/test_operating_metrics.py) in #621 at `98b2fe992` reverse an acceptance between queries.
The two ratios must agree with the same committed outcome count.

| Earlier fix | Enumerated inputs | Invariant and scope |
|---|---|---|
| [Sync publication](../../shared/capabilities/sync/tests/unit/test_outbox.py) #585 | Two events, three broker outcomes and two receipt outcomes per event. All 36 ordered pairs. | Publication determines the counts. Each event gets one receipt attempt in order, even after an earlier receipt error. |
| [Proposal cards](../../services/gateways/user_interaction/tests/unit/test_chat_service.py) #547 | Create or update, delivered or failed, for one to three calls. All 84 sequences and seven additional examples. | Only complete delivery suppresses the text summary. The transcript marker and ordered audit flags agree with the reply. |
| [Adapter failures](../../tests/control_plane/test_operating_metrics.py) #602 | Two companies, six run states and 17 categories. All 204 combinations on SQLite and PostgreSQL. | The 196 negative controls contribute zero. Each of the eight qualifying failures contributes one. |

SQLite previously counted `AdapterError` and `ADAPTER_CONFIG_ERROR` in the negative controls. PostgreSQL counted zero.
The runner can record an exception class name, so this difference affects real categories.
Comparing the first seven characters with lowercase `adapter` gives zero on both databases.
The four named exceptions to the prefix rule remain in the [metrics guide](../runbooks/control-plane-metrics.md#interpret-adapter-errors).
These finite checks cover one chat turn and two-event publication histories. They do not model broker redelivery.

### Check the public inventory

The [repair map](historical-fixes.tsv) records 291 behaviors across 157 revisions through #652 at `5d446fa51e3df07cfa8d096e2c06230339997b44`.
The pinned history contains 518 non-merge commits. Of those, 107 subjects start with `fix` or `bugfix` followed by `(`, `:` or `!`, ignoring case.
Every matching commit has a row. The other 50 mapped revisions cover selected changes with different titles.

Count each revision once if any row cites an enumeration, schedule or proof.
By this measure 154 revisions have at least one such check and 3 have none.
This includes existing checks identified during review. A single check may cover only one behavior in a larger change.

Each row names one source reference, the behavior it checks and a limit.
Different rows can cite the same test. A reference does not establish that the check ran.
The map cannot establish how many defects went unreported or whether every implicit invariant holds.

| Evidence | Rows | Interpretation |
|---|---:|---|
| `example` | 91 | Selected inputs, including parameterized examples. |
| `enumeration` | 116 | Finite combinations, generated histories or comparisons with an independent model. |
| `schedule` | 75 | Specified interleavings, interruptions or competing writes. |
| `proof` | 4 | A named Lean theorem within the stated model. |
| `static` | 3 | A configuration, lockfile, checker or fixture path. |
| `retired` | 2 | The Go gateway and the transformer's direct protobufjs dependency were removed. |

Two retired dependency changes and the lockfile refresh in `4ddfb591` lack a behavioral check under this measure.
The [override test](../../frontend/src/test/dependency-overrides.test.ts) checks current selectors. It cannot verify earlier dependency releases.

The [database check](../../tests/unit/test_docker_contracts.py) compares the driver bounds in nine consumer manifests with the shared lockfile.
All ten files must declare SQLAlchemy's asyncio extra.
The [gateway checks](../../tests/unit/test_rust_gateway_contracts.py) check that CI uses the repository toolchain and Docker selects the same release.
They also check package names, imports and binary paths in CI, Docker, the Makefile, the Rust entry point and the log privacy test.
The [instruction checks](../../tests/unit/test_repository_instructions.py) relocate each of four symlinks independently and replace the target file atomically.
The old check accepted absolute links to the original checkout. The current check requires relative targets.
Local checks rejected 40 driver edits, seven toolchain edits, seven gateway name changes and eight link substitutions.
These checks cover the current declaration formats. Actual builds, migrations and tool behavior require separate verification.

The [native executor test](../../tests/integration/test_native_executor_postgres.py) checks one owner after a `recorded` or `failed` result.
It varies key order independently in four objects. Each of the 16 combinations includes three replays and two conflicts.
The use case reports status 409 for a reversed list or a changed title.
One more retry replaces the integer `1` with the boolean `true` in the original order.
For each terminal state, 48 replays and 33 conflicts leave the stored response unchanged.
After each operation, the test checks the PostgreSQL receipt and confirms that the handler ran only once.

The [heartbeat test](../../tests/unit/test_control_plane_worker.py) crosses three base URL settings and two API key settings with 125 response histories.
A final request reveals the cursor after the third response. Each failed page must preserve the previous health record.
The cases detected a missing URL prefix, a dropped API key and two incorrect state changes on failure.
The transport runs in memory. It cannot verify service discovery.

The [SDK test](../../shared/integrations/feishu/tests/test_client.py) checks an import error and a caller cancellation separately.
Cancelling the caller leaves the import thread running. The test lets that thread finish before retrying.
Both schedules require a successful retry and reuse of the client.
The test imports the SDK resource class before it stubs the token request.
Four [fresh application imports](../../tests/unit/test_runtime_standalone_startup.py) also check that the SDK stays unloaded at startup.
These checks do not contact a live tenant.

The [cost display tests](../../frontend/src/widgets/control-plane-workbench/ui/operating-metrics-panel.test.tsx) vary eight amount states and four count states.
Each response has the same $4.00 total. An omitted or null estimate must leave a known count visible.
With that count hidden, all 20 existing cases passed and four of the 32 new cases failed.
The cases also detected double counting, truncation and treating a missing amount or count as zero.

The [HTTP tests](../../tests/integration/test_runtime_error_contract.py) vary the method, exception class and message shape.
They check the public response, trace correlation and bounded metric labels for twelve failures.
Redis and JetStream each have six publication failure cases.
With four HTTP controls, these cases total 28 checks. We changed the logged exception class in three separate trials.

| Change to the log | Failed checks |
|---|---:|
| Always report `RuntimeError` | 16 of 28 |
| Report `OtherError` when the formatted exception contains a newline | 10 of 28 |
| Report `OtherError` when the original message contains a newline | 12 of 28 |

Python escapes newlines when formatting a `KeyError` with a string key. This accounts for the two extra failures in the last trial.
The [outbound logging checks](../../shared/observability/tests/test_privacy.py) also cover a loopback retry and redirect at two log levels.

All twelve [pagination cases](../../frontend/src/shared/ui/data-table.test.tsx) failed to identify the icon buttons by name before the labels were added.
Four boundary clicks must do nothing. Each of the other eight must request the adjacent page once.
The [browser checks](../../frontend/README.md#navigation-and-review) also cover four dialog dismissals and 21 status lists.

The [requirement tests](../../agents/requirement_manager/README.md) found a difference in all seven populated question lists.
PostgreSQL returned `2026-12-01T00:00:00Z`. SQLite omitted the zone. A browser in Los Angeles read the second value eight hours later.
At 03:00 UTC on December 2, the displayed age was zero days instead of one.
The tests also detected reversed ordering, wrong pagination, an uppercase status, reviewer substitution, early publication and replacement of a valid offset.

The [home cases](../../frontend/src/widgets/home/model/control-plane-home.test.ts) cross four role states with nine work inputs and no runs.
The [cost cases](../../frontend/src/features/control-plane-operations/model/use-control-plane-workbench.test.ts) permute three charges across eight company, run and execution identity combinations.
Earlier tests passed when the pending count used the number of runs or the charge key omitted the company.
Both changes fail the expanded checks.
The [draft cases](../../frontend/src/widgets/control-plane-workbench/ui/control-plane-workbench-page.test.tsx) cover all four combinations of retaining or changing the company and work item.
Only the unchanged pair keeps the unsent reason. The charge and draft suites each detected a missing company key.

The [parent delivery cases](../../frontend/src/features/native-requirement-intake/ui/parent-delivery.test.tsx) check eleven completion replies directly and after a 502.
Only a matching receipt opens evidence. Ten cases change one of five scope fields while a read is pending.
The old reply arrives either before the next refresh or after it succeeds.
The earlier tests still passed when the reply check ignored the intake run.
They also missed a component key that omitted either the work item or the parent work package.
The expanded suite detected all 15 local mutations.
Ten removed a scope check from the reply or the component key.
Five relaxed the run, approval, status, artifact ID or artifact hash check.
The [settlement cases](../../tests/control_plane/test_execution_governance.py) retain a competing report revision after both settlement and operator recovery.

The [gateway cases](../../tests/unit/test_llm_control_plane_budget.py) count reservations, dispatches and charges across eight overload histories.
Two more cases change the request cap while the gateway awaits a daily budget read or retries a provider.
The gateway permits fallback when the original cap equals its floating-point cost estimate.
It rejects fallback when the cap is one representable step lower.
Provider and metering doubles cannot verify a live bill.

Run these commands at the repository root. The second requires a full clone.

```sh
python -m pytest -q tests/unit/test_historical_evidence.py
python tests/unit/test_historical_evidence.py 5d446fa51e3df07cfa8d096e2c06230339997b44
```

The [source check](../../tests/unit/test_historical_evidence.py) validates distinct revision and behavior pairs, source paths and selectors.
It reads Python test definitions, Rust test declarations, frontend title templates and Lean theorem names.
The full-history command also checks tracked paths and rejects unmapped fix subjects and revisions outside the pin.
It reports counts by evidence type and counts each mapped revision once when checking for an enumeration, schedule or proof.
Use `python tests/unit/test_historical_evidence.py "$(git rev-parse main)"` to find missing repairs after updating local `main`.

### Full Python suite follow-up on 2026-12-01

Four tests failed in the full run at `a73d2b7` and reproduced on `7235a97`.
The updated cases assert the current domain and runtime contracts.

- An unknown PJM status raises a domain transition error from each of the six
  persisted lifecycle states. The PostgreSQL session can still read the row in
  the same transaction, with its status, approval metadata, and timestamp
  intact. [PJM repository cases](../../agents/pjm_agent/tests/integration/test_repository.py)
- Editing a pending, confirmed, or already changed requirement leaves it
  changed. The mutation stages and publishes one matching event with the
  edited fields and actor. [Requirement event contracts](../../agents/requirement_manager/tests/contracts/test_events.py)
- MicroCompact preserves tool call and result IDs and the latest five raw
  results. Provider requests with four, five, and twelve existing rounds
  cover the retention boundary before and after a new tool call, independent
  of the replacement text. [Conversation engine cases](../../shared/tests/integration/test_conversation_engine_integration.py)
- Across six ordered pairs from scores 0, 0.5, and 1, equal or higher candidate
  scores leave promotion pending. The judgment neither concludes the live
  canary nor activates the skill. [Canary judgment cases](../../tests/unit/test_canary_judgment.py)

`make test-public` runs the requirement, conversation, and canary properties.
The migration job requires all six PostgreSQL PJM cases before the round trip.

### Command transactions and runtime evidence on 2026-12-26

The [work-item tests](../../tests/control_plane/test_work_item_use_cases.py) cover changes `3e7ed6e`, `27731f7` and `45da27a`.
Status, reassign, block and close each wait for a competing writer.
The waiting session retains the original work item in its identity map.
Removing the locked refresh made the status audit report the earlier state after the writer committed.
The writer either commits or rolls back. Each waiting command fails after its audit insert or at transaction commit.
These 16 schedules compare the work item, audit history and outbox after rollback and retry.
Four more schedules let the waiting command commit directly after the writer commits.
Only a status change adds an outbox event. A repeated close leaves all three records unchanged.

The [runtime tests](../../tests/control_plane/test_runtime_plugin.py) extend `8844d68` across stored run states and handler outcomes.
On `694fb82`, two finalizers could both validate a running row before writing it.
All four completion and failure pairs produced two artifacts and five audits after both transactions committed.
Opposite verdicts also replaced the first terminal status.

The plugin now locks and refreshes the run before checking its transition.
PostgreSQL serializes these finalizers on that row until commit or rollback.
After a commit, the waiter reads a terminal status and the domain rejects the transition.
After a rollback, the waiter can finish the original run.
All eight schedules require one terminal decision, three audits, one walkthrough and one pending artifact event.
Two missing-row checks ensure a later insert receives no unvalidated update.

These cases force two internal commands to share a run ID.
Ordinary event handling creates a fresh run per invocation. Broker redelivery and external side effects require separate checks.

## Performance target

The original pytest benchmarks allowed skips and left their reference means unenforced.
The [intake follow-up](requirement-intake-recovery.md#http-measurements) records nine validated operations and their reference means.
The [testing strategy](../architecture/testing-strategy.md#6-performance-and-load-tests) keeps k6 load testing separate.
No production p50 or p95 baseline is recorded.

Use the real operator workflow in `frontend/e2e/control-plane-real-api.spec.ts` as the harness anchor. Use a fixed mix of success, timeout and replay, approval denial, budget denial, and unauthorized or cross-company requests. Record each case, its expected outcome, and the sample count. Keep inputs, case mix, failure injection, fixture reset, host limits, concurrency, and database version identical. Keep the provider or deterministic response setup identical. Report live-provider latency separately when the comparison uses deterministic responses.

Measure workflow-to-accepted-artifact latency from operator action through durable acceptance. Measure HTTP response latency separately. The accepted result must include its artifact, run, cost, audit record, and required approval evidence. Successful cases require acceptance. Denials must produce zero business effects. Timeout and replay cases must produce at most one effect. Report sample count and uncertainty with p50 and p95 latency, accepted outcomes per hour, cost per accepted outcome, and token use. The user-requested 100x target means workflow p50 and p95 reach 1% of baseline or lower. Keep outcomes and approval correctness unchanged. Do not increase cost per accepted outcome.

The October receipt timed setup at 0.212213 seconds and execution-to-output at
0.29428 seconds with an existing company. The December acceptance measurements
below use a PostgreSQL-backed synthetic operator workflow. Target-environment
and live-provider latency remain unmeasured. [October engineering receipt](product-roadmap-engineering-2026-10-01.md)

## December phase results

The closing source inventory and Python suite use public `main` at
`75a9a076e992e6b29e98c095aa6a5ff2882c3e2d`. Individual performance trials use
the revisions recorded in their experiment. [Closing source tree](https://github.com/Wisdoverse/Wisdoverse-Cell/tree/75a9a076e992e6b29e98c095aa6a5ff2882c3e2d)

| Synthetic operator measurement | Before | After |
|---|---:|---:|
| Four workers, verified outcomes / attempts | 4 / 16 | 16 / 16 |
| Four workers, verified outcomes per second | 0.26 | 1.69 |
| One worker, acceptance p50 / p95 (56 outcomes per revision) | 516 / 796 ms | 586 / 713 ms |
| Separate four-worker cost trial, verified outcomes / attempts | 2 / 16 | 16 / 16 |
| Cost trial, durable budget per verified outcome | $0.12 | $0.02 |

The shared-host throughput trial recovered 12 outcomes lost to PostgreSQL deadlocks.
Sequential median latency increased. The 100× end-to-end latency target remains
open. The cost trial counts charges for failed attempts and used no model
tokens. [Workload, controls and measurements](control-plane-command-connections.md)

Consolidating ten outbox dispatchers removed 940 lines from that implementation
slice. Across the phase, the same source filter counts 150,872 lines in 1,322
files, up 2,210 from the frozen baseline. It includes test helpers under
`shared/testing/`. The 74,331-line target remains open. The other categories
contain 123,277 test lines, 337 generated, 36,266 documentation, 19,145 in
lockfiles and 15,121 other, for 345,018 tracked text lines across 2,246 files.

The frontend refresh and the gateway TLS lockfile updates resolved five
Dependabot alerts. The npm audit with development dependencies included went
from one critical finding to zero. [Frontend update](https://github.com/Wisdoverse/Wisdoverse-Cell/pull/478) · [Audited lockfiles](https://github.com/Wisdoverse/Wisdoverse-Cell/pull/484)

The independent test oracles cover all 36 AgentRun and 25 ApprovalRequest
single-step status pairs. This also proves a property for arbitrary finite
sequences of enum targets on one in-memory aggregate. Give a pending run rank
0, a running run rank 1, and its terminal states rank 2. Give a pending approval
rank 0 and its terminal states rank 1. Both start with zero emitted events.
Every state-changing call to `transition_to` increases rank and appends exactly
one event. A rejected call or a repeated approval decision preserves both.
Induction on the number of calls bounds total status-change events from pending
at two per run and one per approval. A terminal aggregate keeps its status.
The argument assumes all mutations go through this method. [Run transitions](../../shared/control_plane/domain/agent_run.py) · [Approval transitions](../../shared/control_plane/domain/approval_request.py)

The historical regression cases above also exercise PJM row preservation,
requirement edits, tool-result retention and human-gated canary promotion.
On December 1, the public repository had zero merged PRs and zero closed
issues labeled `bug`. Finding changes such as `07c9ece` therefore still requires
reviewing behavior changes beyond commit titles and labels. Persistence and
cross-service crash schedules also remain open.

The first full Python run at `a73d2b7` collected 5,176 results and recorded
19 failures. Eight backup cases passed with the matching PostgreSQL 18 client.
Four assertions encoded outdated contracts, and seven cases depended on state
left by other tests. Later full runs also exposed the contention harness's
artificial wait and a PJM architecture assertion coupled to an assignment.
[Regression properties](https://github.com/Wisdoverse/Wisdoverse-Cell/pull/491) · [Test isolation](https://github.com/Wisdoverse/Wisdoverse-Cell/pull/492) · [Contention check](https://github.com/Wisdoverse/Wisdoverse-Cell/pull/493)

The closing local `make test-python-full` run collected 5,256 cases. It passed
5,229, skipped 27, and had zero failures or errors in 25 minutes 23 seconds.
The isolated network ran Python 3.12.7, migrated PostgreSQL 18.7, Redis 8.12.0,
NATS 2.12.7 and Milvus 2.6.10. The optional Matrix, Slack and Telegram SDKs
were installed. Benchmark timing was disabled. The skips comprised 13 disabled
resilience cases, eight gateway deployment checks, five opt-in full E2E cases
and one benchmark with no seeded requirements.

Separate real Rust gateway and Requirement Manager runs passed all six
executable smoke cases in each WeCom verification mode. The two signed-message
stubs remained skipped. [Gateway smoke test](../../tests/integration/test_docker_integration.py) · [Hosted owner-fixture gate](https://github.com/Wisdoverse/Wisdoverse-Cell/actions/runs/46628889805/job/142577848376)

Two simultaneous retries of the same failed legacy PJM record produced two
durable events. Locking the record during the final decision leaves one event
and one refused retry. A separate regression runs the owner database fixtures
after Alembic and requires the migrated tables and QA JSONB defaults to survive.
[Concurrent retry](../../tests/integration/test_requirement_delivery_handoff.py) · [Database isolation](../architecture/testing-strategy.md)

A browser confirmed a native requirement through Traefik, Next.js and the two
FastAPI services. A broker test traced the handoff through human approval and
checked every PJM child ID against a deterministic OpenProject server. A
separate Dev/QA test recovered verified source receipts after restart and
rework. At that checkpoint, parent correlation and operator acceptance were
still open. The next phase joined those paths, as recorded below.

## Governed parent delivery

A Chromium operator sent requirement text, confirmed the reviewed snapshot,
approved the WBS, started a separately reserved delivery run, expanded the
QA evidence for both released work packages, accepted the parent artifact and
closed the work. A refreshed session read the same artifact hash and accepted
decision. The two work packages had different Dev tasks, Forge workflows, QA
runs, GitLab MRs and checked heads. Retrying completion returned the same
receipt. The [browser case](../../frontend/e2e/native-requirement-intake-real-api.spec.ts)
and its [runtime fixture](../../scripts/native_intake_browser_fixture.py)
exercise the owner HTTP routes, PostgreSQL, Redis and an actual QA Python L0
subprocess. The LLM, OpenProject, Forge and GitLab use deterministic fixtures;
the Dev dependency scan is stubbed. Cost uses the reserved ceiling. Live
provider charges, Forge authorship and business-owner approval remain open.

| Synthetic browser observation | Value |
|---|---|
| Parent work package / released children | 902 / 8814, 8832 |
| Delivery run | `run_01m8rq6ktks1a6tsj8nwfya5dd` |
| Artifact | `art_01m8rq77008fqb0nxh7egjn4es` |
| Artifact SHA-256 | `d5613aa62dc788aa9d192c11b6c1ed7020ddbb67af3f04671a808af0d16e5097` |
| Human decision | `acc_40d7a0e2cd884df782ae25fb538256c4` |

For the maximum 100-child projection, the Dev repository now reads all tasks
with one PostgreSQL SELECT. Sixteen alternating warm comparisons on the same
100 existing rows measured a median of 1,039.3 ms for the 100 single-row
reads and 22.7 ms for the bulk read, a 45.7-fold reduction in elapsed time.
The timed scope covers database access and snapshot mapping. The [roster
regression](../../tests/integration/test_dev_qa_delivery.py) pins one SELECT
and the caller's requested ordering. Current GitLab head verification is
bounded to eight concurrent requests and runs after the DB session is released.

A competing dispatch scan exposed a polling race. A candidate selected while
planning could overwrite the poll clock after another worker started the
workflow. The conditional database update now requires the candidate's
original status. The restart regression verifies that a stale planning poll
cannot move an executing task's clock.

The established source filter counts 153,794 implementation lines across
1,338 files in this phase, compared with 150,872 at the start of the
December parent-delivery work. The original 148,662-line baseline and its
74,331-line target continue to use the same filter. The recorded properties
cover specific histories and state transitions; a full historical defect
inventory and proofs for every implicit invariant remain open.

## Governed recurring work

The December phase exercised role scheduling from the operator form through
the Control Plane, PostgreSQL and a versioned HTTP report executor. A role
must opt in. Each worker authenticates to the same API. The Control Plane
owns the claim, approval, terminal run, artifact and budget charge.

### Operator and packaged pilot

Two Chromium sessions opened the same paused role through the production
Next.js build, authenticated proxy and PostgreSQL-backed API. A name-only
edit preserved the 600-second cadence, approval requirement, grants, budget
and adapter settings. The second editor received a conflict, reloaded the
current definition and could save again.

The bundled API, two packaged polling workers and a deterministic HTTP
report receiver ran on an isolated Docker network. The existing PostgreSQL
volume retained both earlier role IDs across migration and container
replacement. The pilot declared a 60-second minimum hold, a 30-second
approval-to-effect limit and zero duplicate or premature receiver calls.

One worker restarted while the original review was pending. Its approval
ID and scheduled input survived a 64.94-second observed hold. Two approved
occurrences produced two POSTs, two successful runs and two linked artifacts.
Each recorded USD 0.02 against a USD 0.10 ceiling. The report receiver
appended every POST. It recorded zero calls before approval and zero duplicates.

| Occurrence | Approval request to report | Persisted approval to report | Linked run |
|---|---:|---:|---|
| First | 1.690 s | 0.445 s | `run_01m8ry4tmta6tr15bpfk9098x5` |
| Second | 2.674 s | 1.315 s | `run_01m8ry6vk55gj3kcq7kg5rk5r8` |

Image ID was `sha256:11ce81ba85f652ee172ad8b1146e2d7ecbc429858454d0b6715e2a6d8d5d9794`.
PostgreSQL 18 also passed upgrade, downgrade by one revision, and upgrade
again. The role pointer and deferred run foreign key followed the migration
in both directions. The pilot used synthetic reports and charges. Live
business ownership, provider billing and target-environment acceptance remain
open. [Worker deployment](../guides/operations.md) · [Governance runbook](../runbooks/product-governance.md)

### Counterexamples and regression coverage

- **Approval across a restart.** With a 60-second cadence, the previous
  scheduler created another approval when the first request crossed a slot
  boundary. Approving the original request could no longer release it. Two
  real polling processes now reuse the original request after restart. Each
  subsequent eligible occurrence requires its own approval.
- **Local settlement after an external effect.** The HTTP fixture persisted
  its report before the API process was killed with SIGKILL. A second worker
  observed the existing reservation. The test advanced only the dead owner's
  lease expiry, then required a scoped operator and an explicit reason.
  Recovery recorded one failed run at the reserved ceiling. The receiver
  observed one POST. A newer work-linked run can no longer hide that lease.
- **Policy changes.** Comparing only the present settings cannot detect a
  change followed by a return to the original policy. The role and approval
  are locked before invalidation. Concurrent role edits use an optional timestamp
  precondition. A stale editor receives `409 agent_role_changed` and must
  reload the current definition. A frozen clock allowed two stale writes
  to share a timestamp. A simultaneous pause also revived a terminated role.
  Under the row lock the new version is at least the previous version plus
  one microsecond. By induction, each write has a unique later version.
  Both policy saves and lifecycle commands check the observed version.
- **Page order.** Two newer opt-out roles previously hid an eligible role
  from every limit-one poll. Filtering before the limit and resuming by
  agent ID visits each eligible role once per sweep for a fixed company
  roster. A newly eligible role behind the cursor is picked up on the next
  sweep. The claim rechecks role configuration under a lock.

[Multi-process cases](../../tests/integration/test_recurring_worker_runtime.py) ·
[Claim and settlement cases](../../tests/control_plane/test_execution_governance.py) ·
[Page and query bounds](../../tests/integration/test_recurring_work_acceptance.py)

For a positive integer cadence `d` and epoch second `t`, Euclidean division
gives exactly one multiple `s = d * floor(t/d)` with `s <= t < s + d`.
The scheduler key includes the role, `d` and `s`. For one role, equal keys
therefore imply equal cadence and slot start. The earlier key included only
the quotient. For cadence 300 on February 2 and cadence 301 on April 11,
2026, both quotients were 5,900,000. PostgreSQL cases cover exact historical
replay and a distinct new execution. Boundary tests exercise UTC offsets and
microseconds on both sides of a slot. The proof covers representable slot
starts. Crash recovery and external effects use the process tests above.
[Occurrence arithmetic](../../shared/control_plane/domain/agent_wakeup_adapter.py) ·
[Boundary properties](../../shared/control_plane/tests/test_agent_wakeup_adapter_domain.py)

### Idle scan performance

Eight alternating warm pairs per page size ran the production scheduler and
store against the same PostgreSQL 18.7 fixture on a shared host. The fixture
had 500 opted-in roles, each with one recently completed run and no leases.
The base was `2408351`. Revision `d9cd12628` contains the updated scheduler and query.
The [controlled replay](idle-heartbeat-replay.md) separates fresh tables from tables with PostgreSQL statistics.
[Scheduler](../../shared/control_plane/scheduler.py) ·
[PostgreSQL projection](../../shared/control_plane/agent_operation_store.py)

| Roles checked | Base median | Updated median | SELECTs before → after | Median paired speedup |
|---:|---:|---:|---:|---:|
| 10 | 128.19 ms | 44.14 ms | 11 → 1 | 2.64× |
| 100 | 1,201.37 ms | 42.50 ms | 101 → 1 | 30.11× |
| 500 | 7,508.13 ms | 65.56 ms | 501 → 1 | 107.93× |

The replay measured 9.56× on fresh tables and 46.66× after `ANALYZE` for 500 roles.
The original run did not record the state of the planner statistics.
These timings cover idle page reads and scheduler processing. End-to-end
operator latency, deep lease history, provider execution and multi-tenant
contention still need representative measurements.

The established source filter counts 154,572 implementation lines in 1,340
files, up 778 lines from the preceding phase. The original size target is
74,331 lines. The historical defect inventory and proofs outside the
documented invariants remain open.

## Physical retention batches on 2026-12-27

The [retention store](../../shared/control_plane/retention_store.py) still locks the company and selects eligible rows with `SKIP LOCKED`.
It deletes published events for the locked audit IDs together.
It reads existing knowledge tombstone IDs once for the locked pointers.
An empty group skips its operation. Each existing tombstone keeps its original actor, version and time.

The [mixed-batch check](../../tests/integration/test_physical_retention.py) gives each eligible audit two published events.
An older audit has both pending and published events. Both must survive.
One pointer already has a deletion marker. The others have expired.
Each sample commits, verifies the receipt, replays the request and checks the remaining IDs.
A separate local run held one audit and one pointer in a second session.
Preview and apply skipped both. Rolling back restored the original rows and allowed the same request key after unlocking.

### Store measurements

A used `206281dc33a839f7184a7cf03438160c344ad14b`. B batched the two operations.
Each size counts eligible audits and knowledge pointers separately.
Times cover `apply` and flush on a connection used for setup. They exclude setup, commit, replay and verification.
One SQLAlchemy `before_cursor_execute` event counts as one call, even for an entire `executemany` batch.
This count cannot establish network trips or the number of statements PostgreSQL executed.

| Size | Cursor calls A → B | Median ms A → B | Median ratio | P95 ms A → B |
|---:|---:|---:|---:|---:|
| 1 | 10 → 10 | 108.6 → 85.5 | 1.27× | 221.2 → 231.1 |
| 100 | 604 → 11 | 2,213.2 → 197.4 | 11.21× | 3,811.2 → 462.1 |
| 1,000 | 6,004 → 11 | 16,091.3 → 1,253.7 | 12.84× | 46,406.3 → 2,518.2 |

All 120 timed samples and 24 warmups passed. The one-row P95 rose by 4.5%.
Host load varied. At size 1,000, block medians ranged from 8,960 to 29,529 ms on A and 801 to 1,912 ms on B.
The largest batch reduced cursor calls by 99.8%. The workflow latency target remains open.

### Repeat the retention measurement

Use disposable PostgreSQL 18.7 and set `TEST_DATABASE_URL` to its asyncpg URL.
Use Python 3.12.12, SQLAlchemy 2.1.10 and asyncpg 0.31.0.
Run from B at the repository root with assertions enabled.
The shared fixture file had SHA-256 `e0c8926fa3d096081c0554afd602e1f3d0b3b4ee88171b762b0f8bc4a0240dac`.

~~~bash
set -eu
fixture="$PWD/tests/integration/test_physical_retention.py"
baseline="$(mktemp -d)/before"
git worktree add --detach "$baseline" 206281dc33a839f7184a7cf03438160c344ad14b
for tree in "$baseline" "$PWD" "$PWD" "$baseline" "$PWD" "$baseline" "$baseline" "$PWD"
do
  (
    cd "$tree"
    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$PWD" python - "$fixture" <<'PY'
import asyncio
import runpy
import sys

measure = runpy.run_path(sys.argv[1])["_measure_mixed_batch"]

async def run():
    for size in (1, 100, 1000):
        for attempt in range(6):
            calls, ms = await measure(size)
            print(size, attempt, calls, ms, flush=True)

asyncio.run(run())
PY
  )
done
git worktree remove "$baseline"
rmdir "$(dirname "$baseline")"
~~~

The block order is ABBA BAAB. Exclude attempt zero at each size in every block.
Pool the remaining 20 times per version and size. Use the median and the 19th smallest time for P95.

## December maintenance results

### Workflow latency and source size

The [December 27 command comparison](control-plane-command-connections.md#local-command-comparison-on-2026-12-27) includes 176 measured attempts and 16 warmups.
Its sequential acceptance median was 2,280.8 ms and its p95 was 4,474.5 ms on the candidate.
Both exceed the original targets. The earlier reference remains fixed across host changes.

The original source rule counts 158,643 lines at `98b2fe992`, including scripts.
The comparison command and driver fields add 196 implementation lines. This leaves 158,839 lines, 84,508 above the target.
The test files count separately under the original [source rules](#source-size).

The frozen sequential workflow reference is 516 ms at p50 and 796 ms at
p95. A 100× improvement would require at most 5.16 ms and 7.96 ms with
the same accepted evidence, effects and cost. The paired reassignment trial
verified 16/16 outcomes in each arm, charged $0.02 per outcome and used no
model tokens. Acceptance p50/p95 increased from 1,936/3,907 ms to
2,804/8,763 ms in this trial. The PostgreSQL change fixed two concurrent
write failures and reduced SQL calls per workflow. [Command trial](control-plane-command-connections.md#reassignment-and-blocking-under-concurrent-writes)

The [December 28 comparison](control-plane-command-connections.md#matched-product-comparison-on-2026-12-28) retains those targets.
The [source count](#source-size) at `c4f625a562d4dd2171dc3c1926d1c0e426adcc8f` was 157,624 implementation lines in 1,361 files.
Retiring the unserved dashboard removed 1,138 lines in #636. Batch review added 32 in #637.
The measured tree remains 8,962 lines above the starting point and 83,293 above the half-size target.
The matched serial median improved by a factor of 1.055. The p95 ratio was 0.971.
At four clients, 19 of 64 baseline attempts and all 64 candidate attempts passed verification.
The [driver calibration](control-plane-command-connections.md#loopback-calibration-on-2026-12-28) reports transport effects separately.

The [same filter](#source-size) counts fixtures with tests.
The last two revisions postdate the command comparison.

| Revision | Implementation | Tests | Documentation | Locks | Generated | Other | All text |
|---|---:|---:|---:|---:|---:|---:|---:|
| `c4f625a5` | 157,624 | 151,774 | 42,611 | 18,983 | 337 | 17,207 | 388,536 |
| `af3c2bd6` | 159,841 | 158,326 | 43,554 | 18,983 | 337 | 17,376 | 398,417 |
| `73728f24` | 159,643 | 158,900 | 43,872 | 18,983 | 337 | 17,379 | 399,114 |
| `820e933b` | 159,823 | 158,181 | 43,548 | 18,983 | 337 | 17,376 | 398,248 |
| `c12ac080` | 159,551 | 161,574 | 44,486 | 19,563 | 337 | 17,451 | 402,962 |

At #684, the 1,368 implementation files contained 159,643 lines.
That leaves 85,312 lines to remove to reach 74,331.
The 607 test lines removed in #684 do not count toward that target.

The [mixed browser comparison](operator-mix.md) used the last two revisions.
From #670 to #720, implementation code fell by 272 lines and test code rose from 157,711 to 161,104 lines.
The Tests column also counts fixtures and other text in test directories.
At #720, 1,372 implementation files contained 85,220 lines more than the target.

The fixture requires a newly launched process to supply its report before
acceptance. On this shared host, 64 warm CPython 3.12.12 subprocess launches
with the fixture command, a temporary working directory and verified JSON
output took at least 21.72 ms, with a median of 83.01 ms. This isolates a
necessary step for that adapter. Host scheduling and interpreter startup
are part of this sample. It cannot establish a latency floor on other
machines or for other adapters. [Synthetic report command](../../scripts/roadmap_acceptance_server.py)

The original size target is 74,331 implementation lines. The same
`git archive` counter applied to the starting revision and the combined
code and tests from PRs #503–#515 gives the following totals. The second
column of measurements excludes this receipt. Its Git tree is
`6da6f47764a1a250ca9413f4a4858c2ade9b5ff7`.

| Disjoint bucket | Start at `d9cd12628` | Combined | Change |
|---|---:|---:|---:|
| Implementation | 154,572 | 154,250 | −322 |
| Tests | 126,816 | 127,465 | +649 |
| Documentation | 37,912 | 38,091 | +179 |
| Generated | 337 | 337 | 0 |
| Locks | 19,145 | 19,145 | 0 |
| Other text | 15,322 | 15,323 | +1 |
| **All tracked text** | **354,104** | **354,611** | **+507** |

The implementation still exceeds the target by 79,919 lines. The largest
verified removals were unmounted Requirement Manager middleware, an unmounted
home banner and ten copies of an outbox decoder. The mounted middleware,
runtime delivery policies and persisted envelope fields have executable
checks. Runtime entry points, migrations and external integrations require
evidence from their callers and deployment contracts before removal.

### What the status machines establish

The earlier rank argument bounds the number of status changes. An ordered
trace follows from the same cases. Starting with an empty buffer, rejection
and same-status approval replay preserve both state and buffer. An allowed
edge copies only the status and appends exactly one event with the previous
status, target and original identity. Induction over a finite sequence gives
the status after every prefix and the exact list of successful changes in
order. Draining copies and clears that list. This covers one in-memory
aggregate, valid enum requests, successful memory operations and calls
through its public methods. The two-step tests check all 216 AgentRun paths
and 125 ApprovalRequest paths against independent expected graphs.
[Run aggregate](../../shared/control_plane/domain/agent_run.py) ·
[Approval aggregate](../../shared/control_plane/domain/approval_request.py) ·
[Executable properties](../architecture/testing-strategy.md#21-domain-unit-tests)

The latest run's terminal status cannot establish that an agent is idle.
A running earlier job and a later successful job are a counterexample.
The UI property exercises all 288 combinations of two loaded statuses,
encounter order and role lifecycle. A guarantee about runs outside the
loaded evidence window would require additional information from the
server. Native receipt replay has a separate proof with a retained-key and
terminal-response assumption. [Home status](../overview/product-model.md) ·
[Receipt retention](../runbooks/native-executor.md)

### Evidence still needed

At the starting revision `d9cd12628` (2026-12-01 14:13:42 UTC), 29 of
379 public non-merge commit subjects carried a conventional fix prefix.
A separate GitHub audit found 347 public PRs merged by that cutoff and
zero closed standalone issues labeled `bug`. Two PRs illustrate why the
commit count misses fixes. The connection-starvation and deadlock fix was
squashed with a `perf` subject, and the worker deployment fix lost its
`fix` prefix on merge. The repository has PostgreSQL command-contention
tests and worker/Compose contract checks for these cases. Historical
internal incidents and fixes require their own source inventory before
a coverage denominator can be established. [Connection contention #487](https://github.com/Wisdoverse/Wisdoverse-Cell/pull/487) ·
[Worker deployment #500](https://github.com/Wisdoverse/Wisdoverse-Cell/pull/500)

The live pilot still needs a target environment, a responsible business
reviewer and a source of provider charges. The M3 PostgreSQL case uses
frozen synthetic evaluations. Target staging observations, release SLOs
and operator sign-off remain open.

### Full-suite verification on 2026-12-02

An unfiltered Python run on the public tree of `c2958ba0d` collected 5,767
cases. It passed 5,730, failed 10 and skipped 27 in 3 h 27 min 38 s.
All collected cases have a terminal result. The fixture used Python 3.12.12,
PostgreSQL 18.7, Redis 8.12, JetStream 2.12.7 and Milvus 2.6.10. Embeddings
used cached model weights offline with one CPU thread. Benchmark timing was
disabled. The skips comprised 13 marked resilience cases, eight deployed
gateway/service checks, five real-LLM opt-ins and one benchmark with no
fixture requirements. Milvus needed a restart late in the suite after the
live vector cases passed.

| Failed cases | Observation and follow-up |
|---:|---|
| 1 | The store drained work-item events after the locked transition. The architecture requires the application to drain them. Return the updated record and its undrained aggregate to the use case. The global rule remains in place. All 236 architecture cases and all 32 selected work-item and outcome cases passed on the correction. [Command evidence](control-plane-command-connections.md#reassignment-and-blocking-under-concurrent-writes) |
| 1 | The QA restart fixture cut a real handler off before its injected commit failure. This reproduced on the starting revision. With the runtime budget and an explicitly aged pending Redis entry, both PostgreSQL verified-source cases passed. [Restart fixture](../../agents/qa_agent/tests/integration/test_verified_source_postgres.py) |
| 1 | The L1 integration test read SQLite before background work finished. The original sometimes passed and sometimes failed on the starting revision. Both cases passed using the agent's shutdown barrier. Suppressing post-execution work failed the rejection case before it could count an absent candidate as a correct rejection. [Evolution integration](../../shared/evolution/tests/test_integration.py) |
| 1 | The NATS default test observed three replicas. The launcher had no override and the exact source of the value in the full process is unresolved. A legitimate process override reproduced the original assertion. Isolating the default and checking configured values passed all 37 configuration tests with and without that override. [NATS configuration cases](../../tests/unit/test_config_secrets.py) |
| 2 | The pool-one command child and the broker-backed Dev-to-QA first completion exceeded their 120 s and 30 s harness deadlines. Both exact cases passed on isolated reruns with their original guards. The aligned four-worker case passed in the full run. The two broad-run timeouts remain observations with unresolved causes. [Command test](../../tests/integration/test_control_plane_command_connections.py) · [Delivery test](../../tests/integration/test_dev_qa_delivery.py) |
| 4 | All four fresh-interpreter agent imports exceeded the 60 s watchdog and again timed out in isolated runs. A separate 600 s diagnostic used the same import and module checks. QA, PJM, Dev and Requirement Manager all exited successfully with zero sibling runtime modules. They took 249.69, 130.99, 72.67 and 43.87 s wall time respectively, with 8.84–12.45 s child CPU per import. [Import check](../../tests/unit/test_runtime_standalone_startup.py) |

The full-run counts above remain attached to their tested revision. Scoped
reruns distinguish observed failures, repaired regressions and diagnostic
limits. The repaired runner fixture also passed all 35 acceptance-runner
cases within the full run. The public selection passed 882/882 in its
separate integration check.

At the work-item collection correction `670abc3ef`, the archive counter
reports 154,264 implementation lines, 127,704 test lines, 38,218
documentation lines, 337 generated lines, 19,145 lock-file lines and 15,323
other text lines. That is 354,991 tracked text lines. Implementation fell
by 308 lines from `d9cd12628` and remains 79,933 above the original target.

### Full rerun and final regression selection

The next unfiltered run used Git tree
`0e6abad3549f811b99518e3f8c1ff94da043a6a7`, which combined the
work-item correction, fixture repairs and the first deferred SDK change.
With the same Python, isolated services, offline model and original
deadlines, pytest passed 5,733 cases, failed ten and skipped 27 in
1 h 00 min 14 s. All 5,770 collected cases finished.

The work-item architecture check, QA restart, evolution cycle, default NATS
config, single-connection workflow and broker-backed Dev-to-QA recovery
passed in the full run. Each of the four fresh runtime processes imported
only its own agent and left the Feishu SDK unloaded, in 6.88–14.59 s.

Eight Feishu tests failed when an earlier coordinator test installed a
process-wide import hook that substituted mocks for the SDK. With the hook
removed, all 223 coordinator and shared Feishu tests passed together with
network connections blocked. Real SDK response parsing also verified
the tenant-token repair. The remaining two failures hit outer process
deadlines for the aligned four-worker workflow (120 s) and the concurrent
migration rehearsal (40 s). Both tests passed in the preceding broad run.
[Coordinator compatibility tests](../../services/orchestration/coordinator/tests/unit/test_agent_compat.py) ·
[Feishu SDK tests](../../shared/integrations/feishu/tests/test_client.py) ·
[Migration rehearsal](../../tests/integration/test_dev_migration_rehearsal.py)

On the final code and test tree `76ebc7a5d757fa1c72b0853aabc89e55162a2862`,
a single 22-case selection passed with zero skips in 150.73 s. It ran the
coordinator compatibility module before all eight Feishu failures, included
both timed-out integration cases, and exercised six SDK response cases and
the 40-shape structured log property. The aligned workflow took 39.89 s
and the concurrent migration check took 20.35 s under their original limits.
The validation receipt was the only subsequent file change. The latest
unfiltered run and this final selection have distinct results.

## Structured log property on 2026-12-02

For the masking fixes in `ec45a91` and `c6c58da`, the [structured log
property](../../shared/observability/tests/test_privacy.py) wraps one synthetic record in every sequence of zero through
three dictionary, list, or tuple layers. It checks full output equality against
literal expectations for field masking, text masking, and preserved diagnostics.
The 40 shapes cover acyclic paths with ordinary keys and fixed sibling values.
The test fails on the tuple case when an isolated copy skips tuple traversal.
Deeper nesting, other object types, and logger serialization are outside this
check.

## Dev workflow history reads

The Dev runtime recovers the first qualifying intake, the last qualifying plan
and the last qualifying trace for a task. On public trunk `d9cd12628` the
repository transferred every matching payload. PostgreSQL now computes the
minimum or maximum timestamp over the same task and predicate in one statement.
Only rows at that timestamp and rows with unknown timestamps reach Python.
For an all-undated history every matching row remains a candidate.
The original comparison used Python equality, which allowed distinct JSON values to compare equal.
Neither query defines an ordering between ties. The [PostgreSQL regression](../../tests/integration/test_dev_qa_delivery.py)
checks the three readers, ambiguity and the number of rows actually returned.

Paired loopback measurements used PostgreSQL 18.7 and the same session and
seeded rows for both readers. Each task had distinct timestamps one second
apart. Each plan held a revision number and one pseudorandom hex string
(`random.Random(1903)`). The old and new readers alternated order on each of
10 warmup pairs and 40 measured pairs. Each read returned the latest revision.

| Matching plans | Latest payload | Base median | Updated median | Faster pairs |
|---:|---:|---:|---:|---:|
| 4 | 2,078 bytes | 34.58 ms | 46.50 ms | 14/40 |
| 32 | 8,223 bytes | 91.17 ms | 67.99 ms | 24/40 |
| 256 | 16,416 bytes | 266.03 ms | 27.08 ms | 39/40 |

At 256 plans the median paired latency difference was −244.21 ms. Both
measurement runs favored the old reader on the four-plan fixture, and the
32-plan result changed direction between runs. The shared host had variable
load. The deterministic gain is reduced transfer at depth. Production history
depths and workflow-to-accepted-artifact p50 and p95 remain separate measurements.

### Dev history identity on 2026-12-26

On `77563b1`, two plans with identical timestamps differed only in a nested configuration value.
Reversing insertion order changed the returned value and the approval hash for both `true` versus `1` and `1` versus `1.0`.
The same comparison affected original intake.

For a fixed task and predicate, a dated row can qualify only at the selected minimum or maximum timestamp.
An undated row can precede or follow every dated row.
The query returns all these candidates in one statement.
An empty result gives no history.
Any ordering returns the same projected value if all candidates agree.
Otherwise the reader raises an ambiguity error before it returns any candidate.

The [reader](../../agents/dev_agent/db/repository.py) compares decoded intake and plan values as sorted JSON.
Object key order does not matter. Array order and scalar types matter.
The trace reader compares only nonempty trace strings.
These checks apply to decoded values within one statement. They cannot recover differences lost during storage or decoding.

The PostgreSQL test checks 259 ordered histories per reader.
It combines zero to three rows with two values and three timestamp choices, including an unknown time.
An independent pairwise test selects rows without an earlier or later competitor, as applicable.
Forty additional histories cover typed conflicts and dominated rows for plans and intake.
Each read must issue one query and transfer the predicted number of candidates.

## Chat transcript trimming

Durable chat persistence trims each transcript against a 512 KiB UTF-8 JSON
target. The trim still serializes the whole input once before removing
messages, so invalid values raise the same errors even if they would
otherwise be discarded. When over budget, it serializes each removed
message once and subtracts its bytes and the default two-byte separator.
Each trim removes its prefix in one list operation. The chronological
suffix, retained oversized singleton, and size and orphan-trim event order
follow the previous behavior.

The [bounded oracle](../../agents/chat_agent/tests/test_conversation_aggregate.py) serializes every complete suffix independently and
checks the retained list and both events. It enumerates 341 histories with
up to four messages and tests each suffix byte count and the adjacent
limits. Fixtures include multi-byte text, JSON escapes and nested objects.
Invalid-value tests include circular data, an unpaired surrogate, and
serialization error precedence when both error types are present.

Paired measurements compared the aggregate's trim method to revision
`f5ad08985` using Python process CPU time on the same host. The fixture
alternated assistant and user messages and repeated UTF-8 text with
quotes and newlines to create each sized message. Old and new ran in
alternating order after two warmup pairs per fixture. Each pair checked
the returned transcript and event sequence. The first two shapes use
the configured 40-message history cap. The stress shape uses five times
that cap. All inputs use the real 524,288-byte repository limit.

| Fixture | Messages | Input bytes | Retained | Pairs | Base median CPU | Updated median CPU | Median paired speedup |
|---|---:|---:|---:|---:|---:|---:|---:|
| At history cap, below byte limit | 40 | 256,130 | 39 | 21 | 2.652 ms | 2.689 ms | 1.01× |
| At history cap, above byte limit | 40 | 2,733,650 | 7 | 11 | 341.851 ms | 29.501 ms | 10.91× |
| Stress, above both limits | 200 | 5,128,790 | 19 | 5 | 3,449.168 ms | 66.493 ms | 50.88× |

These measurements cover synthetic transcript trimming. Database
persistence, LLM processing, and workflow latency were outside the timed
region.

## Runtime cold imports

The four 60-second failures in the December 2 full run prompted a fresh
QA import trace. On the prior adapter, importing the QA app took 76.52 s
with Python import tracing enabled. The root Feishu SDK import accounted
for 55.41 s. QA reached the generated SDK while loading its notifier.
Dev and PJM also import the shared integration, and Requirement Manager
constructs its messenger while wiring the app.

Feishu client configuration and signature checks can now run without the
generated SDK. On the first SDK operation the adapter loads the package
in a worker thread and builds its client on demand. A Feishu credential
health check is one such operation. An offline cold-use probe made two
concurrent token calls through real SDK request builders and a stubbed
SDK response. Both used the same client. The first use took 13.14 s
on this host. A failed import can be retried. [Adapter checks](../../shared/integrations/feishu/tests/test_client.py)

The public gate collects coordinator compatibility tests before Feishu tests.
The former coordinator import hook replaced the real SDK with mocks in this
order. The coordinator tests now use the installed dependencies.
The installed Feishu SDK version 1.6.2 keeps the tenant token in the raw
response. The adapter also accepts a modeled token field when available.
Offline tests use the real SDK parser and reject missing or malformed tokens.

Six fresh QA imports ran on one host with Python 3.12.12, Control Plane
disabled, and the same installed packages. The three pairs ran in
base/change, change/base and base/change order. Every child checked the
four health/status paths and sibling-module isolation. The baseline
was `62fa28c53`. The table gives medians across the three observations
for each implementation. A fresh interpreter can reuse the host file cache.

| QA application import | Wall time | Process CPU | Feishu SDK modules in the interpreter |
|---|---:|---:|---:|
| Previous adapter | 32.71 s | 6.55 s | 9,128 |
| Deferred SDK | 8.30 s | 2.25 s | 0 |

All 16 standalone runtime tests passed in the focused check. Four fresh
interpreters imported QA, PJM, Dev and Requirement Manager within the
original 60-second limit, with zero sibling runtime modules and zero
Feishu SDK modules. The public test gate includes that check. These
observations cover application import. Server lifespan, the business
workflow, and real provider response time have separate acceptance
criteria. [Runtime checks](../../tests/unit/test_runtime_standalone_startup.py)

The archive counter reports 154,303 implementation lines after this
correction, 269 fewer than the 154,572 at the start of this batch.
The original half-size threshold is 74,331 lines, a remaining gap of
79,972 lines.

## OpenProject sync on 2026-12-25

The archive counter measured 154,303 implementation lines at `01657d1` and 154,635 after the [M2 changes](https://github.com/Wisdoverse/Wisdoverse-Cell/pull/534).
The gap to 74,331 lines is 80,304.

The previous sync projected 100 of 101 visible work packages. It also created two Bitable records after a lost acknowledgement and retry.
The [operator cases](../../tests/integration/test_requirement_delivery_handoff.py) require complete projection and one accepted create for that work package.
These cases measure correctness. The 100× accepted-workflow latency target and historical property coverage remain open.

## PJM approval and recovery on 2026-12-25

The [PJM evidence](pjm-approved-writes.md) covers confirmed OpenProject IDs, lost acknowledgements and human approval.
The archive counter measured 155,987 implementation lines after this change, up 1,352 from `71b11c2`.
The gap to 74,331 lines is 81,656. The recovery work adds no table, worker or queue.
The failure subsets cover two plan shapes. They do not prove all workflows or historical fixes.

## Concurrent execution settlement on 2026-12-25

The [command sample](control-plane-command-connections.md#concurrent-command-sample) verified 9 of 24 attempts on `e2377f1` and 24 of 24 with company-first settlement.
Six baseline attempts started a process without recording a charge. The revised path recorded one charge per process.
The [recovery cases](control-plane-command-connections.md#late-responses-after-recovery) also cover late responses and rollback after a failed settlement.
The archive counter measured 156,018 implementation lines, up 31 from `e2377f1`.
The gap to 74,331 lines is 81,687. The 100× end-to-end target remains open.

## Requirement intake and recovery

The [intake follow-up](requirement-intake-recovery.md) replaces the 13 disabled resilience scenarios with active checks at their owning boundaries.
It also restores the skipped benchmark and records the limits of the Feishu replay guarantee.
The earlier suite counts describe the source tested at the time.
The archive counter measured 155,946 implementation lines, up 55 from `69e85f4`.
The gap to 74,331 lines is 81,615.

## Outbox publication and replay

Sharing the two conditional updates removed 155 implementation lines.
The gap to 74,331 lines is 81,560. The archive counter includes this table.

| Revision | Implementation | Tests | Documentation | Lock files | Generated | Other |
|---|---:|---:|---:|---:|---:|---:|
| PJM release checks (`b34c468`) | 156,046 | 131,738 | 38,835 | 19,133 | 337 | 15,348 |
| Outbox update | 155,891 | 132,014 | 38,913 | 19,133 | 337 | 15,351 |

On 2026-12-25, the [confirmation case](../../tests/integration/test_requirement_delivery_handoff.py) returned HTTP 200 on `89d4ad6`.
A second dispatcher had published the event through Redis. A delayed failure reopened the PostgreSQL row.
The next scan sent the same event again.

The [owner tests](../../tests/integration/test_outbox_delivery.py) check 12 outbox implementations.
Ten stores overwrote the first publication on both late-result orders. Dev and Channel preserved it.
Channel also lost one attempt when a second result waited for a concurrent failure to commit.

### Event staging

The [shared mapping](../../shared/infra/outbox.py) projects eight fields into each owner's existing table.
Control Plane and Identity retain the event timestamp. The other ten owners use their row creation time.
Channel computes its initial state locally. Every owner keeps its transaction and delivery lifecycle.

On `d88a79c`, the archive counter measured 157,654 implementation lines.
The isolated extraction reduced that count by 78 lines across the same 1,349 files.
The original half-size target remains open.

A local PostgreSQL control replaced the trace ID with the correlation ID in each store.
All 26 previous tests passed with that error.
The revised tests caught it in both event sequences for all 12 stores. Two competing Channel cases remained green.
The unchanged inputs passed all 26 tests. A separate two-session probe passed all 48 overlapping writes.

### Persisted delivery fields

The [event checks](../../shared/schemas/tests/test_event_schema_version.py) extend the example from `7426e6e`.
They cover every combination of two choices for four inputs.

| Input | First value | Second value |
|---|---|---|
| Trace ID | Absent | Present |
| Correlation ID | Absent | Present |
| Retry count | 0 | 3 |
| Schema version | 1.0 | 2.0 |

Each case checks the stored identifiers, source, timestamp, metadata and nested payload after reconstruction and a JSON round trip.
Changing the original list or dictionary leaves the event unchanged.
Dropping correlation when the trace was absent failed four cases.
Replacing zero retries with a positive count failed eight.
The original example passed both deliberately altered decoders.

The [QA checks](../../tests/integration/test_qa_acceptance_runs_defaults.py) extend `96091c6` on migrated PostgreSQL.
Each raw insert independently includes or omits `files_changed` and `notification_summary`.
An omitted list becomes `[]`. An omitted object becomes `{}`.
Supplied fields retain their JSON values after commit.

Three isolated database triggers simulated lost files, a lost notification summary and a boolean changed to an integer.
The original omission check passed all three faulty variants.
The expanded test rejected all three after comparing the notification summary as JSON.
Each case removed its own committed row before checking the result.
These bounded checks leave other payloads, broker delivery and provider behavior open.

### Overlapping writes

A separate local PostgreSQL probe used two sessions and one event per case.
It held the first update open until `pg_blocking_pids` showed that the second writer was waiting.
After both transactions finished, a fresh session checked status, attempt count, error and publication time.

| First result | Waiting result | Correct before | Correct after |
|---|---|---:|---:|
| Success | Success | 2/12 | 12/12 |
| Success | Failure | 2/12 | 12/12 |
| Failure | Success | 11/12 | 12/12 |
| Failure | Failure | 11/12 | 12/12 |

### Invariant and limits

Consider a retained row with a fixed event ID. The owner stages it as pending with zero attempts.
The [shared updates](../../shared/infra/outbox.py) match that ID only while pending.
Each matching update adds one attempt. Failure records the error and keeps the row pending.
Success clears the error and records the publication time. A rollback leaves no committed transition.
The [Channel repository](../../services/gateways/channel/db/repository.py) locks and refreshes the row before its lifecycle calculates the same transition.

Under [PostgreSQL Read Committed](https://www.postgresql.org/docs/18/transaction-iso.html#XACT-READ-COMMITTED), a waiting update rechecks its condition against the committed row.
After the first committed success, no result can match the pending condition.
Induction over subsequent results preserves every field of that receipt.
This argument covers these result methods while the row exists. It excludes older writers, manual repairs, deletion and recreation.

The broker operates outside the transaction. Two senders can read the same pending event.
In a Redis probe, a delayed failure produced two stream entries before the fix and one after it.
Losing an acknowledgment after a successful send produced three entries before the fix and two after it.
All copies carried the original event ID. The [operator procedure](../runbooks/product-governance.md#recover-outbox-publication) covers old rows and uncertain effects.

## Closing work after a replacement review

The same artifact can have two acceptance receipts with different reasons.
In three successive API processes, a stale request for the first receipt completed work under the second receipt.
The response returned HTTP 200. One closure audit was stored.

Consider calls with a non-null `expected_acceptance_id` on PostgreSQL under Read Committed.
Both [review](../../shared/control_plane/outcome_store.py) and [closure](../../shared/control_plane/work_item_store.py) lock and refresh the same company-scoped work row.
Assume the transaction retains this lock until commit or rollback.
For each competing review, there are three cases.

| Review relative to the close lock | Receipt observed by closure |
|-----------------------------------|-----------------------------|
| Committed first | The replacement ID after acceptance, or no ID after rejection |
| Rolled back first | The previously committed ID |
| Waiting for closure | The ID at lock acquisition |

Each committed review updates the pointer. Each rollback leaves it unchanged.
Induction over earlier reviews gives the last committed pointer at lock acquisition.
The lock prevents a competing review from replacing it before completion.
A mismatch fails before transition or replay. A match still requires valid evidence.
This transaction argument assumes a supplied precondition, the current server and writes through the same protocol.

The [Lean model](../../proofs/Evidence.lean) starts after a review replaces or clears receipt A.
It covers every finite sequence of writes, removals and retained values that never writes A again.
A close guarded by A returns `acceptance_changed`, preserves completion status and adds no closure audit.
If the caller omits A or substitutes B, a valid close can record B.

The [SQLite comparison](../../tests/lean_conformance.py) checks five pointer observations and twelve close decisions against the model.
It reads the stored status, the two distinct receipt IDs for one artifact and the audit details.
Cases include rollback, rejection, a newer run and replay after successful closure.
The model assumes serialized updates, a valid transition and no active lease.
Its evidence failure covers `accepted_artifact_required`. Database isolation and the browser require separate checks.

Eight local checks preloaded the original row and waited for PostgreSQL to confirm the close request was blocked.
They crossed both review verdicts, commit or rollback and the original or replacement ID.
Only a current acceptance allowed completion. Every other request preserved the blocked state and recorded no closure.
The [restart test](../../tests/integration/test_recurring_worker_runtime.py) checks stale requests before and after a successful close.

The [competing commands](../../tests/control_plane/test_outcome_acceptance.py) start with a committed acceptance A.
The second session reads the original work item before the first command.
PostgreSQL must confirm that the second command waits for the first transaction.
Each row below runs once with an acceptance B and once with a rejection B for the same artifact.

| First command | First transaction | Committed result | Conflict on the losing command |
|---|---|---|---|
| Close with A | Commit | One close linked to A | B returns `work_item_closed` |
| Close with A | Rollback | B replaces or clears A | Close with A returns `acceptance_changed` on retry |
| Review B | Commit | B replaces or clears A | Close with A returns `acceptance_changed` |
| Review B | Rollback | One close linked to A | B returns `work_item_closed` on retry |

A fresh session checks the work, both review pointers, receipts and audit history.
The test advances the close command's clock by one second.
Replaying the winning command and retrying the losing command must preserve the committed snapshot.
These eight schedules cover two writers and one work item.
Removing the locked row refresh from either command broke two schedules for that command.
Ignoring the supplied acceptance ID broke four schedules. The earlier duplicate-command test passed all three mutations.

The lock cannot tell which receipt the operator reviewed.
In Chromium, a second review committed before the browser received the first response.
The refreshed list showed the second receipt. The previous workbench submitted it and closed the work with one audit entry.

The [workbench test](../../frontend/e2e/control-plane-workflow.spec.ts) changes the receipt on the same artifact before the click.
The workbench keeps the original response for that company and work item.
A different receipt blocks closure until another review or explicit confirmation after reload.
The confirmation belongs to one acceptance and artifact pair. A change to either ID clears it.

### Process cleanup during cancellation

The [process runner](../../shared/control_plane/agent_runner.py) owns the temporary workspace until it observes the group leader exit.
Consider exceptional cleanup after the runner sends the stop signal and closes the pipes.
Assume the operating system reports exit and the wait operation either returns or raises cancellation.

With zero interruptions, the wait returns before workspace cleanup.
Suppose the order holds for up to `n` interruptions.
For `n + 1` interruptions, the runner records a cancellation and repeats the wait without releasing the workspace.
At most `n` interruptions remain, so the same order holds for `n + 1`.
After exit, the runner propagates the last cancellation it received during that wait.
This argument covers finite interruptions. It gives no deadline or guarantee for detached descendants.

The [regression cases](../../tests/control_plane/test_process_conformance.py) delay exit during shutdown, repeated cancellation and output overflow.
Linux runs used Python 3.12 and 3.13 with asyncio and uvloop.
Each combination ran five times with zero, one or three additional cancellations.
Before the fix, all 40 repeated cancellations started workspace removal before the runner observed exit.
After the fix, all 60 runs observed exit first, including the 20 single-cancellation controls.
The [input checks](../../tests/control_plane/test_agent_runner_process.py) also cover valid output, invalid output and nonzero exit with a closed input pipe.

## Agent list projection

The [list query](../../agents/requirement_manager/core/webui_queries.py) groups loaded runs and work items by owner once per request.
For each agent, its group starts empty. Appending a matching row preserves the order of the matching prefix.
Every other row leaves that group unchanged. Induction gives the same subsequence as the previous filter for every role.
Unassigned work cannot match a role. The original role order, status filter and three database reads remain unchanged.
The [route checks](../../tests/unit/test_webui_compat_api.py) cover interleaved owners, empty roles, active work and errors.

The local trial used 500 roles, 200 runs and 500 work items in one synthetic company.
The zero-role search still loaded the full history. The other requests limited the number of roles.
Each comparison alternated both implementations in ABBA and BAAB blocks. The second trial reversed the order.
Across both trials, each cell had 48 observations per implementation. All 768 measured reads and 64 warmups returned matching rows.
Times are milliseconds. The projection used loaded records. The API used an in-process ASGI client and PostgreSQL.

| Roles | Projection median before / after | API median before / after | API p95 before / after |
| ---: | ---: | ---: | ---: |
| 0 | 0.004 / 0.127 | 39.698 / 38.528 | 201.313 / 198.669 |
| 1 | 0.047 / 0.105 | 42.238 / 41.499 | 210.584 / 205.780 |
| 100 | 4.592 / 0.432 | 53.068 / 47.273 | 227.967 / 204.738 |
| 500 | 23.686 / 2.644 | 114.531 / 84.049 | 279.853 / 281.542 |

Grouping adds storage for at most 700 record references. It costs more for zero or one role.
The 500-role API p95 increased slightly. The shared-host results establish no production latency guarantee.
