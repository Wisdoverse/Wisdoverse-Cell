"""PostgreSQL acceptance for durable Dev QA callbacks."""

import asyncio
import os
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from agents.dev_agent.core.notifier import DevNotifier
from agents.dev_agent.db.database import DatabaseManager
from agents.dev_agent.models.dev import DevAgentEventOutbox, DevAgentTask, DevAgentWorkflowLog
from agents.dev_agent.service.agent import DevAgent
from shared.schemas.event import Event, EventTypes

DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not DATABASE_URL.startswith("postgresql"),
        reason="TEST_DATABASE_URL must provide disposable PostgreSQL",
    ),
]


@pytest_asyncio.fixture
async def dev_database():
    schema = f"dev_qa_delivery_test_{uuid4().hex}"
    database = DatabaseManager(database_url=DATABASE_URL)
    try:
        async with database.engine.begin() as connection:
            assert connection.dialect.server_version_info[0] >= 18
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        try:
            database.engine.update_execution_options(schema_translate_map={None: schema})
            await database.create_tables()
            yield database, schema
        finally:
            async with database.engine.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    finally:
        await database.close()


async def _seed_reviewing_task(database, retry_count=0):
    async with database.session() as session:
        session.add(
            DevAgentTask(
                id="qa-delivery-task",
                wp_id=42,
                status="reviewing",
                mr_iid=7,
                mr_url="https://gitlab.example.test/merge_requests/7",
                retry_count=retry_count,
            )
        )
        await session.flush()
        session.add(
            DevAgentWorkflowLog(
                id="qa-delivery-log",
                task_id="qa-delivery-task",
                workflow_json={"metadata": {"trace_id": "trace-qa-delivery"}},
            )
        )


def _agent(database, notifier, *, publisher=None):
    agent = DevAgent(bus=AsyncMock(), event_publisher=publisher)
    agent._db_manager = database
    agent._gitlab_client = AsyncMock()
    agent._notifier = notifier
    return agent


def _qa_result(gate="PASS"):
    return Event.create(
        event_type=EventTypes.QA_ACCEPTANCE_COMPLETED,
        source_agent="qa-agent",
        payload={"run_id": "qarun-qa-delivery", "mr_iid": 7, "summary": {"l0_gate": gate}},
    )


async def _read_state(database):
    async with database.async_session() as session:
        task = (await session.scalars(select(DevAgentTask))).one()
        outbox = list(await session.scalars(select(DevAgentEventOutbox)))
        return task.status, outbox


async def _wait_for_competing_reads(database, schema):
    async with asyncio.timeout(5), database.async_session() as observer:
        while True:
            waiting = await observer.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND wait_event_type = 'Lock' "
                    "AND query LIKE :query"
                ),
                {"query": f"%{schema}.dev_agent_tasks%"},
            )
            if waiting == 2:
                return
            await observer.rollback()
            await asyncio.sleep(0.01)


@pytest.mark.parametrize(
    ("gate", "expected_status", "event_type", "notification"),
    [
        ("PASS", "completed", EventTypes.DEV_TASK_COMPLETED, "notify_task_completed"),
        ("FAIL", "failed", EventTypes.DEV_TASK_FAILED, "notify_task_failed"),
    ],
)
async def test_postgres_competing_qa_callbacks_stage_one_terminal_event(
    dev_database, gate, expected_status, event_type, notification
):
    database, schema = dev_database
    await _seed_reviewing_task(database, retry_count=1)
    notifier = AsyncMock(spec=DevNotifier)
    selected_notification = getattr(notifier, notification)

    async def verify_notification_after_commit(*_):
        status, outbox = await _read_state(database)
        assert status == expected_status
        assert len(outbox) == 1 and outbox[0].status == "pending"

    selected_notification.side_effect = verify_notification_after_commit
    event = _qa_result(gate)
    async with database.async_session() as lock_holder:
        await lock_holder.execute(select(DevAgentTask).with_for_update())
        first = asyncio.create_task(_agent(database, notifier).handle_event(event))
        second = asyncio.create_task(_agent(database, notifier).handle_event(event))
        try:
            await _wait_for_competing_reads(database, schema)
        finally:
            await lock_holder.rollback()
            results = await asyncio.wait_for(asyncio.gather(first, second), timeout=5)

    assert results == [[], []]
    assert await _agent(database, notifier).handle_event(event) == []
    status, outbox = await _read_state(database)
    assert status == expected_status
    (row,) = outbox
    assert row.event_type == event_type
    assert row.trace_id == "trace-qa-delivery"
    assert row.status == "pending"
    selected_notification.assert_awaited_once()


async def test_postgres_outbox_insert_failure_rolls_back_qa_state_and_notification(dev_database):
    database, schema = dev_database
    await _seed_reviewing_task(database)
    event = _qa_result()
    notifier = AsyncMock(spec=DevNotifier)
    async with database.engine.begin() as connection:
        await connection.execute(
            text(
                f'ALTER TABLE "{schema}".dev_agent_event_outbox '
                "ADD CONSTRAINT qa_delivery_insert_failure CHECK (false)"
            )
        )

    with pytest.raises(IntegrityError, match="qa_delivery_insert_failure"):
        await _agent(database, notifier).handle_event(event)

    assert await _read_state(database) == ("reviewing", [])
    notifier.notify_task_completed.assert_not_awaited()

    async with database.engine.begin() as connection:
        await connection.execute(
            text(
                f'ALTER TABLE "{schema}".dev_agent_event_outbox '
                "DROP CONSTRAINT qa_delivery_insert_failure"
            )
        )
    assert await _agent(database, notifier).handle_event(event) == []
    status, outbox = await _read_state(database)
    assert status == "completed"
    assert len(outbox) == 1
    notifier.notify_task_completed.assert_awaited_once()


async def test_postgres_late_outbox_failure_cannot_reset_a_published_qa_event(dev_database):
    database, _ = dev_database
    await _seed_reviewing_task(database)
    notifier = AsyncMock(spec=DevNotifier)
    assert await _agent(database, notifier).handle_event(_qa_result()) == []
    old_attempt_started = asyncio.Event()
    allow_old_attempt_to_fail = asyncio.Event()

    async def fail_after_other_dispatcher(_event):
        old_attempt_started.set()
        await allow_old_attempt_to_fail.wait()
        return False

    slow_publisher = AsyncMock()
    slow_publisher.publish.side_effect = fail_after_other_dispatcher
    slow_agent = _agent(database, notifier, publisher=slow_publisher)
    old_attempt = asyncio.create_task(slow_agent.publish_pending_dev_events())
    try:
        await asyncio.wait_for(old_attempt_started.wait(), timeout=5)
        fast_publisher = AsyncMock()
        fast_publisher.publish.return_value = True
        fresh_agent = _agent(database, notifier, publisher=fast_publisher)
        assert await fresh_agent.publish_pending_dev_events() == {
            "total": 1, "published": 1, "failed": 0,
        }
    finally:
        allow_old_attempt_to_fail.set()
        assert await asyncio.wait_for(old_attempt, timeout=5) == {
            "total": 1, "published": 0, "failed": 1,
        }

    _, outbox = await _read_state(database)
    (row,) = outbox
    assert slow_publisher.publish.await_args.args[0].event_id == row.event_id
    assert fast_publisher.publish.await_args.args[0].event_id == row.event_id
    assert row.status == "published"
    assert row.attempts == 1
    assert row.published_at is not None
    assert row.last_error is None
    assert await fresh_agent.publish_pending_dev_events() == {
        "total": 0, "published": 0, "failed": 0,
    }
