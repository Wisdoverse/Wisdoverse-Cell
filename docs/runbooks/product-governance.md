# Product Governance Runbook

Status: implementation reference; product acceptance and production readiness
remain open. This runbook records control behavior visible in the repository,
not a certification or deployment approval.

## Operator identity and company scope

The Control Plane resolves an operator principal from server-side configuration
and checks its action and company scopes for each request. Production operator
configuration uses token SHA-256 hashes, actor IDs, company IDs, action scopes,
and optional role IDs. Never place a raw operator token in the request body,
database, logs, or documentation. The development board principal is a local
development override. It is not evidence of production identity configuration.

For any operation, confirm that the principal is authorized for the resolved
company and action. Knowledge reads additionally require the record owner or a
matching company-local reader role; company scope alone does not grant content
access. Audit export requires `audit:export` and applies an exact company
filter. The HTTP adapter allowlist defaults to empty, so remote HTTP execution
is disabled until an operator configures an explicit allowlist.

## Confirm a new goal or work item

On the recent goals list, select a goal with **Enter** or **Space**.
Keyboard focus stays on that goal while its work queue loads.
Check the selected goal before you open **New Work**.
The draft keeps that goal when a refresh reorders the list.
Selecting a different goal clears the work draft, including the approval choice.
If the server rejects the request, correct the draft in the same dialog.
If creation succeeds but the list fails to load, retry the read.
Do not submit the draft again.

A timeout or a lost reply can hide a successful save.
The dialog also treats a reply with a different description, owner or record type as unconfirmed.
If the dialog cannot confirm creation, it blocks another submission.
Note the title and owner before you close the dialog.
Closing the dialog discards this unconfirmed draft.
Refresh the list.
For work items, check the original goal.
If the result remains unclear, ask the company administrator to check the audit history.
A new submission can create a duplicate.

## Execution decisions and recovery

Execution approvals are bound to the intended inputs and request payload. A
changed intent requires a new matching approval, and approvals are consumed
once. Before dispatch, the budget ledger reserves the declared maximum cost.
A valid v1 failure can include a measured cost, including zero.
The ledger uses that amount even when it exceeds the reservation.
An estimate settles at the greater of the report and the reservation.
A terminal failure without a usable bill charges the reservation as an estimate.
An uncertain effect needs reconciliation.

Review the failed run and its policy charges together.
Check the estimate flag before comparing charges with the provider invoice.
Each applicable policy records the same execution charge.
Count each execution once when calculating company spend.
Investigate `executor_cost_ceiling_exceeded` before authorizing a new attempt.
Reconcile historical estimates with provider records. This change leaves past entries intact.

Check executor response types before rollout. A v1 result requires a numeric cost and a boolean estimate flag when present.
For `executor_contract_invalid` after an HTTP handoff, reconcile the reserved amount before retrying.
The effect remains uncertain. A zero-exit process with an invalid result records a terminal failure at the estimated ceiling.

To require a decision before each execution, select **Require human approval for all executions** in **New Work**.
Leaving it unchecked preserves the assigned role's approval policy.
When a run or retry requires approval, the workbench refreshes work items and approvals.
Open the Approvals tab in the workbench or visit the approvals page.
Compare the company and work item IDs with the current assignment.
Check both the agent and user owners. The executor can differ from the agent owner.
Verify the adapter, cost ceiling in USD and expiry.
The service rechecks both owners for requests marked `work_item_run` with a complete owner snapshot.
It also checks both owners for [keyed manual wakeups](../guides/api-reference.md#retry-a-manual-wakeup) linked to work.
Inspect the `manual_wakeup` approval through the API. If you cannot verify the request, leave it pending.
After approval, resubmit the original wakeup with its key through the API.
Verify the assignment manually if the request predates this check or either owner value is missing or redacted.
If the service detects a handoff, the request stays pending. Review the handoff and reject the stale request.
To request a new review, confirm the owners and return the item to Ready if needed.
For a `work_item_run` approval, select **View work item** next to the confirmation in the inbox.
If you closed the inbox or lost the approval reply, open **Approved work history**.
The history lists approved run requests by work item, goal and approval ID.
It filters each page of approved requests. Select **Older requests** even if a page has no matching work.
Select **Pending requests** to return to the latest inbox page.

Check the work item, owner and approval ID. Opening the link does not start a run.
Select **Run work** to submit the approved request. Use the original client for custom inputs or native intake.
The link selects only the named approval. If another approval page exists for this item, the desk
cannot check its complete history. The same limit applies when an older server returns 200 records
without a cursor. Inspect the history before taking another action.
An executor configuration change can require a replacement review for the same key.
Check the latest request before resubmitting.
The workbench excludes approvals already used by an execution from new requests.
If you lose the response, keep the same page open. **Resend original request** reuses the saved request and key.
After a reload, check the execution history before requesting another run.

**Edit Work** shows the saved status and the changes available from that status.
You can change the owner of cancelled work without changing its status.
To complete work, review the evidence and select **Close accepted work**.
An older server can omit the list of transitions. In that case the dialog retains its earlier choices and the server validates the change on save.
If a refresh removes your draft status, choose an available status to enable **Save** again. The dialog keeps your draft owner.

If a run or retry returns `work_item_owner_changed`, reload the work item and check its reassignment history.
The denied request did not start an executor or use the approval.
Confirm the current agent and user before requesting another run. Review any new approval separately.

If blocking or reassigning work returns HTTP 409 with `execution_control_or_recovery_required`,
the work item still has a running execution or one that needs recovery.
The command leaves the status and assignment unchanged.
Check the run before trying again. Reconcile any uncertain effects before recording recovery.

Before blocking work, check the selected item. Enter a reason for that item.
Refreshing the same item preserves the draft. Changing the company or work item clears it.

### Check a previous work item execution

Read the work item activity before starting another attempt.
If the workbench cannot confirm a run or retry, keep the page open.
Check the company, assignment, approval, recent runs and charges.
Select **Resend original request** only if you still intend to run that work.
The workbench sends the same command with the original idempotency key.
If the first request never reached the service, this action can start an execution.
The workbench does not resend automatically.

The workbench keeps the request in memory while the page is open.
After a reload or handoff, check the execution records before you submit any new command.
Resolve any uncertain external effect through execution recovery.

API clients should repeat the same request with the original idempotency key after a missing response.
A matching success returns the original output and current work item.
An earlier failure can coexist with a later successful retry.
For an older run without a linked proof ID, inspect the artifacts and audit trail for that run.
After `idempotency_key_conflict`, check both owners, the selected executor, the inputs and the review metadata.
Earlier versions could replace the assigned agent with the executor when an attempt ended.
The upgrade preserves existing assignments. Verify the intended owner against the work history before you reassign the item.
Reconcile `execution_recovery_required` before authorizing another attempt.
Use a new key only for an intentional new execution.

### Heartbeat review and recovery

For a heartbeat that requires review, open the current scheduler request in Approvals.
For a [scheduled HTTP wakeup](../guides/api-reference.md#scheduled-http-wakeup-review), verify the approval ID, company, agent, action and trigger.
Check the UTC start, interval, USD ceiling and expiry.
Confirm the displayed details before approving.
Reject unexpected requests. Reload the inbox if the details change.
An acknowledgement binds the submitted decision to the displayed intent. It cannot prove that a person read the details.

The scheduler keeps that request's original slot and parameters across polls
and restarts. One approved slot can dispatch once. Missed intervals coalesce
while review is pending, and a later eligible slot requires a new approval.
Only the actor that requested the review can dispatch the approved slot.
Rejection and expiry close the slot until the next eligible occurrence.
A role lifecycle or execution policy change cancels pending reviews and
invalidates approved reviews even if the previous settings are restored.
Requests created before the heartbeat review migration remain in history and
require a fresh review.

New heartbeat receipts use `heartbeat:<role>:<interval_seconds>:<utc_start_epoch_seconds>`.
The earlier `heartbeat:<role>:<slot_index>` key used a cadence-specific quotient.
The scheduler checks the recorded input before treating an earlier receipt as
a replay of the same occurrence.

An uncertain HTTP adapter result can represent a side effect that already
happened. Do not replay it automatically. The current execution path marks
uncertain outcomes for recovery and requires operator-reviewed handoff. The
scheduler worker's bounded retry applies to heartbeat polling only; it does
not retry an uncertain adapter action.
When the scheduler finds an expired heartbeat lease, it reports
`execution_recovery_required` and the run ID. Use that run ID for operator
reconciliation. Budget stays reserved until settlement.

A successful HTTP status alone cannot confirm execution.
If response decoding fails or the JSON reader reaches its nesting limit, the service returns HTTP 409.
It keeps the reservation until you reconcile the run.
For older failures of these types, check the receiver before you authorize another attempt.

Use `GET /api/v1/control-plane/executions/unresolved?company_id=...` if you lack the run ID.
The operator needs `control-plane:read` for the company.
The list includes leases marked `recovery_required` and expired `running` leases.
Reading the list leaves leases, reservations and audit records unchanged.
Rows show the run, resource, agent, state, creation time, expiry and the server's expiry decision.
Times use UTC. Equal creation times sort by run ID.

The oldest leases appear first. The default `limit` is 50. Valid limits range from 1 to 100.
Pass `next_cursor` as `cursor` until the response returns null.
A settled lease remains a valid cursor within its company. An unknown or foreign cursor returns HTTP 400.
Start from the first page again to catch older leases that expired during the search.

Wait for `expired: true` before recovery. Investigate a missing agent with the service owner before proceeding.
Check the receiver's records for the exact run ID. A timeout can follow a successful external action.

In Workflow Desk, open **Review unresolved executions** under **Operating metrics**.
The list uses the metrics company, including runs outside the current work item.
The console fetches rows only while the list is open.
Use **Next page** to continue. Use **First page** to restart the search.
Find the run ID and resource in the receiver's records.
Select **Review run** only after you verify the effect and the lease expires.
Enter a redacted reason. Confirm that you reconciled the external effects.
Select **Record recovery and hand off** to mark the run failed and record the estimated charge.
This action never starts a retry.

A company, page or run change clears the confirmation.
If the request fails, check the records again before another submission.
Older servers can return HTTP 404 or 405 for the list.
Only the selected running process in the same company then offers manual review.
The server still checks permission and expiry. HTTP 403 never enables this fallback.

Before upgrading the [settlement lock order](../evidence/control-plane-command-connections.md#claim-and-settlement-order), pause new runs and recovery commands.
Drain active requests on every API replica.
Check failed Run requests against their run IDs, adapter receipts and budget reservations.
A database deadlock can roll back settlement after the adapter finishes.
Reconcile any outstanding effect before you close an expired execution.
Do not repeat the external action to repair the ledger.
Use an operator with `execution:recover` for the affected company.
After reconciliation, send `POST /api/v1/control-plane/executions/{run_id}/recover` with `company_id`, a redacted `reason` and `effects_reconciled: true`.
Send a JSON boolean. Replace string or numeric confirmations in older clients before upgrading.
Use a reason with at least one non-whitespace character.
Invalid types and blank reasons return HTTP 422. Explicit `false` returns HTTP 409.
These refusals leave the unresolved execution and its reservation intact.
Recovery closes the run as failed and charges the reserved ceiling as an estimate.
Verify the terminal audit and the charge for each applicable budget.
A late response from the original executor can return HTTP 409 with `execution_owner_lost`.
Check the reconciled run before authorizing any new attempt.
Resume traffic after all replicas use the same lock order.
Follow the same drain procedure before rollback.

For rollout, stop the polling workers and let active calls settle. Apply the
heartbeat review migration before starting upgraded API instances. Switch all
scheduler traffic to those instances before restarting the workers. Compare
any old pending reviews with the fresh requests. The scheduler requires a
fresh decision for reviews created before the migration.

Versioned HTTP wakeup reviews use the existing approval metadata.
Stop manual ticks and approval writes during rollout.
Upgrade the inbox and all API replicas before resuming approvals or polling.
Older replicas can accept a decision without its confirmation.
Older scheduled HTTP requests lack an action marker.
The inbox shows their approval ID, company and agent with approval disabled.
Wait for the requesting scheduler to issue a fresh request, including for custom HTTP actions.
Use rejection only to close the scheduled occurrence.
The scheduler preserves earlier terminal decisions in history.
Investigate any manual change to stored review details.
Approval compares the submitted hash with the stored intent. The scheduler checks the current role and cost again before dispatch.

Review older proposals linked to scheduler decisions.
Replace each incorrect link with a separate proposal approval before rollout.
Rejection and rollback remain available. Existing rollout history stays unchanged.

Before rollback, stop new ticks and reconcile open decisions with the upgraded API.

For rollback, stop the workers first. Resolve outstanding leases and decisions
on the upgraded API. Keep the migrated schema while restoring the previous
API and worker images. Downgrading the migration drops each role’s review
pointer, so preserve the approval history for operator reconciliation.

For a running `process` wakeup, select the run in the workbench and enter a control reason.
Use **Request pause**, **Request resume** or **Request termination**.
A request receipt confirms that the server recorded the action. Refresh the run to check the outcome.
Editing the agent definition changes future runs. The current run keeps its starting adapter in `metadata.adapter_type`.

For earlier runs without that field, the [control and recovery API](../../shared/control_plane/api_routes/executions.py)
can use a single matching start audit. The workbench needs the metadata field to show process controls.
If the server cannot identify the adapter for a wakeup, it refuses process controls.
An operator can still reconcile an abandoned run. Its recovery evidence records the adapter as `unknown`.
Only older records with no wakeup marker, adapter field or matching start audit use the current role.
If the run and lease belong to different companies, the control API returns `404 execution_not_found` and leaves the lease unchanged.

Local executors use a temporary working directory, a restricted environment, bounded execution time and bounded output.
The runner starts each process in a dedicated session.
It reads stdout and stderr while sending the request.
If the input pipe has already closed, the runner skips the write and still validates the result.
Each output stream has a separate 1,000,000-byte limit.
Overflow returns HTTP 502 with `executor_output_limit_exceeded`.
A pending control poll cannot delay detection of this limit.
Pipe communication and execution control polls share one deadline after launch.
A delayed pause or resume cannot extend it. A timeout returns HTTP 504 with `local_adapter_timeout`.
The runner stops the process group on timeout, termination, cancellation or error, even if its leader already exited.
If the group disappears during a pause or resume check, the runner can still accept the result before the deadline.
An observed termination still takes precedence over a successful result.

On interruption, the runner closes the output pipes before waiting for the process to exit.
The runner waits directly for exit before removing the workspace, even when loop shutdown cancels the original wait task.
Repeated cancellation during this wait propagates after the runner observes exit.
Cleanup can outlast the execution timeout. The runner stops the group before waiting for a cancelled poll
to release its database session. Settlement waits for that cleanup and for the operating system to report exit.
This cleanup uses the asyncio subprocess transport because paused pipes can block that wait.
Run the pipe and process group checks when changing Python or the event loop.

Run only trusted commands. Descendants can leave the group, close inherited pipes or complete external effects before interruption.
Use operating system isolation for workloads that require stronger containment.
Check the runtime and external effects before authorizing a retry.
HTTP execution disables redirects and bounds requests and responses.

## Inspect work across attempts

Select a work item in the workbench. Open **Work activity**.
The tab reads up to 100 entries across attempts. It also works before the first run.
The view shows runs, approvals, decisions, artifacts and selected audit events.
It omits raw inputs, outputs, review reasons and unrelated audit details.

**Recorded cost across attempts** covers every linked run for the selected work item, including failures and retries outside the visible page.
Selecting another run only changes the separate run summary.
Check the counts for estimates and missing cost evidence. A run can appear in both counts.
Some charges carry no estimate flag. A zero estimate count cannot confirm provider billing.
A zero recorded total with missing cost evidence appears as **Unknown**.
When the server omits the [cost summary](../guides/api-reference.md#read-costs-across-attempts) or returns invalid numbers, you can still inspect the activity entries.

1. Match the approval ID to its recorded decision.
2. Match the run ID on the approval to the execution.
3. Check owner changes against the recorded reassignment events.
4. Compare the artifact ID and hash on each review.
5. Match the review ID on closure to the accepted review.

Earlier closures can lack a review ID. The API limits each source before sorting by event time.
A full page can omit a recent decision on an older approval.
Do not infer missing decisions or the order of simultaneous actions.
Use **Refresh** after an error. The tab hides activity if a read fails or returns a different work item.

Changing the selected run leaves the work history in scope.
Use **Timeline** to inspect one run. Use the budget summary to check its costs.

## Check selected run budget usage

Select a run in the workbench.
Read **Selected run budget usage** separately from company operating metrics.
The workbench reads up to 50 usage rows for the selected run.
A full page can omit charges.
Use **Refresh** after a read failure or a new settlement.

The summary counts the largest charge for each execution across overlapping policies.
Two policies can each record $0.02 for one execution. The summary shows $0.02.
Rows without an execution ID remain separate by usage ID, even under the same trace.
An estimate or ceiling charge marks the summary as estimated.
An explicit zero appears as $0.00. Missing usage shows **No data**.
Positive charges below one millionth of a dollar appear as `<$0.000001`.
The summary adds decimal charges before rounding once to six places. Halfway values round up.
**Stored run cost** shows the recorded run total. That total can include calls without a budget record.
Earlier floating-point additions can also affect its last displayed digit.
Check the full ledger and provider receipts before reconciling costs.

## Recover an open call hold

A hold reserves one estimate before a model or tool attempt. It has no automatic expiry.
A settlement records a charge or an operator release.
An executor reservation belongs to its execution lease and follows the separate recovery procedure above.

### Upgrade and rollback

1. Apply migration `20261226_budget_holds` before updating claimants.
2. Upgrade every process that reads or writes the shared budget ledger.
3. Use the same primary PostgreSQL database at `READ COMMITTED` for every writer.
4. Drain older writers before enabling call admission.

Enable model and tool enforcement independently.
Check the [model route restrictions](../guides/operations.md#32-model-calls-with-budget-holds) first.
Each enforced attempt checks its company, scope, period and run ownership in a fresh transaction.
A matching policy requires a committed hold before dispatch.
Multiple matches block admission. No match leaves the call outside the ledger.
An advisory check can count a hold and its charge during settlement. It does not authorize dispatch.

Retries need fresh admission under the original policy once a call acquires a hold.
A paused or replaced policy stops those retries. A successful retry settles only its own hold.
An enforced paid call inside a native handler cannot reuse the parent execution's reservation.
Check background evolution charges by actor and trace ID.
The [gateway guide](../guides/operations.md#32-model-calls-with-budget-holds) lists the two actors and their supported scopes.
Use the configured primary session factory for enforced tool calls.
The wrapper refuses an alternate session provider before dispatch.

The admission and settlement commands each have a five-second timeout.
The database session closes before the provider call. A direct notification has a separate two-second timeout after commit.
Unknown commit outcomes require a ledger check before retry.
Without enforcement, tracking through a borrowed session remains part of the caller's transaction.
Tracking skips a modified run when the caller suppresses automatic flushing.

For rollback, pause affected dispatchers first.
Resolve outstanding calls before returning to readers that ignore holds.
Keep the ledger and its evidence. Downgrade refuses to drop a populated table, including terminal rows.

### Investigate and reconcile

Assign a budget owner to monitor the oldest open attempt for each company.
Review holds older than the configured call timeout and expected provider reporting delay.

A successful tool records its declared estimate.
Automatic model charges require a completed reply and matching token counts from the provider and the SDK.
The gateway applies estimated rates. An explicit zero reading can settle a hold.
Missing or partial counts, duplicate JSON keys and provider errors leave the hold open, even on HTTP 200.
Cancellation, failed dispatch or a failed settlement can also leave an open hold.
A successful response can reach the caller before an operator resolves the accounting gap.
An estimate can understate actual charges. Admission cannot cap a provider invoice.
A timeout alone cannot establish that the call cost nothing.

1. List open attempts with `GET /api/v1/control-plane/budgets/holds?company_id=cmp_example`.
   Pass each `next_cursor` as `cursor` until the response returns `null`.
   A cursor remains valid after you reconcile that attempt.
2. Stop the original dispatcher and any automatic restarts.
3. Confirm that the attempt cannot resume.
4. Match its attempt ID, run, source and model to the provider receipt.
5. Keep the hold open while delivery or billing remains unknown.
6. Obtain the required human approval before reconciling the attempt.
7. Submit the decision with an attributable operator authorized for `budget:write` in that company.
8. Check the returned state and the `budget_hold.reconciled` audit entry.
9. For a charge, verify the usage ID and matching amount in the original policy ledger.

Use `charge` for verified spend, including explicit zero or an amount above the estimate.
Use `release` only with evidence that no charge occurred.
Store an opaque evidence reference. Keep private details, prompts and credentials out of the reason.
After a lost response, repeat the same request as the same operator.
A conflicting receipt returns HTTP 409. Inspect the first decision before any further action.

The charge, run counters, usage audit and staged usage event commit together.
The API attempts one direct notification after committing a new charge.
A failed notification leaves the charge intact. Replay does not resend it.
Reconcile by usage ID before replaying staged events. No dispatcher is enabled by this change.

### Local recovery evidence

The [hold tests](../../tests/control_plane/test_budget_holds.py) cover competing model, tool and executor claims.
An independent database session checks that it can read the charge when the publisher calls the event bus.
The [publication tests](../../shared/tests/test_budget_events.py) cover a rejected message and a connection error.
If publication fails, check the usage record before considering another paid call.
The [gateway tests](../../tests/control_plane/test_llm_budget_events.py) check each retry against its own committed hold.
The [tool tests](../../tests/control_plane/test_tool_budget_registry.py) verify transaction ownership and run progress.
The [operator cases](../../tests/control_plane/test_budget_hold_api.py) check scope, invalid input, replay and notification failure.
A separate PostgreSQL exercise paired automatic charges, verified zero charges and releases in both orders.
Each first writer committed or rolled back. All 18 histories preserved the winning receipt and run counters.

A local HTTP exercise used two successive API servers, PostgreSQL and Redis Streams.
Eight concurrent submissions of one receipt created one charge. Two conflicting releases returned HTTP 200 and 409.
After restart, three charges still had three direct messages and three staged events.
These synthetic checks exclude provider invoices, Redis failover and production recovery.

## Verify Feishu decisions

1. Route external callbacks through the Rust gateway in the bundled deployment.
2. Keep `GATEWAY_FEISHU_VERIFY_SIGNATURE` enabled.
3. Configure the Feishu encryption key through the deployment secret store.
4. Enable `FEISHU_VERIFY_SIGNATURE` for any direct Python webhook deployment.
5. Test pagination and a decision against a disposable requirement.
6. Confirm the workflow recorded the signed operator ID.
7. Check that the response card hides the ID.
8. Send a request with an invalid signature.
9. Verify that no requirement or proposal changed.
10. Check confirmation logs for `confirmed_by_hash`.
11. Verify that failure cards omit service errors and operator IDs.
12. Submit a batch with a disposable requirement and a missing ID.
13. Check the counts against the stored decisions and outbox records.

Before this change, the direct Python handler could report failure after a
successful batch commit. Check the stored decisions before repeating any
older request. A failed receipt alone cannot establish whether a write committed.

Both entry points can acknowledge callbacks while verification is disabled.
They skip business processing in that mode. Treat an acknowledgement as
transport evidence only. A verified identity does not establish delegation
or reviewer eligibility. Keep the existing approval policy in force.

Older Python card decisions can contain a display name or `Unknown`.
Do not infer an operator ID from those values. Preserve the original records.

## Verify private Feishu replies

1. Deploy the Chat Agent that restricts `chat_user_assistant` to a single turn without tools.
2. Set `GATEWAY_FEISHU_CHAT_AGENT_ADDR` to the Chat Agent service address.
3. Use `cell:8013` in the bundled topology or `chat-agent:8013` in the split topology.
4. Configure signature verification, Feishu application credentials and both service keys.
5. Keep traffic between the gateway and the Chat Agent on a protected service network.
6. Send a signed private text message from an authorized test account.
7. Check for one plain text card with forwarding disabled.
8. Repeat the callback with the same message ID within five minutes.
9. Check that the second callback produces no additional reply.

The gateway acknowledges receipt before the turn finishes.
It admits up to 16 concurrent turns per process and drops excess turns.
The overall timeout is 40 seconds. The Chat Agent request has a 30-second timeout.
The gateway rejects Chat Agent responses above 32 KiB and limits displayed replies to 4 KiB at a UTF-8 boundary.
Both the Chat Agent client and the Feishu client disable redirects and automatic retries.
The Feishu client requires HTTP 2xx and a successful platform response for token requests, messages and replies.
The gateway keeps a short session cache separate from the Chat Agent transcript.

The five-minute message claim precedes the model call.
A crash can lose a reply. A later delivery after expiry can start a new turn.
If Redis is unavailable at startup, duplicate suppression applies only within one process.
A failed claim during a turn stops that reply.
Allow in-flight turns to drain during shutdown. Forced termination can interrupt delivery.
Review the gateway and provider status before sending a new message.
Check the route, status and elapsed time in the gateway completion record.
Caller-supplied request and trace IDs pass through HTTP. The gateway logs its own ID for each request.
The Rust subscriber excludes dependency logs, including when you enable debug logging.

## Verify Feishu SDK receipts

The Python adapter requests its tenant token asynchronously at the
configured Feishu endpoint. It keeps tokens in memory per client.
Concurrent sends share a refresh. Each request gets a separate SDK option.
The client refreshes ten minutes before expiration. Tokens with less time
remaining serve only the current request. The health check requests a
fresh token each time.

1. Configure the final Feishu API address without a redirect.
2. Verify the tenant with the integration health check.
3. Send a test message to an approved private destination.
4. Confirm the returned message ID against the delivered message.
5. Check one approved Bitable write against the target record.

Success requires an HTTP 2xx response and integer platform code zero.
Message creation and Bitable record creation also require an identifier.
A redirect or ambiguous response can leave the outcome unknown.
Check the destination before retrying a write. Follow the [Bitable recovery
procedure](#recover-a-bitable-decision) for a consumed approval.

The incoming webhook adapter reports HTTP success separately from SDK receipts.
It logs the exception type on failure. Keep the webhook URL private.

## Operate the Python Feishu callback

Use this procedure only for the optional [Python gateway](../../services/gateways/user_interaction/README.md#optional-python-callback).
The gateway expects a signed JSON event with readable fields. It ignores encrypted envelopes.
Verify the event format before changing ingress. Keep signature verification enabled.

1. Deploy the Chat Agent with tool access disabled for gateway turns.
2. Set `CHAT_AGENT_URL` to the private Chat Agent service.
3. Configure `PM_API_KEY` and `INTERNAL_SERVICE_KEY` through the deployment secret store.
4. Configure Feishu application credentials, `FEISHU_ENCRYPT_KEY` and `FEISHU_VERIFY_SIGNATURE=true`.
5. Connect every Python gateway replica to the same Redis service.
6. Route the Feishu application to one ingress implementation.
7. Verify a signed private message and its replay with an authorized test account.
8. Check for one plain text card with forwarding disabled.

Each process admits 32 concurrent turns.
The claim timeout is two seconds.
The background turn timeout is 40 seconds.
The Chat HTTP client has a separate 12-second timeout for each network operation.
Redis normally retains a message claim for 300 seconds, including after a timeout.
Losing the claim acknowledgement can suppress a retry without starting a turn.
A restart after acknowledgement can lose a reply.
Redis loss, expiry or an ingress switch can permit another delivery.

Check provider receipts before retrying an uncertain delivery.
Keep existing claims during recovery.
Do not record message content, personal identifiers or credentials.

## Recover requirement intake

1. Check the original meeting source, identifier and recorded outcome in the authorized system.
2. Inspect the stored meeting, requirements and pending publication before replaying an ambiguous request.
3. Use [outbox recovery](#recover-outbox-publication) when extraction committed but delivery failed.
4. Correct malformed metadata or restore the extraction provider before another attempt.
5. Confirm the provider charge and obtain any required approval before retrying.
6. Preserve the exact Feishu identifier across REST, direct requests and `meeting.uploaded` events.

A Feishu subscription acknowledgment can precede successful storage or acknowledge a failed handler.
Check the meeting record even when the subscription returns code zero.
An HTTP upload without a stable Feishu ID can create another meeting.
Keep dead-letter content and provider responses inside the authorized system.

A native executor retry with the original identity replays the recorded failure.
Use the governed retry process for a new attempt.
Reconcile historical duplicates, unprocessed records and suspected false successes with the owner.
The [intake checks](../evidence/requirement-intake-recovery.md) leave existing rows intact.

## Inspect a cancelled event run

The runtime records cancellation when the foreground handler receives a cancellation signal.
The [runtime ledger](../../shared/control_plane/runtime_plugin_use_cases.py) commits the terminal status, audit and walkthrough together.
It preserves the original cancellation for the caller even when recording fails.

1. Read the company run through `GET /api/v1/control-plane/runs/{run_id}`.
2. Check for status `cancelled`, a completion time and an empty output list.
3. Match the `agent_run.cancelled` audit and the walkthrough to the run and trace.
4. Check external effects and provider receipts before retrying the work.

A recording failure can leave the run marked `running`.
A second cancellation can interrupt recording before commit.
Find the run ID in the `control_plane_run_cancel_record_failed` log entry.
The recorder logs the exception type and omits the cancellation message.
Keep unresolved charges open until the owner reconciles them.
The cancellation record cannot confirm that an external action stopped.

## Recover outbox publication

The runtime can publish immediately after commit while a dispatcher retries pending events.
An older replica can reopen a published row after a delayed failure.

1. Pause the affected runtime's publishers before replacing or rolling back its replicas.
2. Drain outstanding dispatches, including those started by requests.
3. Check pending records with a publication timestamp against the broker and consumer receipts.
4. Hold uncertain deliveries for owner review. Preserve the event ID and approval evidence.
5. Verify consumer deduplication before resuming the affected runtime.

A publication timestamp records a broker acknowledgment. It cannot establish that the consumer completed the business action.
Two workers can send the same pending event. Never infer the number of external effects from the attempt count.
The upgrade leaves historical rows unchanged.

## Recover a Bitable decision

The Chat Agent activates a proposal for 30 minutes after Feishu accepts the card.
The card shows the target and the effective field values as plain text.
The agent resolves member links before review. A later mapping change cannot redirect the approved write.
Only the proposer can confirm or reject it.

The provider SDK can omit nested null values during serialization.
The agent rejects these values before sending a card and again when reading a saved proposal.
Remove nested nulls from the draft and request a new review.
An invalid pending proposal stays inactive until its expiry.

1. Pause decisions during an upgrade.
2. Upgrade all Chat Agent instances before enabling the new gateway.
3. Keep signature verification and both service credentials enabled.
4. Configure every replica to use the same protected Redis store.
5. Let outstanding approvals expire before switching the Feishu application or Bitable workspace.
6. Request a new proposal for any legacy card.

Both decisions consume the same Redis entry before any write or denial tracking.
Only one competing request can remove that entry.
A crash can consume the decision before the write.
A provider timeout can hide a completed write.
Redis failover or restoration can bring back a consumed approval if it lost the deletion.

Pause callbacks before restoring Redis.
Keep restored approvals inactive until they expire.
Check the target record, provider history and available operation logs before requesting another proposal.
An unavailable result or a missing log cannot establish whether a write occurred.
Keep callbacks paused if a rollback would restore a consumer that accepts unsigned or unbound decisions.

## Recover an OpenProject projection

If a projection fails before reservation, check the [assignee link](../guides/event-catalog.md) on work that needs decomposition.
The batch check also skips tasks with unsupported links. Confirm the intended user with the project owner before retrying.
Earlier events can contain only the numeric ID. That ID cannot tell you whether the original link named a user or a group.
If the assignment is uncertain, pause approval and recovery. Check the original provider evidence before you continue.
Do not infer the original assignment from the current parent.

Sync reserves each new work package in PostgreSQL before it sends a Bitable create request.
The reservation identifies the original Bitable destination. A later sync can recover a record after an acknowledgement or a local commit fails.

The unique work package ID allows one reservation to win a concurrent insert.
Only that insert permits a create request. Pending reservations permit a lookup. Linked mappings permit an update.
Only a definite rejection can release a reservation automatically.
If the provider honors those rejections, retries cannot issue a second accepted create for that work package.

1. List unresolved work packages with `GET /api/v1/sync/mappings?pending_create=true`.
2. Verify the configured Base and table against the original destination.
3. Check records in that table for the exact numeric OpenProject work package ID.
4. If exactly one record matches, trigger OpenProject sync again.
5. If multiple records match, ask the table owner to resolve the conflict before retrying.

A retry leaves the reservation pending when the target changes or the lookup finds no unique record.
A documented provider rejection can release a reservation when the provider rejected the create before writing.
After correcting that error, retry the sync. [Feishu create record errors](https://open.feishu.cn/document/server-docs/docs/bitable-v1/app-table-record/create)

Pause all Sync writers before a manual mapping repair.
For a legacy mapping without a destination, link only the record verified by the table owner.
Release an outstanding reservation only after the provider confirms that the create did not commit.
Record the work package, verified destination, decision, and reviewer in the deployment audit.

Stop old Sync writers before applying the migration.
Reconcile historical uncertain writes that have no local mapping before enabling the new writer.
Resolve outstanding create reservations before rolling back to an older writer.

## Resolve a native plan mismatch

The workbench and approval inbox show the [native plan](../guides/api-reference.md#review-a-native-openproject-plan).
The home page provides a read-only preview.
Match the approval ID to the request in **Delivery progress**.
Two plans can share an action and destination.
After `native_wbs_review_mismatch`, reload the request.
Check its company, work item, intake run, expiry and project destination.
Review the current plan again before confirming.
Reject an incorrect plan through the existing approval command.
Keep delivery paused if the plan cannot be verified.
Never edit a stored digest or copy a decision from another workflow.

PJM records a failed decomposition when a generated native plan cannot form a valid review.
For example, a story subject can contain up to 2,000 characters.
An overlong subject creates no approval or OpenProject children.

## Recover an approved PJM write

This procedure covers OpenProject work outside the [native delivery flow](native-executor.md).
The PJM record owns the approved plan, confirmed IDs and at most one outstanding create marker.
PJM writes the marker to the child description. Anyone with access to the child can see it.
The marker links a receipt to a plan position. It grants no permissions.

### Upgrade the approval path

Before upgrading to retry reservations, stop new retry requests.
Drain old PJM retry events from the outbox and broker with the original consumers.
Include unacknowledged deliveries and active handlers.
Resolve any missing or exhausted deliveries before switching versions.
Do not mix versions. Old consumers ignore reservations, and new consumers discard PJM retries without a matching reservation.
Check for outstanding approvals before upgrading or rolling back PJM.
Older consumers can leave a draft without a reservation or a separate approval without a matching plan.
Refer these records to the project owner. Do not copy approval IDs between plans.

1. Pause all Dev consumers, Coordinator dispatch, approval callbacks, PJM writers and outbox delivery.
2. Drain requests in flight before changing versions.
3. Inspect pending `pm.tasks-ready-for-dev` events in both outboxes and the configured broker.
4. Hold Coordinator releases and any PJM release without matching approval and OpenProject receipts.
5. Match every queued child to its parent, approved title and provider ID.
6. Upgrade every Dev consumer before resuming delivery.
7. Upgrade Coordinator and PJM replicas. Old PJM replicas ignore the proposal ID.
8. Configure both Feishu callback handlers as described below.
9. Upgrade both handlers before resuming reviews.
10. Verify the configured OpenProject destination and the project's work package types.
11. Resume only verified deliveries. Keep the audit record under the deployment owner's access controls.

Earlier PJM versions could derive IDs from the parent. A plausible ID and a PJM source label cannot prove provider ownership.
Include unacknowledged Redis Streams or JetStream deliveries in the review. Restrict publish access to trusted services.
An unsupported native plan requires reconciliation. Never shorten an approved title or substitute a different ID during replay.

The PJM service requires `PM_API_KEY` and `INTERNAL_SERVICE_KEY` in production.
Provide both secrets to Requirement Manager and the Rust gateway through the deployment secret store.
The gateway maps the internal key to `GATEWAY_FEISHU_INTERNAL_SERVICE_KEY`.
Configure only trusted PJM destinations in `PJM_AGENT_URL` and `GATEWAY_FEISHU_PM_AGENT_ADDR`.
Use a private network with encrypted transport. Keep both keys out of cards, browser code and logs.
An HTTP 401 response from PJM requires checking both credentials before repeating the decision.

For an old pending review, request `POST /api/v1/pm/decompose/{wp_id}/retry` once.
PJM requires verifiable ownership before it can renew the proposal.
Review the returned proposal before sending a decision. Discard old cards.
If ownership is uncertain, route the case to the project owner.
The renewed plan records the previous approval ID when one exists.
Compare any outstanding Control Plane requests with the current PJM proposal after a concurrent retry.
Only the approval linked to the saved proposal can authorize that write.
Keep superseded requests in the audit history.

Set `OPENPROJECT_USER_STORY_TYPE_ID` and `OPENPROJECT_TASK_TYPE_ID` before the first approval request.
The defaults are `272` and `267`. Each ID must match the intended type on the configured server.
Check the names and IDs with `GET /api/v3/projects/{project_id}/types`.
PJM checks membership before each write attempt. It cannot infer the intended business meaning of a numeric ID.
Task refinement requires only the Task type.

An approval binds the server URL and both configured type IDs.
Changing any of them blocks new writes under that approval.
Restore the reviewed configuration before recovery.
If the original configuration was wrong, keep the proposal on hold for the project owner.
A server replacement at the same URL requires manual verification.

### Recover an exhausted PJM retry

Use this procedure only for a non-native `failed` or `rejected` plan without an OpenProject write.
The retry reservation survives handler deadlines. JetStream can exhaust its delivery limit while the reservation remains.
An empty queue cannot establish that the consumer stopped.

1. Read `decompose_result.retry_event_id` from `GET /api/v1/pm/decompose/{wp_id}`.
2. Verify the PJM publish receipt and confirm delivery exhaustion or expiry with the broker owner.
3. Use normal dispatch for a pending outbox row. Allow a live delivery to finish.
4. Stop new retries and drain the affected PJM publishers and workers.
5. Reconcile outstanding Control Plane requests against the saved proposal. Preserve the audit history.
6. Confirm the deployment, company, project, work package and original assignment.
7. Use the original OpenProject endpoint, child type IDs and Control Plane approval settings.
8. Run the following command once inside the owning PJM deployment.

```sh
python -m agents.pjm_agent.app.requeue_retry \
  --wp-id "$WP_ID" --expected-event-id "$RETRY_EVENT_ID" --confirm-drained
```

The command checks the stored payload against the current consumer limits.
If a lower limit excludes that payload, PJM preserves the reservation and refuses recovery.
Refer the limit change to the project owner. Do not edit the stored event.
Recovery also refuses a different configuration or a reservation without a saved scope.
Leave older unbound reservations with the project owner for reconciliation.

On success, the command stages the same payload with a new event ID in the PJM outbox.
It prints the replacement ID after commit. A competing command with the original ID cannot replace it again.
Read the reservation and available receipts after any refusal or uncertain result.
Leave missing, inconsistent or unverified records with the project owner.

Resume one PJM consumer and its dispatcher.
With Control Plane approvals enabled, PJM reuses any saved retry plan and its approval request.
Restore the matching company, destination and approval configuration if delivery cannot resume.
If PJM finds a resolved or expired approval on replay, it preserves the earlier decision and clears the reservation.
For a previous failure, PJM also records the closed approval ID. Ordinary intake cannot start another review.
Reconcile that approval before requesting another retry.

Verify the new proposal and linked approval before restoring normal operation.
Check the status route even if no notification arrives. PJM can commit the proposal before sending the card.
Require a new human review. Never release Dev manually from a retry receipt.

### Inspect an interrupted write

1. Read `GET /api/v1/pm/decompose/{wp_id}` through the authenticated service.
2. Check the original decision, destination, project and parent against the reviewed proposal.
3. Inspect `decompose_result.openproject_write`. Preserve the record during recovery.
4. For `writing` or `write_failed` with saved progress, request `POST /api/v1/pm/decompose/{wp_id}/retry`.
5. Read the status again. Confirm the Dev event ID and the task IDs before closing the incident.

PJM verifies the confirmed children before it continues.
For a pending marker, it checks the exact description, project, parent, type and subject.
If PJM requested an assignee, verify the user link on each direct child against the approved assignee ID.
This applies to stories and direct refinement tasks. A nested task can have its own assignee.
A short create response can omit the link. PJM then reads the work package by ID.
If the link conflicts or the read cannot confirm it, preserve the journal. Ask the project owner to verify the assignment.
After an authorized correction, retry the same write. Do not create a replacement child.
A missing or ambiguous match keeps the write unresolved. A timeout does not establish that the provider refused a create.
If the sender is still active, an unsuccessful lookup leaves its reservation and `writing` state intact.
Check the state again after the sender finishes.

If recovery stops, pause all writers for that work package.
Ask the OpenProject owner to check the original requests and all children, including closed work.
Record any verified correction and the reviewer in the deployment audit.
Retry only after the owner can establish one matching receipt.
Do not clear the marker, delete the proposal or replay a create to test the outcome.
Old `writing` and `write_failed` records without receipts require manual reconciliation.
Keep unresolved work on hold if the provider cannot establish the outcome.

Before rollback, drain all writers and reconcile outstanding approvals, writes and queued events.
Keep decision traffic paused while any old replica can process a new proposal.
Keep Dev consumers paused if a rollback restores the old release checks.

## Review and accept work

A successful executor can report its status and cost without producing reviewable content.
Inspect the summary, output or linked artifacts before accepting a result.
Open the **Artifacts** tab to inspect the synthetic operating report.
Check the period, revenue, expenses, operating income and work counts.
These sample figures are independent of the execution charge.
Match the run ID, artifact ID and hash to the output you reviewed.
Earlier runs and failed diagnostics remain available for inspection.
The latest run must succeed before you can review its output.
A structured value of zero can be meaningful. Judge it against the requested outcome.
An earlier acceptance of an empty v1 result cannot authorize completion.
For open work, record a rejection with a reason before arranging a new attempt.
Completed work stays closed. A repeated completion check still rejects the empty result.
Preserve the previous run and review history.

If someone closes work as failed or cancelled, you can still inspect the report.
The workbench hides review, completion and blocking controls.
For failed work, use **Retry failed run** when available and follow the approval prompts.
Review the new output after the retry succeeds.

The workbench remembers the acceptance ID returned by your review.
If another review replaces it, check the evidence again before accepting.
After a reload, compare the displayed acceptance and artifact IDs with the review record.
Select the confirmation box before choosing **Close accepted work**.
Changing either ID clears that confirmation.

The first-success CLI sends the ID stored in its checkpoint.
If the close response is lost, keep the checkpoint and run the CLI again without a review reason.
It checks the stored report and the saved acceptance ID.
If the work is `completed` and the evidence matches, the CLI reports completion without another close request.
If the work still awaits closure, check the acceptance ID before repeating the reviewed command.

If you see `acceptance_changed`, reload the work item.
Check the latest reviewer, reason and artifact before closing again.
The same artifact can have a new acceptance ID after another review.

### Inspect executor evidence

The workbench can preview a matching HTTP or process result in **Artifacts**.
This includes local Codex and Claude adapters that return v1 process results.
It checks the linked work, run, executor and walkthrough before showing values.
Conflicting identifiers suppress the preview.
The server checks the stored hashes when you submit a review.

1. Check **Total** and **Discrepancies** when the executor supplies these counts.
2. Select **Show summary** to read the executor's business summary.
3. Keep the summary private. It can contain sensitive business data.
4. Match each report reference to the original artifact in the approved storage system.
5. Inspect any additional evidence separately before deciding.

The preview displays supported `artifact://reports/` references as plain text.
It omits raw output, nested fields and arbitrary links.
Inspect the original artifact when the preview is unavailable.
Legacy process summaries can contain raw output and stay hidden.

You can switch work items while a review is pending.
Return to the original work item to check its progress or error.
A late response preserves your current selection.

### Synthetic operating report

The [first-success CLI](../../scripts/first_success.py) runs a synthetic report through a local process.
Use an isolated development company with an authorized operator.
Run the CLI where the Control Plane process can access the same Python executable and script paths.
Use a reviewed test environment with `CONTROL_PLANE_LOCAL_ADAPTER_ENABLED=true` and `process:first-success-operating-report` in `CONTROL_PLANE_LOCAL_ADAPTER_ALLOWLIST`.
Keep local execution disabled elsewhere.

Supply `PM_API_KEY`, `INTERNAL_SERVICE_KEY` and `CONTROL_PLANE_OPERATOR_TOKEN` through the environment as configured by the service.
Setup can require `control-plane:read`, `work:write`, `work:execute`, `agent:write` and `budget:write` for the selected company.
Creating a company also requires global `company:directory` access.
Use the final service origin directly. The CLI refuses redirects.

Run the example against a local test service.
Replace the example company ID with your isolated company ID.

```bash
python scripts/first_success.py --base-url http://127.0.0.1:8000 \
  --company-id cmp_first_success_demo --run-key operating-report-demo \
  --checkpoint .artifacts/first-success-report-demo.json
```

Inspect the run, linked artifact and recorded usage.
Compare the report with the [synthetic fixture](../../scripts/fixtures/operating_report.json).
Repeat the same command with `--review-reason` and your reason only after approving the report.

The CLI checks report values, evidence identity and zero cost before review or closure.
The CLI compares the artifact IDs from the final wakeup completion event, checkpoint and execution response.
All available IDs must agree. A newer attachment cannot replace the recorded evidence.
Without an ID, the CLI requires exactly one artifact for the company, work item and run.
If the IDs conflict or multiple attachments prevent recovery, inspect the run before retrying.

Acceptance binds the artifact hash and latest run. A later run invalidates that acceptance.
The CLI checks the company, work item, accepted artifact and acceptance ID before reporting completion.

Repeat the original command without a review reason to check a recorded run.

| Status | Meaning | Next action |
| --- | --- | --- |
| `awaiting_explicit_review` | Evidence is available. The work has no recorded acceptance. | Review the report before supplying a reason. |
| `review_unconfirmed` | The CLI has no verified reply to the review request. | Check the current review before you confirm an acceptance ID. |
| `awaiting_closure` | The service recorded acceptance. Closure remains pending. | Check the acceptance ID. Repeat the reviewed command to close the work. |
| `completed` | The service confirms the same acceptance and completed work. | Keep the checkpoint for later checks. |

Before the CLI sends a review, it saves `review_unconfirmed`.
An interruption can leave this status even if the request never reached the service.
The CLI cannot tell which review took effect from the artifact ID alone.
It stops without repeating the review or closing the work.

If the checkpoint says `review_unconfirmed`, inspect the current work item and its review history.
Check the reviewer, reason, run and artifact.
To find the reason, call `GET /api/v1/control-plane/audit-events` with the checkpoint's `company_id`, `work_item_id` and `run_id`.
Find the `outcome.accepted` entry for the current `detail.acceptance_id` and check its `actor_id`, `target_id` and `detail.reason`.
If no acceptance exists, resolve the review in the workbench first.
If you approve the current acceptance, repeat the command with `--review-reason` and `--confirm-acceptance-id`.
Supply the exact acceptance ID that you checked.
During recovery, the CLI requires a reason to confirm your choice.
It does not submit a new review or change the recorded reason.
The CLI rechecks the report, cost and current acceptance before it closes the work or confirms completion.

Use `--confirm-acceptance-id` only while the checkpoint says `review_unconfirmed`.
If the close response is also lost, read the checkpoint again.
For `awaiting_closure` or `completed`, omit both review options and check the status.
If closure is still pending, verify the saved acceptance ID before repeating the command with only `--review-reason`.

Keep the private checkpoint until you verify completion.
Older checkpoints and lost files cannot identify this interruption.
After an earlier interruption, check the review history before you resume with an older checkpoint.

Upgrade the Control Plane before you rely on the CLI to stop a concurrent retry.
Older servers ignore the `require_open_work_item` field.
When the CLI finds no matching run, it sends this field with `true`.
If another operator closes the work as failed before the execution claim, the service refuses the new run.
Check the closure reason before you decide whether to retry.

The CLI checks the work item again after verifying the output and charge.
It stops if the work item has failed or someone cancelled it.
An earlier checkpoint can still describe a pending review or closure.
Check the current work item before acting on that checkpoint.

If a review exists without a matching run, the CLI refuses to start a replacement.
This safeguard covers both acceptance and rejection.
Check the work history before trying again.

The private checkpoint retains setup and output timings across restarts.
Losing the checkpoint makes these timings describe recovery.
`timings.workflow_to_acceptance_seconds` measures wall time from the run request through the verified acceptance response.
It includes human review and excludes closure.
The CLI omits the interval when either observation is missing or the clock moves backwards.

The optional `--workflow agent-http` mode reports pending delivery.
Public health probes send no credentials. Detailed readiness uses only the configured API key and internal key.
Successful probes establish neither a four-runtime delivery nor business acceptance.

## Company templates and knowledge

The [v1 example](../examples/company-playbooks-v1.json) covers software delivery and operating reports.
It assigns 20 review and delivery steps to five roles. It requests no permissions.
The monthly USD 25 Dev limit and the `skill:software-delivery-v1` reference are illustrative.
Import stores the playbooks as company metadata. It grants no permissions and starts no work.

1. Choose a unique company name.
2. Remove secrets, contacts and environment identifiers from the draft.
3. Check role keys, reporting lines, goal owners, budget limits and skill references.
4. Review the permissions in the exact JSON draft.
5. Import with `template:import` and global `company:directory` access.
6. Use the returned `company_id` for the export.
7. Export with `control-plane:read` access to that company.
8. Compare the portable records by local key.
9. Verify the step order within each playbook.

Editing the JSON clears the review checkbox. A name conflict requires a new name and another review.
Import checks existing company names after trimming whitespace and folding case.
For example, `Straße` and `STRASSE` conflict. A matching mission alone does not block import.
The check can read every company name, even when the matching company falls outside the first search page.
Concurrent template imports reserve the same normalized name only once.
Ordinary company creation does not take this reservation. Avoid creating a company with that name during import.
Imported roles and budgets remain paused. Requested permissions stay in metadata.
Obtain separate human approval before enabling roles, granting permissions or authorizing spending.
For older imports, compare the stored links with the original draft before activation.
Earlier imports could lose links when a key contained only whitespace.
Reconcile any missing links manually.

Knowledge records point to an existing artifact in the same company. They
store a URI reference and provenance rather than copied raw content. Provenance
is immutable, role grants are checked against roles in that company, and
updates use optimistic expected-version checks. Expired and deleted records
are inaccessible. Owner deletion creates a durable tombstone; it does not
erase the audit history. Review source artifact, owner, granted roles, expiry,
and version before publication or revision.

Select **Load reader roles** to see available roles for the selected company.
Check the display name, agent ID and role ID before selecting a reader.
Press **Esc** on a reader choice to move to **Retention until** without changing the draft.
Loading roles grants no access.
Check **Reader role IDs** before creating a reference or revising access.
Leave the field empty for owner-only access.

The list can contain up to 500 roles. Existing grants outside this list remain in the field.
Enter missing role IDs manually if the lookup fails or the list is incomplete.
Grant access to at most 100 distinct reader roles per reference.
Remove a role before adding another at the limit.
The form preserves longer pasted lists for correction.
Removing a selected role from an over-limit list returns keyboard focus to **Reader role IDs**.
The server checks each submitted role against the selected company.

Deploy the version-aware API before upgrading the operator console.
Older servers can ignore the version parameter. Older clients can still omit it.
Confirm the company, source and current access before deleting a reference.
After a conflict, read the current record and repeat the review.
Changing company, source or record clears the previous review.
The editor uses local time and preserves an unchanged expiry exactly when revising access.

## Evolution and audit evidence

Evolution release transitions use signed commands bound to a frozen release
snapshot. Shadow, canary, promotion, and rollback commands pass through the
approval gate; non-shadow transitions require an approved decision matching
the release snapshot. Fixed-case evaluation requires at least 50 samples in
each arm. This is a test protocol constraint, not a live-evolution performance
claim. Keep changes in shadow until evidence and the authorized approval are
available.

A required denial can satisfy a policy check. It cannot count as an accepted business outcome.
Include the cost of denied and failed attempts in both comparison arms.
Keep historical evaluations intact after an eligibility rule changes.
Check the original cases and policy when a displayed total equals a limit.
A small overrun can disappear from rounded metrics.
An earlier rejection remains binding even when a new comparison would pass.
Select an evaluation report in the proposal panel.
Check the full report ID and both skill versions below the selector.
The panel selects the linked report when the proposal records a frozen release.
Each new acknowledgement stores the skill ID, agent ID, both versions and both configuration hashes on the proposal.
The panel locks these inputs when the saved configuration is complete.
For older acknowledgements with missing fields, enter the original values from the approved release record.
Other reports remain available for inspection.
If the linked report is missing, verify the original proposal and its evidence before proceeding.
If the browser loses a reply, do not repeat the release.
Reconcile the release on the original proposal.
The panel blocks new release requests while the result is unknown.
An expired command, revoked approval or concurrent confirmation also requires reconciliation.

If reconciliation returns `pending_release_not_found`, reload the proposal.
The Control Plane might already have the receipt.
This response does not confirm a receiver miss.
Check the deployment, rollout state, experiment, linked report and six saved inputs against the approved record.

Reconciliation and recovery require separate operator actions.
After either action succeeds, the panel checks the saved proposal against the receipt and any known release inputs.
If the proposal check fails, the panel keeps the accepted receipt visible.
If the receipt or the proposal fails verification, all four release actions remain disabled.
Reload the page before requesting another release.
Use the original evaluation report ID and version hashes for the approved rollback.
Submit corrected evidence on a new proposal after the release has been frozen.

Task-time skill selection is a separate opt-in path, disabled by default with
`EVOLUTION_SKILL_EXECUTION_ENABLED=false`. If enabled, the traced LLM task
resolves its exact `agent_id:task_type.replace("_", "-")` selection from the
Evolution owner before budget estimation/provider dispatch. Verify the frozen
prompt/model/parameters hash and HMAC, and preserve the actual selected
version in the task-local trace. The Evolution-owned database deduplicates
observations; an unrouted task produces no live canary score. This is execution
plumbing, not proof of live provider performance or an accepted M3 pilot.

For pending release recovery, first use reconcile to retrieve and store a
receiver acknowledgement if one exists. Only use explicit recovery after the
command has expired and the receiver lookup returns definitive `404`. A
timeout, 5xx, or other unknown outcome is not grounds to resubmit. Recovery
uses command ID/payload compare-and-swap and refreshes the approval check for
non-shadow actions. Keep unresolved releases pending until a definitive
receipt or authorized recovery is possible.

An applied command still needs receipt reconciliation when its historical evaluation fails a current check.
For an expired command, a definitive receiver miss permits recovery to restore the last acknowledged state.
If recovery requests a new approval, review the restored state and obtain that approval.
Request the release again on the same proposal.
If the evidence fails validation, the ledger records that restoration and refuses a replacement live command.
Check the audit record and the acknowledged state before requesting an approved rollback.

If the receiver committed a canary command but its acknowledgement was lost,
reconcile from a fresh Control Plane request using the original proposal and
company. Verify that the command ID and approved versions are unchanged and
that both owners report the same canary experiment before promotion or
rollback. The synthetic 50-pair PostgreSQL acceptance test exercises this
handoff and restores the frozen baseline after a simulated regression.

If reconciliation times out, check the original command again.
A missing receipt leaves the command pending for review.
If another request wins, the later acknowledgement returns HTTP 409 with `evolution_release_owner_lost`.
Reload the proposal and verify the saved receipt before acting.
Reconciliation never sends the command to the receiver for execution.

Recovery lookup includes the frozen skill and both versions. The receiver waits
on the same ordered version locks as application before reporting a missing
receipt, and application rechecks expiry after obtaining those locks. This
fences an expired request that was already waiting to apply; a plain unlocked
receipt miss would not establish that an in-flight request is unapplied.

Audit export returns sanitized, company-filtered records for an explicit range
within 90 days and supports keyset pagination. It redacts secret-bearing keys
and credential patterns while retaining identifiers and hash linkage. The
90-day export query bound is not physical storage retention: purge and physical
retention enforcement remain pending.

## R0 evidence and owner review

The Next.js operator proxy is a board surface: every request requires an
authenticated administrator. Configure both its server-only operator token and
`CONTROL_PLANE_INTERNAL_KEY` (Compose defaults this to `INTERNAL_SERVICE_KEY`).
Use the same server-only `PM_API_KEY` on the web and API services when the API
requires it. The proxy sends these credentials to the configured API and keeps
them on the server.

Each write requires an `Origin` header that matches the public workbench origin,
including its scheme and port. The proxy reads `AUTH_URL` first, then
`NEXTAUTH_URL`. If both are unset, it uses the incoming request URL.
The [operator proxy tests](../../frontend/src/app/api/operator/control-plane/%5B...path%5D/route.test.ts)
check this policy for every write method.

Deploy a company-scoped operator grant appropriate to this board; the proxy
does not infer individual tenant membership from an application session.

Run `python scripts/check_operational_readiness.py --evidence <evidence.json> --report <report.json>` only after assembling owner-provided staging evidence. The checker validates inputs; it does not deploy, cut over, or manufacture observations. Engineering input must be marked as passed synthetic and bound to a revision plus source, configuration, migration, and evidence hashes. Staging evidence must identify the runtime and owner, cover at least 14 days and at least 1,000 matching requests, include declared thresholds and sampled metrics, have complete day coverage, and include a non-synthetic restore drill plus rollback readiness for the same revision. The command requires an operator to supply those records; do not fill gaps with estimates.

A successful report means only `eligible_for_production_cutover_review` and
continues to report `production_cutover: pending` and `deployed: false`. A
release owner must review the underlying evidence, deployment-specific
migration requirements, and rollback plan before any separate cutover
decision. Current repository status does not establish those acceptance
conditions.

## Review record

[Analysis] Product controls now cover operator scope, execution, reusable
knowledge, portability, evolution, and sanitized audit export across explicit
Control Plane boundaries.

[Risk:M] Code paths and tests show implementation behavior, but operator-flow
acceptance, native four-runtime conformance, live-evolution evidence, physical
audit retention, and R0 staging evidence remain unaccepted or pending.

[Fixes] Keep remote adapters disabled unless explicitly allowlisted; require
owner review for acceptance and release transitions; retain synthetic labels;
collect owner-supplied, hash-bound staging evidence and validate it with the R0
checker before requesting cutover review.
