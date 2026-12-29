"""Tests for control-plane work-item use cases."""

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from shared.config import settings
from shared.control_plane.api import create_control_plane_router
from shared.control_plane.audit_event_store import SqlAlchemyControlPlaneAuditEventStore
from shared.control_plane.domain.execution_policy import ExecutionDenied
from shared.control_plane.domain.work_item import (
    InvalidWorkItemTransitionError,
    WorkItemStatusChanged,
)
from shared.control_plane.domain.work_item import WorkItem as WorkItemAggregate
from shared.control_plane.execution_models import ExecutionLeaseTable
from shared.control_plane.models import WorkItem, WorkItemStatus
from shared.control_plane.tables import (
    AuditEventTable,
    CompanyContextTable,
    ControlPlaneEventOutboxTable,
    WorkItemTable,
)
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
    row = select(WorkItemTable.__table__).where(WorkItemTable.work_item_id == work.work_item_id)
    audits = select(AuditEventTable.__table__).order_by(
        AuditEventTable.created_at, AuditEventTable.audit_event_id
    )
    outbox = select(ControlPlaneEventOutboxTable.__table__).order_by(
        ControlPlaneEventOutboxTable.created_at, ControlPlaneEventOutboxTable.event_id
    )
    return (
        (await session.execute(row)).mappings().one_or_none(),
        (await session.execute(audits)).mappings().all(),
        (await session.execute(outbox)).mappings().all(),
    )


def _assert_work_record(actual, expected: WorkItem) -> None:
    assert dict(actual) | {"updated_at": expected.updated_at} == expected.model_dump()


def _assert_append(before, after, work, actor, action, detail, *, expect_event=False):
    _, prior_audits, prior_outbox = before
    _, audits, outbox = after
    assert len(audits) == len(prior_audits) + 1
    assert audits[:-1] == prior_audits
    audit = audits[-1]
    payload = {
        "audit_event_id": audit.audit_event_id,
        "company_id": work.company_id,
        "target_type": "work_item",
        "target_id": work.work_item_id,
        "work_item_id": work.work_item_id,
        "actor_type": "user",
        "actor_id": actor,
        "detail": detail,
    }
    assert dict(audit) == {
        **payload,
        "action": action,
        "created_at": audit.created_at,
        "trace_id": None,
        "run_id": None,
        "idempotency_key": None,
    }
    if expect_event:
        assert len(outbox) == len(prior_outbox) + 1
        assert outbox[:-1] == prior_outbox
        event = outbox[-1]
        assert dict(event) == {
            "event_id": event.event_id,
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
            "payload": {**payload, "domain_event": "WorkItemStatusChanged"},
        }
    else:
        assert outbox == prior_outbox


def _assert_update(before, after, prior, expected, actor, **command):
    _assert_work_record(after[0], expected)
    detail = {
        "status": expected.status,
        "owner_agent_id": expected.owner_agent_id,
        "owner_user_id": expected.owner_user_id,
        **command,
    }
    transitioned = prior.status != expected.status
    if transitioned:
        detail.update(
            company_id=expected.company_id,
            work_item_id=expected.work_item_id,
            domain_event="WorkItemStatusChanged",
            from_status=prior.status,
            to_status=expected.status,
        )
    _assert_append(
        before, after, expected, actor, "work_item.updated", detail, expect_event=transitioned
    )


async def _create_work(session, work):
    before = await _snapshot(session, work)
    await create_work_item_with_audit(
        SqlAlchemyControlPlaneWorkItemStore(session), work, created_by="operator"
    )
    await session.commit()
    created = await _snapshot(session, work)
    fields = {"work_item_id", "status", "priority", "goal_id", "owner_agent_id", "owner_user_id"}
    detail = work.model_dump(include=fields)
    _assert_append(before, created, work, "operator", "work_item.created", detail)
    return created


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("initial_status", "target_status"),
    [
        (WorkItemStatus.QUEUED, WorkItemStatus.RUNNING),
        (WorkItemStatus.RUNNING, WorkItemStatus.BLOCKED),
        (WorkItemStatus.BLOCKED, WorkItemStatus.AWAITING_APPROVAL),
        (WorkItemStatus.RUNNING, WorkItemStatus.RUNNING),
    ],
)
async def test_work_item_status_use_case_drains_events_before_audit(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    initial_status: WorkItemStatus,
    target_status: WorkItemStatus,
) -> None:
    store = SqlAlchemyControlPlaneWorkItemStore(db_session)
    original = WorkItem(
        company_id="cmp_command", title="Execute delivery task", status=initial_status
    )
    before = await _create_work(db_session, original)
    original = WorkItem.model_validate(dict(before[0]))
    expected_events = []
    if initial_status != target_status:
        expected_events.append(
            WorkItemStatusChanged(
                work_item_id=original.work_item_id,
                company_id=original.company_id,
                from_status=initial_status,
                to_status=target_status,
            )
        )

    handoff = None
    drains = []
    change_status = store.change_work_item_status
    pull_events = WorkItemAggregate.pull_events
    append_audit = store.append_audit_event

    async def record_handoff(*args, **kwargs):
        nonlocal handoff
        result = await change_status(*args, **kwargs)
        assert result is not None
        _, handoff = result
        assert isinstance(handoff, WorkItemAggregate)
        return result

    def record_drain(aggregate):
        assert aggregate is handoff
        events = pull_events(aggregate)
        drains.append(events)
        return events

    async def check_drain_before_audit(event):
        assert drains == [expected_events]
        return await append_audit(event)

    monkeypatch.setattr(store, "change_work_item_status", record_handoff)
    monkeypatch.setattr(WorkItemAggregate, "pull_events", record_drain)
    monkeypatch.setattr(store, "append_audit_event", check_drain_before_audit)

    updated = await update_work_item_status_with_audit(
        store,
        company_id=original.company_id,
        work_item_id=original.work_item_id,
        status=target_status,
        owner_agent_id="dev-agent",
        owner_user_id=None,
        actor_id="operator",
    )
    await db_session.commit()

    expected = original.model_copy(update={"status": target_status, "owner_agent_id": "dev-agent"})
    assert drains == [expected_events]
    assert handoff is not None
    assert pull_events(handoff) == []
    snapshot = await _snapshot(db_session, original)
    _assert_work_record(updated.model_dump(), expected)
    assert dict(snapshot[0]) == updated.model_dump() | {
        "updated_at": updated.updated_at.replace(tzinfo=None)
    }
    _assert_update(before, snapshot, original, expected, "operator")


@pytest.mark.asyncio
async def test_work_item_status_use_case_blocks_illegal_domain_transition(
    db_session: AsyncSession,
) -> None:
    store = SqlAlchemyControlPlaneWorkItemStore(db_session)
    original = WorkItem(
        company_id="cmp_command",
        title="Cancelled delivery task",
        status=WorkItemStatus.CANCELLED,
        owner_user_id="original-owner",
        metadata={"retained": ["context"]},
    )
    before = await _create_work(db_session, original)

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


@pytest.mark.asyncio
async def test_postgres_work_item_status_reads_lease_after_company_lock() -> None:
    async with _postgres_schema_factory(
        "lease_snapshot", isolation_level="READ COMMITTED"
    ) as factory:
        for initial_state, next_state in (
            (None, "running"),
            ("running", "succeeded"),
            ("recovery_required", "failed"),
        ):
            for writer_commits in (True, False):
                try:
                    await _exercise_lease_snapshot(
                        factory, initial_state, next_state, writer_commits
                    )
                except Exception as error:
                    error.add_note(f"{initial_state=}, {next_state=}, {writer_commits=}")
                    raise


async def _exercise_lease_snapshot(factory, initial_state, next_state, writer_commits):
    work = WorkItem(
        company_id="cmp_lease_snapshot", title="Delivery task", status=WorkItemStatus.RUNNING
    )
    expected = work.model_copy(update={"status": "blocked", "owner_agent_id": "next-owner"})
    committed_state = next_state if writer_commits else initial_state
    denied = committed_state in {"running", "recovery_required"}
    lease = ExecutionLeaseTable(
        execution_id=work.work_item_id,
        company_id=work.company_id,
        resource_id=f"work:{work.work_item_id}",
        intent_hash="delivery-intent",
        run_id=work.work_item_id,
        owner_id="lease-owner",
        state=initial_state or next_state,
        created_at=work.created_at,
        expires_at=work.created_at + timedelta(minutes=1),
    )
    async with factory() as writer, factory() as editor:
        before = await _create_work(writer, work)
        if initial_state is not None:
            writer.add(lease)
            await writer.commit()

        writer_pid = await writer.scalar(text("SELECT pg_backend_pid()"))
        editor_pid = await editor.scalar(text("SELECT pg_backend_pid()"))
        company = await writer.get(
            CompanyContextTable, work.company_id, with_for_update={"key_share": True}
        )
        assert company is not None
        pending = asyncio.create_task(
            update_work_item_status_with_audit(
                SqlAlchemyControlPlaneWorkItemStore(editor),
                company_id=work.company_id,
                work_item_id=work.work_item_id,
                status=WorkItemStatus.BLOCKED,
                owner_agent_id="next-owner",
                owner_user_id=None,
                actor_id="operator",
            )
        )
        try:
            await _wait_for_transaction_lock(writer, writer_pid, editor_pid)
            # Start the lease write after the editor's locking statement acquires its snapshot.
            if initial_state is None:
                writer.add(lease)
            else:
                lease.state = next_state
            await writer.flush()
            if writer_commits:
                await writer.commit()
            else:
                await writer.rollback()

            if denied:
                with pytest.raises(
                    ExecutionDenied, match="execution_control_or_recovery_required"
                ) as failure:
                    await asyncio.wait_for(pending, timeout=10)
                assert failure.value.status_code == 409
                assert await _snapshot(editor, work) == before
                await editor.rollback()
            else:
                updated = await asyncio.wait_for(pending, timeout=10)
                _assert_work_record(updated.model_dump(), expected)
                await editor.commit()
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    async with factory() as reader:
        state = await reader.scalar(
            select(ExecutionLeaseTable.state).where(
                ExecutionLeaseTable.execution_id == work.work_item_id
            )
        )
        assert state == committed_state
        after = await _snapshot(reader, work)
        if denied:
            assert after == before
        else:
            _assert_update(before, after, work, expected, "operator")


@pytest.mark.asyncio
@pytest.mark.parametrize("writer_commits", [True, False], ids=["writer-commit", "writer-rollback"])
async def test_postgres_work_item_command_preserves_concurrent_changes(
    writer_commits: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "app_env", "test")
    monkeypatch.setattr(settings, "control_plane_operators_json", "")
    monkeypatch.setattr(settings, "control_plane_company_id", "cmp_command")
    commands = [
        ("status", {"status": "awaiting_approval"}, "awaiting_approval"),
        ("reassign", {"owner_agent_id": "new-agent", "reason": "Reassign"}, None),
        ("block", {"reason": "Pause"}, "blocked"),
        ("close", {"status": "cancelled", "reason": "Cancel"}, "cancelled"),
    ]
    failures = (None, "audit", "commit") if writer_commits else ("audit", "commit")
    async with _postgres_schema_factory("command_snapshot") as factory:
        for operation, body, target in commands:
            for fail_at in failures:
                try:
                    await _exercise_command(
                        factory, monkeypatch, writer_commits, operation, body, target, fail_at
                    )
                except Exception as error:
                    error.add_note(f"{operation=}, {fail_at=}")
                    raise


async def _exercise_command(factory, monkeypatch, writer_commits, operation, body, target, fail_at):
    original = WorkItem(
        company_id="cmp_command",
        title="Coordinate delivery",
        description="Keep the delivery context.",
        status=WorkItemStatus.BLOCKED,
        owner_agent_id="original-agent",
        owner_user_id="original-owner",
        metadata={"retained": ["context"]},
    )
    async with factory() as writer:
        initial = await _create_work(writer, original)
        store = SqlAlchemyControlPlaneWorkItemStore(writer)
        writer_pid = await writer.scalar(text("SELECT pg_backend_pid()"))
        await update_work_item_status_with_audit(
            store,
            company_id=original.company_id,
            work_item_id=original.work_item_id,
            status=WorkItemStatus.RUNNING,
            owner_agent_id=None,
            owner_user_id="concurrent-owner",
            actor_id="writer",
        )
        written = original.model_copy(
            update={"status": "running", "owner_user_id": "concurrent-owner"}
        )
        writer_snapshot = await _snapshot(writer, original)
        _assert_update(initial, writer_snapshot, original, written, "writer")
        baseline, prior = (writer_snapshot, written) if writer_commits else (initial, original)
        expected = prior.model_copy(
            update={
                "status": target or prior.status,
                "owner_agent_id": body.get("owner_agent_id", prior.owner_agent_id),
            }
        )
        command = {"command": operation, "reason": body["reason"]} if "reason" in body else {}
        command_pid = asyncio.get_running_loop().create_future()

        async def assert_update(session):
            snapshot = await _snapshot(session, original)
            _assert_update(
                baseline,
                snapshot,
                prior,
                expected,
                "development:board",
                **command,
            )
            return snapshot

        @asynccontextmanager
        async def provider():
            with monkeypatch.context() as inject:
                async with factory() as session:
                    if command_pid.done():
                        yield session
                        return
                    # Keep a strong reference across the request so the identity map retains it.
                    preloaded = await session.get(WorkItemTable, original.work_item_id)
                    assert preloaded is not None
                    assert preloaded.status == original.status
                    assert preloaded.owner_user_id == original.owner_user_id
                    if fail_at == "audit":
                        append = SqlAlchemyControlPlaneAuditEventStore.append_audit_event

                        async def append_then_fail(store, event):
                            await append(store, event)
                            with session.no_autoflush:
                                await assert_update(session)
                            await session.execute(text("SELECT 1 / 0"))

                        inject.setattr(
                            SqlAlchemyControlPlaneAuditEventStore,
                            "append_audit_event",
                            append_then_fail,
                        )
                    elif fail_at == "commit":
                        commit = session.commit

                        async def check_and_commit():
                            await assert_update(session)
                            # The foreign key fails only when PostgreSQL commits the request.
                            await session.execute(
                                text(
                                    "CREATE TEMP TABLE command_failure (id integer PRIMARY KEY, "
                                    "parent_id integer REFERENCES command_failure(id) "
                                    "DEFERRABLE INITIALLY DEFERRED) ON COMMIT DROP"
                                )
                            )
                            await session.execute(text("INSERT INTO command_failure VALUES (1, 2)"))
                            await commit()

                        inject.setattr(session, "commit", check_and_commit)
                    command_pid.set_result(await session.scalar(text("SELECT pg_backend_pid()")))
                    try:
                        yield session
                    finally:
                        assert not session.in_transaction()

        app = FastAPI()
        app.include_router(create_control_plane_router(session_provider=provider))
        path = f"/api/v1/control-plane/work-items/{original.work_item_id}/{operation}"
        method = "PATCH" if operation == "status" else "POST"
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            pending = asyncio.create_task(client.request(method, path, json=body))
            try:
                await asyncio.wait(
                    (command_pid, pending), timeout=10, return_when=asyncio.FIRST_COMPLETED
                )
                assert not pending.done(), f"Command finished before waiting: {pending.result()}"
                assert command_pid.done(), "Command did not open a PostgreSQL session"
                await _wait_for_transaction_lock(writer, writer_pid, command_pid.result())
                if writer_commits:
                    await writer.commit()
                else:
                    await writer.rollback()
                if fail_at is None:
                    response = await asyncio.wait_for(pending, timeout=10)
                else:
                    with pytest.raises(DBAPIError) as failed:
                        await asyncio.wait_for(pending, timeout=10)
                    assert failed.value.orig.sqlstate == (
                        "22012" if fail_at == "audit" else "23503"
                    )
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)

            if fail_at is not None:
                async with factory() as session:
                    assert await _snapshot(session, original) == baseline
                response = await client.request(method, path, json=body)

            assert response.status_code == 200
            async with factory() as session:
                persisted = await assert_update(session)
            assert WorkItem.model_validate(response.json()).model_dump() == persisted[0]

            if operation == "close":
                replay = await client.request(method, path, json=body)
                assert replay.status_code == 200
                assert replay.json() == response.json()
                async with factory() as session:
                    assert await _snapshot(session, original) == persisted
