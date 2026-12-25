"""Tests for control-plane work-item use cases."""

import asyncio
from contextlib import asynccontextmanager, suppress

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from shared.config import settings
from shared.control_plane.api import create_control_plane_router
from shared.control_plane.domain.work_item import InvalidWorkItemTransitionError
from shared.control_plane.models import WorkItem, WorkItemStatus
from shared.control_plane.tables import AuditEventTable, ControlPlaneEventOutboxTable, WorkItemTable
from shared.control_plane.work_item_store import SqlAlchemyControlPlaneWorkItemStore
from shared.control_plane.work_item_use_cases import (
    create_work_item_with_audit,
    update_work_item_status_with_audit,
)
from tests.control_plane.test_execution_governance import (
    _postgres_schema_factory,
    _wait_for_transaction_lock,
)


async def _snapshot(session: AsyncSession, work: WorkItem):
    row = (
        (
            await session.execute(
                select(WorkItemTable.__table__).where(
                    WorkItemTable.work_item_id == work.work_item_id
                )
            )
        )
        .mappings()
        .one()
    )
    audits = (
        (
            await session.execute(
                select(AuditEventTable.__table__).order_by(
                    AuditEventTable.created_at, AuditEventTable.audit_event_id
                )
            )
        )
        .mappings()
        .all()
    )
    outbox = (
        (
            await session.execute(
                select(ControlPlaneEventOutboxTable.__table__).order_by(
                    ControlPlaneEventOutboxTable.created_at, ControlPlaneEventOutboxTable.event_id
                )
            )
        )
        .mappings()
        .all()
    )
    return row, audits, outbox


def _assert_work_record(actual, expected: WorkItem) -> None:
    assert dict(actual) | {"updated_at": expected.updated_at} == expected.model_dump()


def _status_detail(before: WorkItem, after: WorkItem, **command_detail):
    detail = {
        "status": after.status,
        "owner_agent_id": after.owner_agent_id,
        "owner_user_id": after.owner_user_id,
        **command_detail,
    }
    if before.status != after.status:
        detail.update(
            company_id=after.company_id,
            work_item_id=after.work_item_id,
            domain_event="WorkItemStatusChanged",
            from_status=before.status,
            to_status=after.status,
        )
    return detail


def _assert_ledger(snapshot, original, updates, *, audit_only=False):
    _, audits, outbox = snapshot
    expected_audits = [
        (
            "work_item.created",
            "operator",
            {
                "work_item_id": original.work_item_id,
                "status": original.status,
                "priority": original.priority,
                "goal_id": original.goal_id,
                "owner_agent_id": original.owner_agent_id,
                "owner_user_id": original.owner_user_id,
            },
        )
    ]
    expected_audits.extend(("work_item.updated", actor, detail) for actor, detail in updates)
    assert len(audits) == len(expected_audits)
    expected_events = []
    for audit, (action, actor, detail) in zip(audits, expected_audits, strict=True):
        target = {
            "company_id": original.company_id,
            "target_type": "work_item",
            "target_id": original.work_item_id,
            "work_item_id": original.work_item_id,
            "actor_type": "user",
            "actor_id": actor,
            "detail": detail,
        }
        assert dict(audit) == {
            **target,
            "action": action,
            "audit_event_id": audit.audit_event_id,
            "created_at": audit.created_at,
            "trace_id": None,
            "run_id": None,
            "idempotency_key": None,
        }
        if "domain_event" in detail and not (audit_only and audit is audits[-1]):
            expected_events.append(
                {
                    "event_type": action,
                    "source_agent": "control-plane",
                    "schema_version": "1.0",
                    "status": "pending",
                    "attempts": 0,
                    "retry_count": 0,
                    "trace_id": None,
                    "published_at": None,
                    "last_error": None,
                    "created_at": audit.created_at,
                    "correlation_id": audit.audit_event_id,
                    "payload": {
                        **target,
                        "audit_event_id": audit.audit_event_id,
                        "domain_event": "WorkItemStatusChanged",
                    },
                }
            )
    assert [
        {key: value for key, value in event.items() if key != "event_id"} for event in outbox
    ] == (expected_events)


@pytest.mark.asyncio
async def test_work_item_status_use_case_routes_through_aggregate(
    db_session: AsyncSession,
) -> None:
    store = SqlAlchemyControlPlaneWorkItemStore(db_session)
    original = await create_work_item_with_audit(
        store,
        WorkItem(
            company_id="cmp_command", title="Execute delivery task", status=WorkItemStatus.QUEUED
        ),
        created_by="operator",
    )
    await db_session.commit()
    original = await store.get_work_item(original.work_item_id)
    assert original is not None
    expected = original.model_copy(update={"status": "running", "owner_agent_id": "dev-agent"})

    updated = await update_work_item_status_with_audit(
        store,
        company_id=original.company_id,
        work_item_id=original.work_item_id,
        status=WorkItemStatus.RUNNING,
        owner_agent_id="dev-agent",
        owner_user_id=None,
        actor_id="operator",
    )
    await db_session.commit()

    snapshot = await _snapshot(db_session, original)
    _assert_work_record(updated.model_dump(), expected)
    assert dict(snapshot[0]) == updated.model_dump() | {
        "updated_at": updated.updated_at.replace(tzinfo=None)
    }
    _assert_ledger(snapshot, original, [("operator", _status_detail(original, expected))])


@pytest.mark.asyncio
async def test_work_item_status_use_case_blocks_illegal_domain_transition(
    db_session: AsyncSession,
) -> None:
    store = SqlAlchemyControlPlaneWorkItemStore(db_session)
    original = await create_work_item_with_audit(
        store,
        WorkItem(
            company_id="cmp_command",
            title="Cancelled delivery task",
            status=WorkItemStatus.CANCELLED,
            owner_user_id="original-owner",
            metadata={"retained": ["context"]},
        ),
        created_by="operator",
    )
    await db_session.commit()
    before = await _snapshot(db_session, original)

    with pytest.raises(InvalidWorkItemTransitionError):
        await update_work_item_status_with_audit(
            store,
            company_id=original.company_id,
            work_item_id=original.work_item_id,
            status=WorkItemStatus.RUNNING,
            owner_agent_id="dev-agent",
            owner_user_id=None,
            actor_id="operator",
        )

    assert await _snapshot(db_session, original) == before
    await db_session.rollback()
    assert await _snapshot(db_session, original) == before
    _assert_ledger(before, original, [])


@pytest.mark.asyncio
@pytest.mark.parametrize("writer_commits", [True, False], ids=["writer-commit", "writer-rollback"])
async def test_postgres_work_item_command_preserves_concurrent_changes(
    writer_commits: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "app_env", "test")
    monkeypatch.setattr(settings, "control_plane_operators_json", "")
    monkeypatch.setattr(settings, "control_plane_company_id", "cmp_command")
    for operation, method, body, target_status in [
        ("status", "PATCH", {"status": "awaiting_approval"}, "awaiting_approval"),
        ("reassign", "POST", {"owner_agent_id": "new-agent", "reason": "Reassign"}, None),
        ("block", "POST", {"reason": "Pause"}, "blocked"),
        ("close", "POST", {"status": "cancelled", "reason": "Cancel"}, "cancelled"),
    ]:
        for fail_at in ("audit", "commit"):
            await _exercise_command(
                monkeypatch,
                operation,
                method,
                body,
                target_status,
                fail_at,
                writer_commits,
            )


async def _exercise_command(
    monkeypatch,
    operation,
    method,
    body,
    target_status,
    fail_at,
    writer_commits,
) -> None:
    async with _postgres_schema_factory("command_snapshot") as factory, factory() as writer:
        async with factory.begin() as session:
            original = await create_work_item_with_audit(
                SqlAlchemyControlPlaneWorkItemStore(session),
                WorkItem(
                    company_id="cmp_command",
                    title="Coordinate delivery",
                    description="Keep the delivery context.",
                    status=WorkItemStatus.BLOCKED,
                    owner_agent_id="original-agent",
                    owner_user_id="original-owner",
                    metadata={"retained": ["context"]},
                ),
                created_by="operator",
            )
        original_snapshot = await _snapshot(writer, original)
        writer_pid = await writer.scalar(text("SELECT pg_backend_pid()"))
        await update_work_item_status_with_audit(
            SqlAlchemyControlPlaneWorkItemStore(writer),
            company_id=original.company_id,
            work_item_id=original.work_item_id,
            status=WorkItemStatus.RUNNING,
            owner_agent_id=None,
            owner_user_id="concurrent-owner",
            actor_id="writer",
        )
        expected_writer = original.model_copy(
            update={"status": "running", "owner_user_id": "concurrent-owner"}
        )
        writer_snapshot = await _snapshot(writer, original)
        _assert_work_record(writer_snapshot[0], expected_writer)
        writer_updates = [("writer", _status_detail(original, expected_writer))]
        _assert_ledger(writer_snapshot, original, writer_updates)
        baseline = writer_snapshot if writer_commits else original_snapshot
        prior = expected_writer if writer_commits else original
        expected = prior.model_copy(
            update={
                "status": target_status or prior.status,
                "owner_agent_id": body.get("owner_agent_id", prior.owner_agent_id),
            }
        )
        command_detail = (
            {} if operation == "status" else {"command": operation, "reason": body["reason"]}
        )
        updates = (writer_updates if writer_commits else []) + [
            ("development:board", _status_detail(prior, expected, **command_detail))
        ]
        command_pid = asyncio.get_running_loop().create_future()

        @asynccontextmanager
        async def provider():
            async with factory() as session:
                if command_pid.done():
                    yield session
                    return

                if fail_at == "commit":
                    # The foreign key fails only when PostgreSQL commits the request.
                    await session.execute(
                        text(
                            "CREATE TEMP TABLE command_failure (id integer PRIMARY KEY, "
                            "parent_id integer REFERENCES command_failure(id) "
                            "DEFERRABLE INITIALLY DEFERRED) ON COMMIT DROP"
                        )
                    )
                    await session.execute(text("INSERT INTO command_failure VALUES (1, 2)"))

                flush, commit = session.flush, session.commit

                async def assert_staged(*, audit_only: bool):
                    staged = await _snapshot(session, original)
                    _assert_work_record(staged[0], expected)
                    _assert_ledger(staged, original, updates, audit_only=audit_only)

                async def flush_then_fail(objects=None):
                    appends_audit = any(isinstance(row, AuditEventTable) for row in session.new)
                    await flush(objects)
                    if appends_audit:
                        await assert_staged(audit_only=True)
                        await session.execute(text("SELECT 1 / 0"))

                async def check_and_commit():
                    await assert_staged(audit_only=False)
                    await commit()

                with monkeypatch.context() as inject:
                    if fail_at == "audit":
                        inject.setattr(session, "flush", flush_then_fail)
                    else:
                        inject.setattr(session, "commit", check_and_commit)
                    command_pid.set_result(await session.scalar(text("SELECT pg_backend_pid()")))
                    try:
                        yield session
                    finally:
                        assert not session.in_transaction()

        app = FastAPI()
        app.include_router(create_control_plane_router(session_provider=provider))
        path = f"/api/v1/control-plane/work-items/{original.work_item_id}/{operation}"
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            pending = asyncio.create_task(client.request(method, path, json=body))
            try:
                blocked_pid = await asyncio.wait_for(command_pid, timeout=10)
                await _wait_for_transaction_lock(writer, writer_pid, blocked_pid)
                if writer_commits:
                    await writer.commit()
                else:
                    await writer.rollback()
                with pytest.raises(DBAPIError) as failed:
                    await asyncio.wait_for(pending, timeout=10)
                assert failed.value.orig.sqlstate == ("22012" if fail_at == "audit" else "23503")
            finally:
                if not pending.done():
                    pending.cancel()
                    with suppress(asyncio.CancelledError):
                        await pending

            async with factory() as session:
                rolled_back = await _snapshot(session, original)
            assert rolled_back == baseline, (operation, fail_at)

            retried = await client.request(method, path, json=body)
            assert retried.status_code == 200
            async with factory() as session:
                persisted = await _snapshot(session, original)
            assert WorkItem.model_validate(retried.json()).model_dump() == dict(persisted[0])
            _assert_work_record(persisted[0], expected)
            _assert_ledger(persisted, original, updates)

            if operation == "close":
                replayed = await client.request(method, path, json=body)
                assert replayed.status_code == 200
                assert replayed.json() == retried.json()
                async with factory() as session:
                    assert await _snapshot(session, original) == persisted
