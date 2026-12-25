# Requirement intake recovery

The Requirement Manager owns the meeting, derived requirements, questions and publication records.
It commits them together before publishing events and updating search.
The [operator procedure](../runbooks/product-governance.md#recover-requirement-intake) covers ambiguous results and historical records.

## What changed

An isolated HTTP probe sent six unusable model responses to the previous implementation.
They comprised malformed JSON, a missing list, an array root, a scalar list field, invalid rows and a blank title.
All six returned HTTP 200 and marked the meeting processed. The blank title also produced a requirement event.

The same six inputs now return HTTP 500 without new meeting, requirement or publication rows.
A provider timeout also leaves these rows unchanged.
An explicit `{"requirements":[]}` remains valid.
A mixed list keeps usable requirements in order. Titles must contain non-whitespace text and fit 256 characters.
These checks do not establish the quality of the extracted content.

Null characters in incoming text previously reached the model before a database write could fail.
The new checks reject them before locking or extraction.
They also reject unpersistable model text before writing any records.

An independent database reader observed no committed rows during the previous indexing call.
A second request attempted another index write before its database transaction rolled back.
The same probe now sees the first committed records and no call for the rolled-back request.
Search indexing remains best effort. A crash or index outage after commit can leave a missing search document.
A concurrent deletion can still race a delayed index write.

The [native delivery cases](../../tests/integration/test_requirement_delivery_handoff.py) replay a failed extraction receipt without another model call.
The [event consumer](../../agents/requirement_manager/core/event_use_cases.py) preserves the source identity and context.
Invalid metadata and extraction failures reach the runtime error boundary.
Missing meeting content retains its existing no-op behavior.

## Feishu replay invariant

Two concurrent requests and a later retry previously produced two model calls, two meetings, two requirements and two outbox records.
The third request returned HTTP 500.
The same local exercise now returns HTTP 200 three times with one meeting ID, one call and one record of each kind.

The following argument assumes PostgreSQL Read Committed and writers using the same workflow.

1. Both `feishu` and `feishu_meeting` use the exact nonblank external ID.
   The [store](../../agents/requirement_manager/db/repository.py) takes a transaction advisory lock derived from that ID before extraction.
2. The lookup runs in a separate statement after acquisition.
   Under [Read Committed](https://www.postgresql.org/docs/18/transaction-iso.html#XACT-READ-COMMITTED), it sees a previous holder's committed meeting.
3. An existing row returns its internal ID without extracting again.
   An absent row permits a new attempt while the holder owns the lock.
4. Commit makes the meeting visible. Rollback leaves no new row.
   Both end the [transaction lock](https://www.postgresql.org/docs/18/functions-admin.html#FUNCTIONS-ADVISORY-LOCKS).

Consequently, a clean source acquires at most one committed meeting through cooperating writers while the row exists.
The lookup compares the full ID. A lock-key collision can delay another ID without combining its data.
The lock spans the provider call. A rollback can still leave a provider charge.
Blank IDs, general uploads, older writers and direct database changes fall outside this guarantee.

For historical matches, the lookup prefers processed records, then earlier creation time and internal ID.
It preserves every row. An existing unprocessed record requires operator review.
This procedure does not repair earlier false successes or guarantee unique broker delivery.

## Regression checks

Use dedicated PostgreSQL and Redis instances. Set `TEST_DATABASE_URL` and `TEST_REDIS_URL` to those instances.
The fixtures isolate database schemas and Redis stream prefixes.

```bash
python -m pytest -q agents/requirement_manager/tests/e2e/test_resilience.py
python -m pytest -q agents/requirement_manager/tests/benchmarks/test_benchmarks.py --benchmark-only
```

The [resilience suite](../../agents/requirement_manager/tests/e2e/test_resilience.py) replaces a blanket skip with 30 routed cases.
It checks write rollback, readiness, failed publication, recovery, concurrent retries and ingestion errors.
The concurrency case observes a blocked PostgreSQL waiter before releasing the first transaction.
The tests inject provider and search behavior.

Related claims use the existing checks at their owning boundaries.

| Claim | Check |
| --- | --- |
| Parallel independent uploads | [Concurrent requests](../../agents/requirement_manager/tests/e2e/test_concurrency.py) |
| Search failure after a write | [Post-commit effects](../../agents/requirement_manager/tests/unit/test_ingest_side_effect_use_cases.py) |
| Unavailable semantic search | [Search fallback](../../agents/requirement_manager/tests/test_vector_store.py) |
| Failure accounting and open circuit | [Vector plugin](../../shared/app/tests/test_vector_store_plugin.py) and [circuit breaker](../../shared/tests/test_circuit_breaker.py) |

## HTTP measurements

Each timed operation includes the ASGI request, response parsing and assertions.
Both runs used local PostgreSQL and Redis with synthetic extraction and isolated vector indexing.
The first run preceded the move to post-commit indexing. The second exercised the revised workflow.
In each run, seven reads used 20 rounds each. Upload and confirmation used five rounds each.
Every round used one iteration. Prepared confirmations used distinct pending requirements.

| Operation | First mean, ms | Second mean, ms | Second median, ms | Reference mean, ms |
| --- | ---: | ---: | ---: | ---: |
| Health | 5.45 | 3.27 | 3.12 | 10 |
| API information | 10.76 | 8.12 | 6.45 | 10 |
| Empty list | 28.89 | 21.56 | 17.74 | 50 |
| Populated list | 35.68 | 35.08 | 21.60 | 100 |
| Detail | 22.03 | 26.35 | 23.91 | 50 |
| Filter | 19.16 | 25.12 | 24.49 | 100 |
| Upload | 59.05 | 73.35 | 53.88 | 500 |
| Confirmation | 50.31 | 47.08 | 42.32 | 100 |
| PRD export | 39.60 | 26.39 | 24.96 | 500 |

API information exceeded the reference by 0.76 ms in the first run. Host contention varied between runs.
The reference values came from the unused benchmark table at `69e85f4`.
The [CI job](../../.github/workflows/ci.yml) requires every operation to succeed with timing disabled.
These measurements establish neither a production latency objective nor a speedup for the complete delivery workflow.
