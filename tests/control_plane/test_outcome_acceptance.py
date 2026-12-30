"""Business outcome review stays bound to intact, latest-run evidence."""

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from itertools import groupby, product
from typing import Any

import pytest
from sqlalchemy import Row, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from shared.control_plane.domain.execution_policy import ExecutionDenied
from shared.control_plane.domain.outcome_acceptance import validate_outcome
from shared.control_plane.execution_models import ExecutionLeaseTable
from shared.control_plane.execution_store import SqlAlchemyExecutionGovernanceStore
from shared.control_plane.models import (
    AgentRole,
    AgentRun,
    AgentRunStatus,
    Artifact,
    ArtifactType,
    CompanyContext,
    Goal,
    WorkItem,
    WorkItemStatus,
)
from shared.control_plane.outcome_models import OutcomeAcceptanceTable
from shared.control_plane.outcome_store import SqlAlchemyOutcomeStore
from shared.control_plane.run_evidence import hash_evidence
from shared.control_plane.store_factory import ControlPlaneStores
from shared.control_plane.tables import (
    AgentRunTable,
    ArtifactTable,
    AuditEventTable,
    CompanyContextTable,
    WorkItemTable,
)
from shared.control_plane.work_item_operation_use_cases import close_work_item
from tests.control_plane.test_execution_governance import (
    _postgres_schema_factory,
    _wait_for_transaction_lock,
)


async def _seed_reviewable(
    session: AsyncSession,
    *,
    output: dict,
    company_id: str = "cmp_outcome",
    agent_id: str = "review-runner",
    run_id: str = "run_outcome_success",
) -> tuple[WorkItem, AgentRun, Artifact]:
    stores = ControlPlaneStores(session)
    await stores.companies.create_company(CompanyContext(company_id=company_id, name="Outcome Co"))
    work = await stores.work_items.create_work_item(
        WorkItem(
            company_id=company_id,
            title="Review a deliverable",
            status=WorkItemStatus.BLOCKED,
            owner_agent_id=agent_id,
        )
    )
    run = await stores.agent_runs.create_agent_run(
        AgentRun(
            run_id=run_id,
            company_id=company_id,
            agent_id=agent_id,
            status=AgentRunStatus.SUCCEEDED,
            work_item_id=work.work_item_id,
            input_event={"event_id": "evt_outcome_input"},
            output_events=[{"payload": {"output": output}}],
        )
    )
    evidence = {
        "schema_version": "1.0",
        "run_id": run_id,
        "company_id": company_id,
        "status": "succeeded",
        "events": {"output_event_ids": ["evt_outcome_output"]},
        "input_payload_hash": hash_evidence(run.input_event or {}),
        "output_payload_hash": hash_evidence({"output_events": run.output_events}),
    }
    artifact = await stores.artifacts.create_artifact(
        Artifact(
            company_id=company_id,
            artifact_type=ArtifactType.RUN_WALKTHROUGH,
            title="Runner evidence",
            uri=f"artifact://control-plane/runs/{run_id}/evidence",
            content_hash=hash_evidence(evidence),
            run_id=run_id,
            work_item_id=work.work_item_id,
            created_by_agent_id=agent_id,
            metadata={"evidence": evidence},
        )
    )
    await session.flush()
    return work, run, artifact


@pytest.mark.parametrize("output", [{"status": "recorded"}, {}])
@pytest.mark.asyncio
async def test_recorded_or_empty_executor_output_cannot_be_accepted(
    db_session: AsyncSession, output: dict
) -> None:
    work, _, artifact = await _seed_reviewable(db_session, output=output)

    with pytest.raises(ExecutionDenied, match="recorded_run_is_not_business_output"):
        await SqlAlchemyOutcomeStore(db_session).review(
            company_id=work.company_id,
            work_item_id=work.work_item_id,
            artifact_id=artifact.artifact_id,
            actor_id="reviewer",
            verdict="accepted",
            reason="The requested business outcome is present.",
        )


@pytest.mark.parametrize("payload", [None, [], {"output": "ok"}, {"output": [1]}])
@pytest.mark.asyncio
async def test_malformed_stored_result_cannot_be_accepted(
    db_session: AsyncSession, payload: object
) -> None:
    work, run, artifact = await _seed_reviewable(db_session, output={"report": "ready"})
    stored = await db_session.get(AgentRunTable, run.run_id)
    stored.output_events = [{"payload": payload}]
    await db_session.flush()
    with pytest.raises(ExecutionDenied, match="recorded_run_is_not_business_output"):
        await ControlPlaneStores(db_session).outcomes.review(
            company_id=work.company_id,
            work_item_id=work.work_item_id,
            artifact_id=artifact.artifact_id,
            actor_id="reviewer",
            verdict="accepted",
            reason="Check stored evidence.",
        )


@pytest.mark.parametrize("adapter", ["http", "process"])
@pytest.mark.parametrize("cost_marker", [False, True], ids=["references-only", "cost-flag"])
def test_executor_acceptance_depends_on_reviewable_evidence_542(
    adapter: str, cost_marker: bool
) -> None:
    work = WorkItem(
        company_id="cmp_outcome", title="Review a report", status=WorkItemStatus.BLOCKED
    )
    run = AgentRun(
        company_id=work.company_id,
        agent_id="review-runner",
        status=AgentRunStatus.SUCCEEDED,
        work_item_id=work.work_item_id,
    )
    artifact = Artifact(
        company_id=work.company_id,
        work_item_id=work.work_item_id,
        run_id=run.run_id,
        title="Run evidence",
        uri="artifact://control-plane/report",
        content_hash="digest",
    )
    summaries = [
        ({}, False),
        ({"summary": ""}, False),
        ({"summary": " \t\n"}, False),
        ({"summary": {"report": "ready"}}, False),
        ({"summary": "Three inventory items verified."}, True),
    ]
    responses = [
        ({}, False),
        ({"response": {}}, False),
        ({"response": ["report"]}, False),
        ({"response": {"discrepancies": 0}}, True),
    ]
    references = [
        ({"artifact_references": []}, False),
        ({"artifact_references": ["", " \n"]}, False),
        ({"artifact_references": "artifact://reports/r-1"}, False),
        ({"artifact_references": [17, " "]}, False),
        ({"artifact_references": [17, " ", "artifact://reports/r-1"]}, True),
    ]
    markers = {"cost_is_estimate": False} if cost_marker else {}
    if cost_marker:
        references.append(({}, False))
    for (summary, has_summary), (response, has_response), (refs, has_reference) in product(
        summaries, responses, references
    ):
        output = {
            "status": "ok",
            "adapter": adapter,
            "cost_usd": 0.02,
            **markers,
            **summary,
            **response,
            **refs,
        }
        run.output_events = [{"payload": {"output": output}}]
        expected = any((has_summary, has_response, has_reference))
        try:
            validate_outcome(work, run, artifact, reason="Review the report.", verdict="accepted")
        except ExecutionDenied as error:
            assert not expected, output
            assert (error.reason, error.status_code) == ("recorded_run_is_not_business_output", 400)
        else:
            assert expected, output


async def _outcome_state(session: AsyncSession, work_item_id: str) -> list[Sequence[Row[Any]]]:
    await session.flush()
    return [
        (
            await session.execute(
                select(table)
                .where(table.c.work_item_id == work_item_id)
                .order_by(*table.primary_key)
            )
        ).all()
        for table in (
            WorkItemTable.__table__,
            OutcomeAcceptanceTable.__table__,
            AuditEventTable.__table__,
        )
    ]


def _versioned_output(adapter: str, **fields: object) -> dict[str, object]:
    return {
        "status": "ok",
        "adapter": adapter,
        "cost_usd": 0.02,
        "cost_is_estimate": False,
        "summary": "",
        "response": {},
        "artifact_references": [],
        **fields,
    }


@pytest.mark.parametrize("adapter", ["http", "process"])
@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({}, id="empty"),
        pytest.param({"summary": " \t\n", "artifact_references": ["", " \n"]}, id="blank"),
        pytest.param({"response": ["report"]}, id="invalid-response"),
        pytest.param({"summary": {"report": "ready"}}, id="invalid-summary"),
        pytest.param(
            {"artifact_references": "artifact://reports/r-1"}, id="invalid-reference-list"
        ),
        pytest.param({"artifact_references": [17, " "]}, id="invalid-reference-entry"),
    ],
)
@pytest.mark.asyncio
async def test_empty_executor_evidence_cannot_replay_acceptance_or_close_542(
    db_session: AsyncSession, adapter: str, fields: dict[str, object]
) -> None:
    work, run, artifact = await _seed_reviewable(
        db_session, output=_versioned_output(adapter, **fields)
    )
    stores = ControlPlaneStores(db_session)
    scope = {"company_id": work.company_id, "work_item_id": work.work_item_id}
    decision = {
        **scope,
        "artifact_id": artifact.artifact_id,
        "actor_id": "reviewer",
        "verdict": "accepted",
        "reason": "The executor reported success.",
    }
    before = await _outcome_state(db_session, work.work_item_id)
    with pytest.raises(ExecutionDenied, match="^recorded_run_is_not_business_output$"):
        await stores.outcomes.review(**decision)
    assert await _outcome_state(db_session, work.work_item_id) == before

    historical_id = "acc_before_evidence_check"
    db_session.add(
        OutcomeAcceptanceTable(
            **decision,
            acceptance_id=historical_id,
            artifact_hash=artifact.content_hash,
            run_id=run.run_id,
            created_at=datetime.now(UTC),
        )
    )
    work_row = await db_session.get(WorkItemTable, work.work_item_id)
    assert work_row is not None
    work_row.metadata_json = {
        **work_row.metadata_json,
        "acceptance_id": historical_id,
        "accepted_artifact_id": artifact.artifact_id,
    }
    for status in (WorkItemStatus.BLOCKED, WorkItemStatus.COMPLETED):
        work_row.status = status
        before = await _outcome_state(db_session, work.work_item_id)
        with pytest.raises(ExecutionDenied, match="^recorded_run_is_not_business_output$"):
            await stores.outcomes.review(**decision)
        assert await _outcome_state(db_session, work.work_item_id) == before
        with pytest.raises(ExecutionDenied, match="^recorded_run_is_not_business_output$"):
            await close_work_item(
                stores.work_items, **scope, status=WorkItemStatus.COMPLETED, actor_id="reviewer"
            )
        assert await _outcome_state(db_session, work.work_item_id) == before

    work_row.status = WorkItemStatus.BLOCKED
    await db_session.flush()
    rejection = await stores.outcomes.review(
        **dict(decision, verdict="rejected", reason="The result contains no deliverable.")
    )
    rejection_id = rejection["acceptance"]["acceptance_id"]
    persisted_work, reviews, audits = await _outcome_state(db_session, work.work_item_id)
    metadata = persisted_work[0].metadata
    assert metadata["last_outcome_review_id"] == rejection_id
    assert {"acceptance_id", "accepted_artifact_id"}.isdisjoint(metadata)
    assert {(row.acceptance_id, row.verdict) for row in reviews} == {
        (historical_id, "accepted"),
        (rejection_id, "rejected"),
    }
    assert [(row.action, row.detail["acceptance_id"]) for row in audits] == [
        ("outcome.rejected", rejection_id)
    ]


@pytest.mark.parametrize(
    "output",
    [
        pytest.param(
            _versioned_output("process", summary="Three inventory items verified."), id="summary"
        ),
        pytest.param(_versioned_output("http", response={"discrepancies": 0}), id="response"),
        pytest.param(
            _versioned_output("http", artifact_references=[" ", "artifact://reports/r-1"]),
            id="reference",
        ),
        pytest.param({"status": "ok", "response": {"report": "ready"}}, id="unversioned-response"),
        pytest.param(
            {
                "status": "ok",
                "adapter": "process",
                "exit_code": 0,
                "stdout": "Three inventory items verified.\n",
                "stderr": "",
                "summary": "Three inventory items verified.",
            },
            id="legacy-stdout",
        ),
    ],
)
@pytest.mark.asyncio
async def test_reviewable_executor_output_can_be_accepted_and_closed(
    db_session: AsyncSession, output: dict[str, object]
) -> None:
    work, _, artifact = await _seed_reviewable(db_session, output=output)
    stores = ControlPlaneStores(db_session)
    scope = {"company_id": work.company_id, "work_item_id": work.work_item_id}
    review = await stores.outcomes.review(
        **scope,
        artifact_id=artifact.artifact_id,
        actor_id="reviewer",
        verdict="accepted",
        reason="Reviewed the output.",
    )
    assert review["acceptance"]["verdict"] == "accepted"
    closed = await close_work_item(
        stores.work_items, **scope, status=WorkItemStatus.COMPLETED, actor_id="reviewer"
    )
    assert closed.status == WorkItemStatus.COMPLETED


@pytest.mark.asyncio
async def test_native_acceptance_requires_original_pjm_proof_545(db_session: AsyncSession) -> None:
    work, run, artifact = await _seed_reviewable(
        db_session, agent_id="pjm-agent", output={"status": "delivered"}
    )
    stores = ControlPlaneStores(db_session)
    goal = await stores.goals.create_goal(
        Goal(company_id=work.company_id, title="Deliver a report")
    )
    work_row = await db_session.get(WorkItemTable, work.work_item_id)
    run_row = await db_session.get(AgentRunTable, run.run_id)
    proof_row = await db_session.get(ArtifactTable, artifact.artifact_id)
    assert work_row is not None and run_row is not None and proof_row is not None
    for row in (work_row, run_row, proof_row):
        row.goal_id = goal.goal_id
    work_row.metadata_json = {"native_delivery_run_id": run.run_id}
    evidence = {**artifact.metadata["evidence"], "trigger": "native_parent_delivery"}
    proof_row.metadata_json = {"evidence": evidence}
    proof_row.content_hash = hash_evidence(evidence)
    sibling = await stores.artifacts.create_artifact(
        artifact.model_copy(
            update={
                "artifact_id": "art_other_delivery_proof",
                "uri": "artifact://control-plane/other-proof",
                "goal_id": goal.goal_id,
                "metadata": proof_row.metadata_json,
                "content_hash": proof_row.content_hash,
            }
        )
    )
    scope = {
        "company_id": work.company_id,
        "work_item_id": work.work_item_id,
        "actor_id": "reviewer",
    }
    proof_key = "native_delivery_evidence_artifact_id"

    async def review() -> dict[str, Any]:
        return await stores.outcomes.review(
            **scope,
            artifact_id=artifact.artifact_id,
            verdict="accepted",
            reason="Reviewed delivery.",
        )

    async def close() -> WorkItem:
        return await close_work_item(stores.work_items, **scope, status=WorkItemStatus.COMPLETED)

    async def verify_provenance(*operations: Callable[[], Awaitable[object]]) -> None:
        before = await _outcome_state(db_session, work.work_item_id)
        for creator, linked_id in product(
            ("pjm-agent", "dev-agent", None), (artifact.artifact_id, sibling.artifact_id, None)
        ):
            if (creator, linked_id) == ("pjm-agent", artifact.artifact_id):
                continue
            proof_row.created_by_agent_id = creator
            run_row.metadata_json = {proof_key: linked_id} if linked_id is not None else {}
            await db_session.flush()
            for operation in operations:
                with pytest.raises(
                    ExecutionDenied, match="^native_delivery_artifact_required$"
                ) as denied:
                    await operation()
                assert denied.value.status_code == 409
                assert await _outcome_state(db_session, work.work_item_id) == before
        proof_row.created_by_agent_id = "pjm-agent"
        run_row.metadata_json = {proof_key: artifact.artifact_id}
        await db_session.flush()

    await verify_provenance(review)
    accepted = await review()
    accepted_state = await _outcome_state(db_session, work.work_item_id)
    await verify_provenance(review, close)
    assert await review() == accepted
    assert await _outcome_state(db_session, work.work_item_id) == accepted_state
    assert (await close()).status == WorkItemStatus.COMPLETED


@pytest.mark.asyncio
async def test_artifact_evidence_tampering_is_rejected_before_acceptance(
    db_session: AsyncSession,
) -> None:
    work, _, artifact = await _seed_reviewable(
        db_session, output={"status": "ok", "response": {"report": "ready"}}
    )
    artifact_row = await db_session.get(ArtifactTable, artifact.artifact_id)
    assert artifact_row is not None
    artifact_row.metadata_json = {
        **artifact_row.metadata_json,
        "evidence": {**artifact_row.metadata_json["evidence"], "status": "failed"},
    }
    await db_session.flush()

    with pytest.raises(ExecutionDenied, match="artifact_evidence_integrity_failed"):
        await SqlAlchemyOutcomeStore(db_session).review(
            company_id=work.company_id,
            work_item_id=work.work_item_id,
            artifact_id=artifact.artifact_id,
            actor_id="reviewer",
            verdict="accepted",
            reason="Review the original run evidence.",
        )


@pytest.mark.asyncio
async def test_new_execution_claim_revokes_prior_acceptance_and_prevents_close(
    db_session: AsyncSession,
) -> None:
    work, _, artifact = await _seed_reviewable(
        db_session, output={"status": "ok", "response": {"document": "v1"}}
    )
    stores = ControlPlaneStores(db_session)
    agent = await stores.agent_registry.create_agent_role(
        AgentRole(
            company_id=work.company_id,
            agent_id=work.owner_agent_id or "review-runner",
            display_name="Review Runner",
            adapter_type="process",
            permissions=["work.execute", "adapter:process", "tool:wakeup"],
            adapter_config={"command": ["python", "-c", "print('rerun')"], "max_cost_usd": 0},
        )
    )
    outcomes = SqlAlchemyOutcomeStore(db_session)
    await outcomes.review(
        company_id=work.company_id,
        work_item_id=work.work_item_id,
        artifact_id=artifact.artifact_id,
        actor_id="reviewer",
        verdict="accepted",
        reason="Reviewed the original deliverable.",
    )
    await db_session.commit()

    governance = SqlAlchemyExecutionGovernanceStore(db_session)
    ticket = await governance.claim(
        agent,
        run_id="run_outcome_rerun",
        payload={"task": "rerun"},
        work_item_id=work.work_item_id,
        goal_id=None,
        actor_id="operator",
        idempotency_key="outcome-rerun-key",
    )
    rerun = await stores.agent_runs.create_agent_run(
        AgentRun(
            run_id=ticket.run_id,
            company_id=work.company_id,
            agent_id=agent.agent_id,
            status=AgentRunStatus.RUNNING,
            work_item_id=work.work_item_id,
            started_at=datetime.now(UTC) + timedelta(seconds=1),
            input_event={"event_id": "evt_rerun_input"},
        )
    )
    await governance.settle(ticket, cost_usd=ticket.ceiling_usd, failed=True)
    await db_session.flush()

    current_work = await db_session.get(WorkItemTable, work.work_item_id)
    assert current_work is not None
    assert "acceptance_id" not in current_work.metadata_json
    assert "accepted_artifact_id" not in current_work.metadata_json
    assert rerun.run_id != artifact.run_id
    with pytest.raises(ExecutionDenied, match="accepted_artifact_required"):
        await stores.work_items.update_work_item_status(work.work_item_id, status="completed")


@pytest.mark.parametrize("close", [False, True], ids=["review", "close"])
@pytest.mark.parametrize(
    "tied_run_id, supersedes",
    [
        pytest.param("run_tie_z", True, id="higher-id"),
        pytest.param("run_tie_a", False, id="lower-id"),
    ],
)
@pytest.mark.asyncio
async def test_outcome_decisions_use_higher_run_id_when_start_times_tie(
    db_session: AsyncSession, close: bool, tied_run_id: str, supersedes: bool
) -> None:
    work, run, artifact = await _seed_reviewable(
        db_session, output={"report": "ready"}, run_id="run_tie_m"
    )
    stores = ControlPlaneStores(db_session)
    scope = {
        "company_id": work.company_id,
        "work_item_id": work.work_item_id,
        "actor_id": "reviewer",
    }
    review_request = {
        **scope,
        "artifact_id": artifact.artifact_id,
        "verdict": "accepted",
        "reason": "Reviewed the original report.",
    }
    if close:
        await stores.outcomes.review(**review_request)

    await stores.agent_runs.create_agent_run(
        AgentRun(
            run_id=tied_run_id,
            company_id=run.company_id,
            agent_id=run.agent_id,
            status=AgentRunStatus.SUCCEEDED,
            work_item_id=work.work_item_id,
            started_at=run.started_at,
            output_events=run.output_events,
        )
    )

    denial = "accepted_artifact_required" if close else "acceptance_evidence_link_mismatch"
    expected = pytest.raises(ExecutionDenied, match=denial) if supersedes else nullcontext()
    with expected:
        if close:
            closed = await close_work_item(
                stores.work_items, **scope, status=WorkItemStatus.COMPLETED
            )
            assert closed.status == WorkItemStatus.COMPLETED
        else:
            review = await stores.outcomes.review(**review_request)
            assert review["acceptance"]["verdict"] == "accepted"
            assert review["acceptance"]["run_id"] == run.run_id


@pytest.mark.asyncio
async def test_active_and_uncertain_lease_blocks_work_mutation_until_controlled_recovery(
    db_session: AsyncSession,
) -> None:
    stores = ControlPlaneStores(db_session)
    company_id = "cmp_outcome_lease"
    await stores.companies.create_company(CompanyContext(company_id=company_id, name="Lease Co"))
    agent = await stores.agent_registry.create_agent_role(
        AgentRole(
            company_id=company_id,
            agent_id="lease-runner",
            display_name="Lease Runner",
            adapter_type="process",
            adapter_config={"command": ["python", "-c", "pass"], "max_cost_usd": 0},
        )
    )
    work = await stores.work_items.create_work_item(
        WorkItem(
            company_id=company_id,
            title="Work with uncertain effects",
            status=WorkItemStatus.BLOCKED,
            owner_agent_id=agent.agent_id,
        )
    )
    run = await stores.agent_runs.create_agent_run(
        AgentRun(
            run_id="run_outcome_uncertain",
            company_id=company_id,
            agent_id=agent.agent_id,
            status=AgentRunStatus.RUNNING,
            work_item_id=work.work_item_id,
            input_event={"event_id": "evt_uncertain_input"},
        )
    )
    lease = ExecutionLeaseTable(
        execution_id="e" * 64,
        company_id=company_id,
        resource_id=f"work:{work.work_item_id}",
        intent_hash="a" * 64,
        run_id=run.run_id,
        owner_id="lease-owner",
        state="running",
        expires_at=datetime.now(UTC) + timedelta(minutes=2),
        created_at=datetime.now(UTC),
    )
    db_session.add(lease)
    await db_session.flush()
    governance = stores.executions

    with pytest.raises(ExecutionDenied, match="execution_control_or_recovery_required"):
        await stores.work_items.update_work_item_status(work.work_item_id, status="completed")
    with pytest.raises(ExecutionDenied, match="execution_control_or_recovery_required"):
        await stores.work_items.update_work_item_status(
            work.work_item_id, status="blocked", owner_agent_id="other-runner"
        )
    controlled = await governance.request_control(
        run_id=run.run_id,
        company_id=company_id,
        action="pause",
        reason="Pause while an operator examines external effects.",
        actor_id="operator",
    )
    assert controlled["state"] == "requested"
    assert lease.control_action == "pause"

    lease.state = "recovery_required"
    lease.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    recovered = await governance.recover(
        run_id=run.run_id,
        company_id=company_id,
        reason="Operator reconciled the uncertain process effects.",
        actor_id="operator",
    )
    await db_session.commit()
    assert recovered == {
        "run_id": run.run_id,
        "state": "failed",
        "handoff": "operator_reviewed_retry",
    }
    assert lease.state == "failed"


@pytest.mark.parametrize("review_first", [False, True])
@pytest.mark.asyncio
async def test_modified_run_payload_cannot_be_reviewed_or_closed(
    db_session: AsyncSession, review_first: bool
) -> None:
    work, run, artifact = await _seed_reviewable(
        db_session, output={"status": "ok", "response": {"report": "reviewed-v1"}}
    )
    outcomes = SqlAlchemyOutcomeStore(db_session)
    if review_first:
        await outcomes.review(
            company_id=work.company_id,
            work_item_id=work.work_item_id,
            artifact_id=artifact.artifact_id,
            actor_id="reviewer",
            verdict="accepted",
            reason="Reviewed the original report.",
        )
    stored_run = await db_session.get(AgentRunTable, run.run_id)
    assert stored_run is not None
    stored_run.output_events = [{"payload": {"output": {"status": "ok", "report": "changed-v2"}}}]
    await db_session.flush()
    with pytest.raises(ExecutionDenied, match="artifact_evidence_integrity_failed"):
        if review_first:
            await ControlPlaneStores(db_session).work_items.update_work_item_status(
                work.work_item_id, status="completed"
            )
        else:
            await outcomes.review(
                company_id=work.company_id,
                work_item_id=work.work_item_id,
                artifact_id=artifact.artifact_id,
                actor_id="reviewer",
                verdict="accepted",
                reason="Review the claimed original report.",
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("verdicts", product(("accepted", "rejected"), repeat=3))
async def test_review_history_is_invariant_under_adjacent_retries(db_session, verdicts):
    work, run, artifact = await _seed_reviewable(db_session, output={"report": "reviewable"})
    outcomes = SqlAlchemyOutcomeStore(db_session)
    padded_reason = "  Read the report.  "
    retry_reason = "\tRead the report.\n"
    last_verdict = verdicts[-1]
    history = [("reviewer", verdict, padded_reason) for verdict in verdicts] + [
        ("reviewer", last_verdict, retry_reason),
        ("other-reviewer", last_verdict, retry_reason),
        ("other-reviewer", last_verdict, "Checked the source data."),
        ("reviewer", last_verdict, padded_reason),
    ]
    decisions = [(actor_id, verdict, reason.strip()) for actor_id, verdict, reason in history]
    seen = []
    for actor_id, verdict, reason in history:
        review = await outcomes.review(
            company_id=work.company_id,
            work_item_id=work.work_item_id,
            artifact_id=artifact.artifact_id,
            actor_id=actor_id,
            verdict=verdict,
            reason=reason,
        )
        acceptance_id = review["acceptance"]["acceptance_id"]
        seen.append(acceptance_id)
        stored_work = await db_session.get(WorkItemTable, work.work_item_id, populate_existing=True)
        assert stored_work is not None
        assert stored_work.status == WorkItemStatus.BLOCKED
        metadata = stored_work.metadata_json
        assert metadata["last_outcome_review_id"] == acceptance_id
        if verdict == "accepted":
            assert metadata["acceptance_id"] == acceptance_id
            assert metadata["accepted_artifact_id"] == artifact.artifact_id
        else:
            assert "acceptance_id" not in metadata
            assert "accepted_artifact_id" not in metadata

    blocks = [len(list(group)) for _, group in groupby(decisions)]
    assert [len(list(group)) for _, group in groupby(seen)] == blocks
    expected = dict(zip(seen, decisions, strict=True))
    assert len(expected) == len(blocks)

    work_items = ControlPlaneStores(db_session).work_items
    current_acceptance_id = seen[-1] if last_verdict == "accepted" else None
    for acceptance_id in expected:
        if acceptance_id == current_acceptance_id:
            continue
        with pytest.raises(ExecutionDenied, match="acceptance_changed"):
            await close_work_item(
                work_items,
                company_id=work.company_id,
                work_item_id=work.work_item_id,
                status=WorkItemStatus.COMPLETED,
                actor_id="reviewer",
                expected_acceptance_id=acceptance_id,
            )

    rows = await db_session.scalars(select(OutcomeAcceptanceTable))
    assert {row.acceptance_id: (row.actor_id, row.verdict, row.reason) for row in rows} == expected

    audits = (
        await db_session.scalars(
            select(AuditEventTable).where(AuditEventTable.action.like("outcome.%"))
        )
    ).all()
    audits_by_review = {audit.detail["acceptance_id"]: audit for audit in audits}
    assert len(audits) == len(expected)
    assert audits_by_review.keys() == expected.keys()
    for acceptance_id, (actor_id, verdict, reason) in expected.items():
        audit = audits_by_review[acceptance_id]
        assert (audit.actor_type, audit.actor_id) == ("operator", actor_id)
        assert (audit.action, audit.detail["reason"]) == (f"outcome.{verdict}", reason)
        assert (audit.company_id, audit.work_item_id, audit.run_id) == (
            work.company_id,
            work.work_item_id,
            run.run_id,
        )
        assert (audit.target_type, audit.target_id) == ("artifact", artifact.artifact_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status", [WorkItemStatus.COMPLETED, WorkItemStatus.FAILED, WorkItemStatus.CANCELLED]
)
@pytest.mark.parametrize(
    "actor_id, reason", product(("reviewer", "other"), ("Closed.", "Retried."))
)
async def test_close_replay_preserves_timestamp_and_audit(
    db_session: AsyncSession, status: WorkItemStatus, actor_id: str, reason: str
) -> None:
    work, _, artifact = await _seed_reviewable(db_session, output={"report": "reviewable"})
    scope = {"company_id": work.company_id, "work_item_id": work.work_item_id}
    stores = ControlPlaneStores(db_session)
    if status == WorkItemStatus.COMPLETED:
        await stores.outcomes.review(
            **scope,
            artifact_id=artifact.artifact_id,
            actor_id="reviewer",
            verdict="accepted",
            reason="Reviewed the report.",
        )

    closed = await close_work_item(
        stores.work_items, **scope, status=status, actor_id="reviewer", reason="Closed."
    )
    await db_session.commit()
    db_session.expire_all()
    initial = await stores.work_items.get_work_item(work.work_item_id)
    assert initial is not None

    replayed = await close_work_item(
        stores.work_items, **scope, status=status, actor_id=actor_id, reason=reason
    )
    await db_session.commit()
    db_session.expire_all()
    persisted = await stores.work_items.get_work_item(work.work_item_id)
    assert persisted is not None
    assert closed.status == initial.status == replayed.status == persisted.status == status
    assert initial.updated_at == replayed.updated_at == persisted.updated_at
    audits = (
        await db_session.scalars(
            select(AuditEventTable).where(AuditEventTable.work_item_id == work.work_item_id)
        )
    ).all()
    close_audits = [audit for audit in audits if audit.detail.get("command") == "close"]
    assert [(audit.actor_id, audit.detail["reason"]) for audit in close_audits] == [
        ("reviewer", "Closed.")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["accepted", "rejected"])
@pytest.mark.parametrize(
    ("status", "prior_verdict"),
    [
        pytest.param(WorkItemStatus.FAILED, None, id="failed-unreviewed"),
        pytest.param(WorkItemStatus.FAILED, "accepted", id="failed-accepted"),
        pytest.param(WorkItemStatus.FAILED, "rejected", id="failed-rejected"),
        pytest.param(WorkItemStatus.CANCELLED, None, id="cancelled-unreviewed"),
        pytest.param(WorkItemStatus.CANCELLED, "accepted", id="cancelled-accepted"),
        pytest.param(WorkItemStatus.CANCELLED, "rejected", id="cancelled-rejected"),
        pytest.param(WorkItemStatus.COMPLETED, "accepted", id="completed-accepted"),
    ],
)
async def test_closed_work_rejects_new_outcome_decisions(
    db_session: AsyncSession, status: WorkItemStatus, prior_verdict: str | None, verdict: str
) -> None:
    work, _, artifact = await _seed_reviewable(db_session, output={"report": "ready"})
    stores = ControlPlaneStores(db_session)
    scope = dict(company_id=work.company_id, work_item_id=work.work_item_id)
    decision = dict(**scope, artifact_id=artifact.artifact_id, actor_id="reviewer")
    reason = "Reviewed the report."
    original = None
    if prior_verdict is not None:
        original = await stores.outcomes.review(**decision, verdict=prior_verdict, reason=reason)

    closed = await close_work_item(stores.work_items, **scope, status=status, actor_id="closer")
    assert closed.status == status
    await db_session.commit()
    before = await _outcome_state(db_session, work.work_item_id)

    if original is not None:
        replay = await stores.outcomes.review(**decision, verdict=prior_verdict, reason=reason)
        assert replay["acceptance"] == original["acceptance"]
        assert replay["work_item"]["status"] == status.value
        assert await _outcome_state(db_session, work.work_item_id) == before

    new_reason = "Checked the source data." if verdict == prior_verdict else reason
    with pytest.raises(ExecutionDenied) as denied:
        await stores.outcomes.review(**decision, verdict=verdict, reason=new_reason)
    assert (denied.value.reason, denied.value.status_code) == ("work_item_closed", 409)
    assert await _outcome_state(db_session, work.work_item_id) == before


@pytest.mark.asyncio
async def test_postgres_concurrent_review_and_close_have_one_effect():
    async with _postgres_schema_factory("review_replay") as factory:
        async with factory.begin() as session:
            work, _, artifact = await _seed_reviewable(session, output={"report": "reviewable"})
        scope = {"company_id": work.company_id, "work_item_id": work.work_item_id}

        async def review(actor="reviewer", reason="Reviewed the report."):
            async with factory.begin() as session:
                return await SqlAlchemyOutcomeStore(session).review(
                    **scope,
                    artifact_id=artifact.artifact_id,
                    actor_id=actor,
                    verdict="accepted",
                    reason=reason,
                )

        async def close():
            async with factory.begin() as session:
                return await close_work_item(
                    ControlPlaneStores(session).work_items,
                    **scope,
                    actor_id="reviewer",
                    status=WorkItemStatus.COMPLETED,
                    reason="Accepted.",
                )

        reviews = await asyncio.gather(review(), review(), review())
        assert len({r["acceptance"]["acceptance_id"] for r in reviews}) == 1
        closes = await asyncio.gather(close(), close(), close())
        assert len({r.updated_at for r in closes}) == 1
        assert all(r.status == "completed" for r in closes)
        assert (await review())["acceptance"] == reviews[0]["acceptance"]
        for actor, reason in (
            ("other", "Reviewed the report."),
            ("reviewer", "A different decision."),
        ):
            with pytest.raises(ExecutionDenied, match="work_item_closed"):
                await review(actor, reason)
        async with factory() as session:
            audits = (await session.scalars(select(AuditEventTable))).all()
            assert [a.action for a in audits].count("outcome.accepted") == 1
            assert len([a for a in audits if a.detail.get("command") == "close"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("close_first", [True, False], ids=["close-first", "review-first"])
@pytest.mark.parametrize("commit_first", [True, False], ids=["commit", "rollback"])
@pytest.mark.parametrize("verdict", ["accepted", "rejected"])
async def test_postgres_pinned_close_competes_with_replacement_review(
    close_first: bool, commit_first: bool, verdict: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _postgres_schema_factory("pinned_close_review") as factory:
        async with factory.begin() as setup:
            work, run, artifact = await _seed_reviewable(setup, output={"report": "ready"})
            scope = dict(company_id=work.company_id, work_item_id=work.work_item_id)
            accepted = await SqlAlchemyOutcomeStore(setup).review(
                **scope,
                artifact_id=artifact.artifact_id,
                actor_id="original-reviewer",
                verdict="accepted",
                reason="Reviewed the report.",
            )
            acceptance_id = accepted["acceptance"]["acceptance_id"]

        close_time = work.updated_at + timedelta(seconds=1)
        monkeypatch.setattr("shared.control_plane.work_item_store.now_utc", lambda: close_time)
        close_reason = "Complete the reviewed work."
        replacement = dict(
            **scope,
            artifact_id=artifact.artifact_id,
            actor_id="second-reviewer",
            verdict=verdict,
            reason="Checked the source data.",
        )

        async def close(session: AsyncSession) -> WorkItem:
            return await close_work_item(
                ControlPlaneStores(session).work_items,
                **scope,
                status=WorkItemStatus.COMPLETED,
                actor_id="closer",
                reason=close_reason,
                expected_acceptance_id=acceptance_id,
            )

        async def review(session: AsyncSession) -> dict[str, Any]:
            return await SqlAlchemyOutcomeStore(session).review(**replacement)

        close_wins = close_first == commit_first
        winner, loser = (close, review) if close_wins else (review, close)
        first_command, second_command = (close, review) if close_first else (review, close)
        denial = "work_item_closed" if close_wins else "acceptance_changed"

        async def expect_conflict(command: Awaitable[WorkItem | dict[str, Any]]) -> None:
            with pytest.raises(ExecutionDenied) as error:
                await command
            assert (error.value.reason, error.value.status_code) == (denial, 409)

        async with factory() as first, factory() as second:
            # Keep the pre-lock row in the second session's identity map.
            cached = await second.get(WorkItemTable, work.work_item_id)
            assert cached is not None
            assert cached.status == WorkItemStatus.BLOCKED
            assert cached.metadata_json["acceptance_id"] == acceptance_id
            before_work, before_reviews, before_audits = await _outcome_state(
                second, work.work_item_id
            )
            first_pid = await first.scalar(text("SELECT pg_backend_pid()"))
            second_pid = await second.scalar(text("SELECT pg_backend_pid()"))
            first_result = await first_command(first)
            pending = asyncio.create_task(second_command(second))
            try:
                await _wait_for_transaction_lock(first, first_pid, second_pid)
                if commit_first:
                    await first.commit()
                    await expect_conflict(pending)
                    winner_result = first_result
                else:
                    await first.rollback()
                    winner_result = await pending
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            await second.commit()

        async with factory() as session:
            committed = await _outcome_state(session, work.work_item_id)
        work_rows, reviews, audits = committed
        (saved_work,) = work_rows
        (original_work,) = before_work
        (original_review,) = before_reviews
        (original_audit,) = before_audits
        assert original_review in reviews
        assert original_audit in audits
        (audit,) = [row for row in audits if row.audit_event_id != original_audit.audit_event_id]
        assert (audit.company_id, audit.work_item_id) == (work.company_id, work.work_item_id)
        metadata = dict(original_work.metadata)
        if close_wins:
            assert reviews == before_reviews
            assert isinstance(winner_result, WorkItem)
            assert winner_result.updated_at == close_time
            assert (saved_work.status, saved_work.updated_at) == (WorkItemStatus.COMPLETED, close_time)
            assert (audit.action, audit.target_type, audit.target_id) == (
                "work_item.updated",
                "work_item",
                work.work_item_id,
            )
            assert (audit.actor_type, audit.actor_id) == ("user", "closer")
            assert audit.detail["command"] == "close"
            assert audit.detail["status"] == WorkItemStatus.COMPLETED
            assert audit.detail["acceptance_id"] == acceptance_id
            assert audit.detail["reason"] == close_reason
        else:
            (receipt,) = [row for row in reviews if row.acceptance_id != acceptance_id]
            assert isinstance(winner_result, dict)
            assert winner_result["acceptance"]["acceptance_id"] == receipt.acceptance_id
            assert {field: receipt._mapping[field] for field in replacement} == replacement
            assert (receipt.run_id, receipt.artifact_hash) == (run.run_id, artifact.content_hash)
            assert (saved_work.status, saved_work.updated_at) == (
                WorkItemStatus.BLOCKED,
                original_work.updated_at,
            )
            metadata["last_outcome_review_id"] = receipt.acceptance_id
            if verdict == "accepted":
                metadata["acceptance_id"] = receipt.acceptance_id
            else:
                del metadata["acceptance_id"]
                del metadata["accepted_artifact_id"]
            assert (audit.action, audit.target_type, audit.target_id) == (
                f"outcome.{verdict}",
                "artifact",
                artifact.artifact_id,
            )
            assert (audit.actor_type, audit.actor_id, audit.run_id) == (
                "operator",
                replacement["actor_id"],
                run.run_id,
            )
            assert audit.detail == {
                "acceptance_id": receipt.acceptance_id,
                "artifact_hash": artifact.content_hash,
                "reason": replacement["reason"],
            }
        assert saved_work.metadata == metadata
        assert saved_work.created_at == original_work.created_at

        monkeypatch.setattr(
            "shared.control_plane.work_item_store.now_utc", lambda: close_time + timedelta(seconds=1)
        )
        async with factory.begin() as session:
            assert await winner(session) == winner_result
        async with factory.begin() as session:
            assert await _outcome_state(session, work.work_item_id) == committed
            await expect_conflict(loser(session))
        async with factory() as session:
            assert await _outcome_state(session, work.work_item_id) == committed


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["close", "replay"])
@pytest.mark.parametrize("field", ["verdict", "artifact_hash", "artifact_id", "run_id"])
async def test_cached_receipt_cannot_override_persisted_evidence_039beb8(
    db_session: AsyncSession, operation: str, field: str
) -> None:
    work, _, artifact = await _seed_reviewable(db_session, output={"report": "ready"})
    stores = ControlPlaneStores(db_session)
    scope = dict(company_id=work.company_id, work_item_id=work.work_item_id, actor_id="reviewer")
    decision = dict(**scope, artifact_id=artifact.artifact_id, verdict="accepted", reason="Reviewed.")
    review = await stores.outcomes.review(**decision)
    if operation == "replay":
        await close_work_item(stores.work_items, **scope, status=WorkItemStatus.COMPLETED)
    receipt_id = review["acceptance"]["acceptance_id"]
    cached = await db_session.get(OutcomeAcceptanceTable, receipt_id)
    _, other_run, other_artifact = await _seed_reviewable(
        db_session, output={"report": "other"}, company_id="cmp_other", run_id="run_other"
    )
    changes = {
        "verdict": "rejected",
        "artifact_hash": other_artifact.content_hash,
        "artifact_id": other_artifact.artifact_id,
        "run_id": other_run.run_id,
    }
    await db_session.execute(
        OutcomeAcceptanceTable.__table__.update()
        .where(OutcomeAcceptanceTable.acceptance_id == receipt_id)
        .values({field: changes[field]})
    )
    assert getattr(cached, field) != changes[field]
    before = await _outcome_state(db_session, work.work_item_id)
    if operation == "close":
        with pytest.raises(ExecutionDenied, match="^accepted_artifact_required$"):
            await close_work_item(stores.work_items, **scope, status=WorkItemStatus.COMPLETED)
    else:
        with pytest.raises(ExecutionDenied, match="^work_item_closed$"):
            await stores.outcomes.review(**decision)
    assert await _outcome_state(db_session, work.work_item_id) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(("close", "commit"), product([False, True], repeat=2))
async def test_postgres_outcome_observes_rerun_after_company_lock(
    close: bool, commit: bool
) -> None:
    async with _postgres_schema_factory("outcome_wait") as factory:
        async with factory.begin() as setup:
            work, run, artifact = await _seed_reviewable(setup, output={"report": "ready"})
            scope = dict(company_id=work.company_id, work_item_id=work.work_item_id, actor_id="reviewer")
            decision = dict(**scope, artifact_id=artifact.artifact_id, verdict="accepted", reason="OK")
            if close:
                await SqlAlchemyOutcomeStore(setup).review(**decision)
        async with factory() as writer, factory() as reader:
            await writer.get(CompanyContextTable, work.company_id, with_for_update={"key_share": True})
            writer_pid = await writer.scalar(text("SELECT pg_backend_pid()"))
            reader_pid = await reader.scalar(text("SELECT pg_backend_pid()"))
            before = await _outcome_state(reader, work.work_item_id)
            stores = ControlPlaneStores(reader)
            command = (
                close_work_item(stores.work_items, **scope, status=WorkItemStatus.COMPLETED)
                if close else stores.outcomes.review(**decision)
            )
            pending = asyncio.create_task(command)
            try:
                await _wait_for_transaction_lock(writer, writer_pid, reader_pid)
                await ControlPlaneStores(writer).agent_runs.create_agent_run(
                    run.model_copy(update={"run_id": "run_new", "started_at": run.started_at + timedelta(seconds=1)})
                )
                if commit:
                    await writer.commit()
                    code = "accepted_artifact_required" if close else "acceptance_evidence_link_mismatch"
                    with pytest.raises(ExecutionDenied, match=code):
                        await pending
                    assert await _outcome_state(reader, work.work_item_id) == before
                else:
                    await writer.rollback()
                    result = await pending
                    if close:
                        assert result.status == WorkItemStatus.COMPLETED
                    else:
                        assert result["acceptance"]["run_id"] == run.run_id
            finally:
                if not pending.done():
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("pinned", [None, "acc_a", "acc_z"])
async def test_rejection_replay_prefers_explicit_receipt_then_latest_id(
    db_session: AsyncSession, pinned: str | None
) -> None:
    work, run, artifact = await _seed_reviewable(db_session, output={"report": "ready"})
    decision = dict(
        company_id=work.company_id,
        work_item_id=work.work_item_id,
        actor_id="reviewer",
        artifact_id=artifact.artifact_id,
        verdict="rejected",
        reason="Incomplete.",
    )
    for key in ("acc_z", "acc_a"):
        db_session.add(OutcomeAcceptanceTable(
            **decision, acceptance_id=key, run_id=run.run_id, artifact_hash=artifact.content_hash,
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        ))
    row = await db_session.get(WorkItemTable, work.work_item_id)
    row.metadata_json = {"last_outcome_review_id": pinned} if pinned else {}
    before = await _outcome_state(db_session, work.work_item_id)
    replay = await SqlAlchemyOutcomeStore(db_session).review(**decision)
    assert replay["acceptance"]["acceptance_id"] == (pinned or "acc_z")
    assert await _outcome_state(db_session, work.work_item_id) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_artifact", [True, False])
async def test_review_distinguishes_missing_artifact_from_missing_run(
    db_session: AsyncSession, missing_artifact: bool
) -> None:
    work, run, artifact = await _seed_reviewable(db_session, output={"report": "ready"})
    stored = await db_session.get(AgentRunTable, run.run_id)
    stored.work_item_id = None
    reason, status = ("artifact_not_found", 404) if missing_artifact else ("acceptance_run_required", 400)
    with pytest.raises(ExecutionDenied, match=reason) as error:
        await SqlAlchemyOutcomeStore(db_session).review(
            company_id=work.company_id, work_item_id=work.work_item_id,
            artifact_id="art_absent" if missing_artifact else artifact.artifact_id,
            verdict="accepted", reason="Reviewed.", actor_id="reviewer",
        )
    assert error.value.status_code == status
