"""Tests for the dedicated control-plane work-item store."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.control_plane.domain.execution_policy import ExecutionDenied
from shared.control_plane.domain.work_item import InvalidWorkItemTransitionError
from shared.control_plane.execution_models import ExecutionLeaseTable
from shared.control_plane.goal_store import SqlAlchemyControlPlaneGoalStore
from shared.control_plane.models import (
    AuditEvent,
    CompanyContext,
    Goal,
    GoalStatus,
    WorkItem,
    WorkItemPriority,
    WorkItemStatus,
)
from shared.control_plane.tables import AuditEventTable
from shared.control_plane.work_item_store import SqlAlchemyControlPlaneWorkItemStore


@pytest.mark.asyncio
async def test_work_item_store_owns_work_item_queries(
    db_session: AsyncSession,
) -> None:
    store = SqlAlchemyControlPlaneWorkItemStore(db_session)
    goal_store = SqlAlchemyControlPlaneGoalStore(db_session)
    company = await store.create_company(
        CompanyContext(company_id="cmp_work_item_store", name="Wisdoverse Cell")
    )
    goal = await goal_store.create_goal(
        Goal(
            company_id=company.company_id,
            title="Make SPEC executable",
            status=GoalStatus.ACTIVE,
        )
    )
    dependency = await store.create_work_item(
        WorkItem(
            company_id=company.company_id,
            goal_id=goal.goal_id,
            title="Define control-plane goal boundary",
            status=WorkItemStatus.COMPLETED,
            priority=WorkItemPriority.HIGH,
            owner_agent_id="pjm-agent",
            external_ref="spec-work-001",
        )
    )
    work_item = await store.create_work_item(
        WorkItem(
            company_id=company.company_id,
            goal_id=goal.goal_id,
            title="Extract work-item persistence",
            description="Move WorkItem SQL out of the repository facade",
            status=WorkItemStatus.READY,
            priority=WorkItemPriority.HIGH,
            owner_user_id="human:architect",
            external_ref="spec-work-002",
            dependencies=[dependency.work_item_id],
        )
    )

    rows = await store.list_work_items(
        company_id=company.company_id,
        status=WorkItemStatus.READY.value,
        priority=WorkItemPriority.HIGH.value,
        goal_id=goal.goal_id,
        owner_user_id="human:architect",
        search="persistence",
    )
    updated = await store.update_work_item_status(
        work_item.work_item_id,
        status=WorkItemStatus.RUNNING.value,
        owner_agent_id="dev-agent",
    )

    assert [row.work_item_id for row in rows] == [work_item.work_item_id]
    assert work_item.dependencies == [dependency.work_item_id]
    assert updated is not None
    assert updated.status == WorkItemStatus.RUNNING.value
    assert updated.owner_agent_id == "dev-agent"
    assert updated.owner_user_id == "human:architect"


@pytest.mark.asyncio
async def test_work_item_store_records_idempotent_audit_events(
    db_session: AsyncSession,
) -> None:
    store = SqlAlchemyControlPlaneWorkItemStore(db_session)
    company = await store.create_company(
        CompanyContext(company_id="cmp_work_item_store_audit", name="Wisdoverse Cell")
    )
    event = AuditEvent(
        company_id=company.company_id,
        action="work_item.created",
        target_type="work_item",
        target_id="work_001",
        work_item_id="work_001",
        idempotency_key="work_001:created",
        detail={"source": "work-item-store"},
    )

    first = await store.append_audit_event(event)
    second = await store.append_audit_event(event)
    result = await db_session.execute(
        select(AuditEventTable).where(
            AuditEventTable.company_id == company.company_id,
            AuditEventTable.idempotency_key == "work_001:created",
        )
    )

    assert first.audit_event_id == second.audit_event_id
    assert len(list(result.scalars().all())) == 1


@pytest.mark.asyncio
async def test_work_item_store_requires_accepted_evidence_before_completion(
    db_session: AsyncSession,
) -> None:
    store = SqlAlchemyControlPlaneWorkItemStore(db_session)
    company = await store.create_company(
        CompanyContext(company_id="cmp_work_item_unreviewed_close", name="Wisdoverse Cell")
    )
    work_item = await store.create_work_item(
        WorkItem(company_id=company.company_id, title="Unreviewed output")
    )

    with pytest.raises(ExecutionDenied, match="accepted_artifact_required"):
        await store.update_work_item_status(
            work_item.work_item_id,
            status=WorkItemStatus.COMPLETED.value,
        )

    unchanged = await store.get_work_item(work_item.work_item_id)
    assert unchanged is not None
    assert unchanged.status == WorkItemStatus.QUEUED.value


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("active_state", "settled_state"),
    [("running", "succeeded"), ("recovery_required", "failed")],
)
async def test_work_item_status_preserves_lease_scope_and_error_order(
    db_session: AsyncSession, active_state: str, settled_state: str
) -> None:
    store = SqlAlchemyControlPlaneWorkItemStore(db_session)
    company = await store.create_company(CompanyContext(name="Work company"))
    other_company = await store.create_company(CompanyContext(name="Other company"))
    work = await store.create_work_item(
        WorkItem(
            company_id=company.company_id,
            title="Work with a lease",
            status=WorkItemStatus.RUNNING,
            owner_agent_id="original-owner",
            metadata={"acceptance_id": "current-receipt"},
        )
    )
    other_work = await store.create_work_item(
        WorkItem(company_id=company.company_id, title="Other work")
    )
    now = datetime.now(UTC)

    def add_lease(label: str, company_id: str, work_item_id: str) -> ExecutionLeaseTable:
        lease = ExecutionLeaseTable(
            execution_id=f"execution-{label}",
            company_id=company_id,
            resource_id=f"work:{work_item_id}",
            intent_hash=f"intent-{label}",
            run_id=f"run-{label}",
            owner_id="lease-owner",
            state=active_state,
            expires_at=now + timedelta(minutes=1),
            created_at=now,
        )
        db_session.add(lease)
        return lease

    target_lease = add_lease("target", company.company_id, work.work_item_id)
    add_lease("other-work", company.company_id, other_work.work_item_id)
    add_lease("other-company", other_company.company_id, work.work_item_id)
    await db_session.flush()

    original = await store.get_work_item(work.work_item_id)
    assert original is not None
    new_owners = {"owner_agent_id": "next-owner", "owner_user_id": None}
    out_of_scope = await store.change_work_item_status(
        other_company.company_id, work.work_item_id, status=None, **new_owners
    )
    assert out_of_scope is None
    with pytest.raises(ExecutionDenied, match="acceptance_changed"):
        await store.change_work_item_status(
            company.company_id,
            work.work_item_id,
            status=WorkItemStatus.READY,
            expected_acceptance_id="stale-receipt",
            **new_owners,
        )
    with pytest.raises(InvalidWorkItemTransitionError):
        await store.change_work_item_status(
            company.company_id, work.work_item_id, status=WorkItemStatus.READY, **new_owners
        )
    for status in (None, WorkItemStatus.BLOCKED):
        with pytest.raises(ExecutionDenied, match="execution_control_or_recovery_required"):
            await store.change_work_item_status(
                company.company_id, work.work_item_id, status=status, **new_owners
            )
    with pytest.raises(ExecutionDenied, match="execution_control_or_recovery_required"):
        await store.update_work_item_status(
            work.work_item_id, status=WorkItemStatus.READY.value, **new_owners
        )
    assert await store.get_work_item(work.work_item_id) == original

    target_lease.state = settled_state
    await db_session.flush()

    with pytest.raises(InvalidWorkItemTransitionError):
        await store.update_work_item_status(
            work.work_item_id, status=WorkItemStatus.READY.value, **new_owners
        )
    reassigned = await store.change_work_item_status(
        company.company_id, work.work_item_id, status=None, **new_owners
    )
    assert reassigned is not None
    reassigned_work, _ = reassigned
    assert reassigned_work.status == WorkItemStatus.RUNNING.value
    assert reassigned_work.owner_agent_id == "next-owner"

    updated = await store.update_work_item_status(
        work.work_item_id, status=WorkItemStatus.BLOCKED.value
    )
    assert updated is not None
    assert updated.status == WorkItemStatus.BLOCKED.value
    assert updated.owner_agent_id == "next-owner"
