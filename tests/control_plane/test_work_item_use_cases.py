"""Tests for control-plane work-item use cases."""

import asyncio
from contextlib import suppress

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from shared.control_plane.audit_event_store import SqlAlchemyControlPlaneAuditEventStore
from shared.control_plane.domain.work_item import InvalidWorkItemTransitionError
from shared.control_plane.models import WorkItem, WorkItemStatus
from shared.control_plane.work_item_operation_use_cases import block_work_item, reassign_work_item
from shared.control_plane.work_item_store import SqlAlchemyControlPlaneWorkItemStore
from shared.control_plane.work_item_use_cases import (
    create_work_item_with_audit,
    update_work_item_status_with_audit,
)
from shared.schemas.event import EventTypes
from tests.control_plane.test_execution_governance import (
    _postgres_schema_factory,
    _wait_for_transaction_lock,
)


@pytest.mark.asyncio
async def test_work_item_status_use_case_routes_through_aggregate(
    db_session: AsyncSession,
) -> None:
    store = SqlAlchemyControlPlaneWorkItemStore(db_session)
    work_item = await create_work_item_with_audit(
        store,
        WorkItem(
            company_id="cmp_work_item_use_case",
            title="Execute delivery task",
            status=WorkItemStatus.QUEUED,
        ),
        created_by="human:pm",
    )

    updated = await update_work_item_status_with_audit(
        store,
        company_id="cmp_work_item_use_case",
        work_item_id=work_item.work_item_id,
        status=WorkItemStatus.RUNNING,
        owner_agent_id="dev-agent",
        owner_user_id=None,
        actor_id="human:pm",
    )

    assert updated.status == WorkItemStatus.RUNNING.value
    assert updated.owner_agent_id == "dev-agent"
    audits = await SqlAlchemyControlPlaneAuditEventStore(db_session).list_audit_events(
        company_id="cmp_work_item_use_case",
        target_type="work_item",
        target_id=work_item.work_item_id,
    )
    updated_audit = next(event for event in audits if event.action == EventTypes.WORK_ITEM_UPDATED)
    assert updated_audit.detail["domain_event"] == "WorkItemStatusChanged"
    assert updated_audit.detail["from_status"] == WorkItemStatus.QUEUED.value
    assert updated_audit.detail["to_status"] == WorkItemStatus.RUNNING.value
    assert updated_audit.detail["owner_agent_id"] == "dev-agent"


@pytest.mark.asyncio
async def test_work_item_status_use_case_blocks_illegal_domain_transition(
    db_session: AsyncSession,
) -> None:
    store = SqlAlchemyControlPlaneWorkItemStore(db_session)
    work_item = await create_work_item_with_audit(
        store,
        WorkItem(
            company_id="cmp_work_item_use_case_invalid",
            title="Cancelled delivery task",
            status=WorkItemStatus.CANCELLED,
        ),
        created_by="human:pm",
    )

    with pytest.raises(InvalidWorkItemTransitionError):
        await update_work_item_status_with_audit(
            store,
            company_id="cmp_work_item_use_case_invalid",
            work_item_id=work_item.work_item_id,
            status=WorkItemStatus.RUNNING,
            owner_agent_id="dev-agent",
            owner_user_id=None,
            actor_id="human:pm",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["reassign", "block"])
async def test_postgres_work_item_command_preserves_concurrent_changes(command: str) -> None:
    company_id = "cmp_command_concurrency"
    async with _postgres_schema_factory("command_snapshot") as factory:
        async with factory.begin() as session:
            work = await create_work_item_with_audit(
                SqlAlchemyControlPlaneWorkItemStore(session),
                WorkItem(
                    company_id=company_id,
                    title="Coordinate delivery",
                    status=WorkItemStatus.BLOCKED,
                    owner_user_id="original-owner",
                ),
                created_by="operator",
            )
        scope = {"company_id": company_id, "work_item_id": work.work_item_id}
        async with factory() as writer, factory() as command_session:
            writer_pid = await writer.scalar(text("SELECT pg_backend_pid()"))
            command_pid = await command_session.scalar(text("SELECT pg_backend_pid()"))
            assert writer_pid is not None and command_pid is not None
            await SqlAlchemyControlPlaneWorkItemStore(writer).update_work_item_status(
                work.work_item_id, status="running", owner_user_id="concurrent-owner"
            )
            store = SqlAlchemyControlPlaneWorkItemStore(command_session)
            if command == "reassign":
                pending = reassign_work_item(
                    store,
                    **scope,
                    owner_agent_id="new-agent",
                    owner_user_id=None,
                    actor_id="operator",
                )
            else:
                pending = block_work_item(store, **scope, actor_id="operator", reason="Pause")
            task = asyncio.create_task(pending)
            try:
                await _wait_for_transaction_lock(writer, writer_pid, command_pid)
                await writer.commit()
                result = await asyncio.wait_for(task, timeout=10)
                await command_session.commit()
            finally:
                if not task.done():
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task

        async with factory() as session:
            store = SqlAlchemyControlPlaneWorkItemStore(session)
            persisted = await store.get_work_item(work.work_item_id)
            assert persisted is not None
            expected_status = "running" if command == "reassign" else "blocked"
            assert result.status == persisted.status == expected_status
            assert result.owner_user_id == persisted.owner_user_id == "concurrent-owner"
            if command == "reassign":
                assert result.owner_agent_id == persisted.owner_agent_id == "new-agent"
