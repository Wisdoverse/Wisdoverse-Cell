"""Business outcome review stays bound to intact, latest-run evidence."""

import asyncio
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from itertools import groupby, product

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.control_plane.domain.execution_policy import ExecutionDenied
from shared.control_plane.execution_models import ExecutionLeaseTable
from shared.control_plane.execution_store import SqlAlchemyExecutionGovernanceStore
from shared.control_plane.models import (
    AgentRole,
    AgentRun,
    AgentRunStatus,
    Artifact,
    ArtifactType,
    CompanyContext,
    WorkItem,
    WorkItemStatus,
)
from shared.control_plane.outcome_models import OutcomeAcceptanceTable
from shared.control_plane.outcome_store import SqlAlchemyOutcomeStore
from shared.control_plane.run_evidence import hash_evidence
from shared.control_plane.store_factory import ControlPlaneStores
from shared.control_plane.tables import AgentRunTable, ArtifactTable, AuditEventTable, WorkItemTable
from shared.control_plane.work_item_operation_use_cases import close_work_item
from tests.control_plane.test_execution_governance import _postgres_schema_factory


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
async def test_malformed_stored_result_cannot_be_accepted(db_session: AsyncSession, payload) -> None:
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


def _versioned_output(adapter: str, **fields: object) -> dict:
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
@pytest.mark.parametrize("close", [False, True], ids=["review", "close"])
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
async def test_executor_envelope_without_evidence_cannot_be_accepted_or_closed(
    db_session: AsyncSession, adapter: str, close: bool, fields: dict
) -> None:
    work, run, artifact = await _seed_reviewable(
        db_session, output=_versioned_output(adapter, **fields)
    )
    stores = ControlPlaneStores(db_session)
    scope = {"company_id": work.company_id, "work_item_id": work.work_item_id}
    if close:
        # Seed the acceptance that could exist before this validation rule.
        previous = OutcomeAcceptanceTable(
            **scope,
            acceptance_id="acc_before_evidence_check",
            artifact_id=artifact.artifact_id,
            artifact_hash=artifact.content_hash,
            run_id=run.run_id,
            verdict="accepted",
            actor_id="reviewer",
            reason="The executor reported success.",
            created_at=datetime.now(UTC),
        )
        db_session.add(previous)
        work_row = await db_session.get(WorkItemTable, work.work_item_id)
        assert work_row is not None
        work_row.metadata_json = {
            **work_row.metadata_json,
            "acceptance_id": previous.acceptance_id,
            "accepted_artifact_id": artifact.artifact_id,
        }
        await db_session.flush()
        with pytest.raises(ExecutionDenied, match="recorded_run_is_not_business_output"):
            await close_work_item(
                stores.work_items, **scope, status=WorkItemStatus.COMPLETED, actor_id="reviewer"
            )
        assert work_row.status == WorkItemStatus.BLOCKED
        await stores.outcomes.review(
            **scope,
            artifact_id=artifact.artifact_id,
            actor_id="reviewer",
            verdict="rejected",
            reason="The claimed result contains no deliverable.",
        )
        assert "acceptance_id" not in work_row.metadata_json
        assert "accepted_artifact_id" not in work_row.metadata_json
    else:
        with pytest.raises(ExecutionDenied, match="recorded_run_is_not_business_output"):
            await stores.outcomes.review(
                **scope,
                artifact_id=artifact.artifact_id,
                actor_id="reviewer",
                verdict="accepted",
                reason="The executor reported success.",
            )
        assert await db_session.scalar(select(OutcomeAcceptanceTable.acceptance_id)) is None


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
    db_session: AsyncSession, output: dict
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
