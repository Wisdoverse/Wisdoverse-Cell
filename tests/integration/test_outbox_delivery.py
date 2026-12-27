"""Check durable outbox delivery transitions on PostgreSQL."""

import asyncio
import json
import os
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import make_url, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateSchema, DropSchema

from agents.chat_agent.db.repository import ChatAgentEventOutboxRepository
from agents.chat_agent.models.event_outbox import ChatAgentEventOutbox
from agents.dev_agent.db.repository import DevEventOutboxRepository
from agents.dev_agent.models.dev import DevAgentEventOutbox
from agents.pjm_agent.db.repository import PJMEventOutboxRepository
from agents.pjm_agent.models.pm import PJMEventOutbox
from agents.qa_agent.db.repository import QAEventOutboxRepository
from agents.qa_agent.models.qa import QAEventOutbox
from agents.requirement_manager.db.repository import RequirementEventOutboxRepository
from agents.requirement_manager.models import RequirementEventOutbox
from services.gateways.channel.core.outbox_lifecycle import (
    InvalidChannelGatewayOutboxTransitionError,
)
from services.gateways.channel.db.repository import ChannelGatewayEventOutboxRepository
from services.gateways.channel.models.event_outbox import ChannelGatewayEventOutbox
from services.orchestration.coordinator.db.event_outbox import CoordinatorEventOutbox
from services.orchestration.coordinator.db.repository import CoordinatorEventOutboxRepository
from shared.capabilities.analysis.db.repository import AnalysisEventOutboxRepository
from shared.capabilities.analysis.models.event_outbox import AnalysisEventOutbox
from shared.capabilities.sync.db.repository import SyncEventOutboxRepository
from shared.capabilities.sync.models.sync import SyncEventOutbox
from shared.control_plane.event_outbox_store import SqlAlchemyControlPlaneEventOutboxStore
from shared.control_plane.tables import ControlPlaneEventOutboxTable
from shared.db.identity_event_outbox_store import SqlAlchemyIdentityEventOutboxStore
from shared.evolution.db.repository import EvolutionEventOutboxRepository
from shared.evolution.db.tables import EvolutionEventOutbox
from shared.models.identity_event_outbox import IdentityEventOutbox
from shared.schemas.event import Event, EventMetadata

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


@pytest_asyncio.fixture
async def outbox_sessions(model):
    raw_url = os.environ.get("TEST_DATABASE_URL", "")
    if not raw_url:
        pytest.skip("Set TEST_DATABASE_URL to an isolated PostgreSQL fixture.")
    url = make_url(raw_url)
    if url.get_backend_name() != "postgresql":
        pytest.skip("TEST_DATABASE_URL must use PostgreSQL.")
    if url.drivername == "postgresql":
        url = url.set(drivername="postgresql+asyncpg")

    schema = f"test_outbox_{uuid4().hex}"
    engine = create_async_engine(url, execution_options={"schema_translate_map": {None: schema}})
    try:
        async with engine.begin() as connection:
            await connection.execute(CreateSchema(schema))
            await connection.run_sync(model.__table__.create)
        try:
            yield async_sessionmaker(engine)
        finally:
            async with engine.begin() as connection:
                await connection.execute(DropSchema(schema, cascade=True))
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    ("model", "repository"),
    [
        pytest.param(AnalysisEventOutbox, AnalysisEventOutboxRepository, id="analysis"),
        pytest.param(ChannelGatewayEventOutbox, ChannelGatewayEventOutboxRepository, id="channel"),
        pytest.param(ChatAgentEventOutbox, ChatAgentEventOutboxRepository, id="chat"),
        pytest.param(
            ControlPlaneEventOutboxTable, SqlAlchemyControlPlaneEventOutboxStore, id="control-plane"
        ),
        pytest.param(CoordinatorEventOutbox, CoordinatorEventOutboxRepository, id="coordinator"),
        pytest.param(DevAgentEventOutbox, DevEventOutboxRepository, id="dev"),
        pytest.param(EvolutionEventOutbox, EvolutionEventOutboxRepository, id="evolution"),
        pytest.param(IdentityEventOutbox, SqlAlchemyIdentityEventOutboxStore, id="identity"),
        pytest.param(PJMEventOutbox, PJMEventOutboxRepository, id="pjm"),
        pytest.param(QAEventOutbox, QAEventOutboxRepository, id="qa"),
        pytest.param(RequirementEventOutbox, RequirementEventOutboxRepository, id="requirement"),
        pytest.param(SyncEventOutbox, SyncEventOutboxRepository, id="sync"),
    ],
)
@pytest.mark.parametrize(
    "late_results",
    [
        pytest.param(("success", "failure"), id="success-then-failure"),
        pytest.param(("failure", "success"), id="failure-then-success"),
    ],
)
async def test_published_outbox_is_terminal(model, repository, outbox_sessions, late_results):
    event_id = "evt_outbox_subject"
    sibling_id = "evt_outbox_sibling"
    metadata = {"trace_id": "trace-test", "correlation_id": "correlation-test", "retry_count": 2}
    subject = Event(
        event_id=event_id,
        event_type="outbox.test",
        source_agent="outbox-test",
        payload={"details": {"label": "测试", "values": [1, True]}},
        timestamp=datetime(2020, 1, 1, tzinfo=UTC),
        schema_version="1.1",
        metadata=EventMetadata(**metadata),
    )
    sibling = Event(
        event_id=sibling_id,
        event_type="outbox.sibling",
        source_agent="outbox-sibling",
        payload={"details": {"label": "確認", "values": [False, 0]}},
        timestamp=datetime(2020, 1, 2, tzinfo=UTC),
    )

    async def snapshot():
        async with outbox_sessions() as session:
            rows = (await session.execute(select(model.__table__))).mappings()
            pending = await repository(session).list_pending()
            return {row.event_id: dict(row) for row in rows}, sorted(
                row.event_id for row in pending
            )

    async with outbox_sessions() as session:
        staged = await repository(session).add(subject)
        with session.no_autoflush:
            persisted = await session.get(model, event_id, populate_existing=True)
        assert persisted is not None
        if model in (ControlPlaneEventOutboxTable, IdentityEventOutbox):
            assert staged is None
        else:
            assert staged is persisted
        await session.rollback()
    assert await snapshot() == ({}, [])

    before_staging = datetime.now(UTC)
    async with outbox_sessions.begin() as session:
        await repository(session).add(subject)
        await repository(session).add(sibling)
    after_staging = datetime.now(UTC)

    rows, pending_ids = await snapshot()
    assert pending_ids == [sibling_id, event_id]
    expected = {}
    for event, expected_metadata in (
        (subject, metadata),
        (sibling, {"trace_id": None, "correlation_id": None, "retry_count": 0}),
    ):
        row = rows[event.event_id]
        created_at = row["created_at"]
        if model in (ControlPlaneEventOutboxTable, IdentityEventOutbox):
            assert created_at == event.timestamp
        else:
            assert before_staging <= created_at <= after_staging
        # JSON comparison distinguishes booleans from integers.
        assert json.dumps(row["payload"], sort_keys=True) == json.dumps(
            event.payload, sort_keys=True
        )
        expected[event.event_id] = dict(
            event_id=event.event_id,
            event_type=event.event_type,
            source_agent=event.source_agent,
            payload=event.payload,
            schema_version=event.schema_version,
            status="pending",
            attempts=0,
            last_error=None,
            created_at=created_at,
            published_at=None,
            **expected_metadata,
        )
    assert rows == expected

    async with outbox_sessions() as session:
        outbox = repository(session)
        subject_created_at = rows[event_id]["created_at"]
        for offset in (-1, 0, 1):
            await session.execute(
                update(model)
                .where(model.event_id == sibling_id)
                .values(created_at=subject_created_at + timedelta(seconds=offset))
            )
            ordered_ids = [sibling_id, event_id] if offset <= 0 else [event_id, sibling_id]
            for limit in range(3):
                pending = await outbox.list_pending(limit=limit)
                assert [row.event_id for row in pending] == ordered_ids[:limit]
        await session.rollback()
    assert await snapshot() == (expected, pending_ids)

    async with outbox_sessions() as session:
        await repository(session).mark_failed(event_id, "rolled back failure")
        await session.rollback()
    assert await snapshot() == (expected, pending_ids)

    errors = ("first failure", "retry failed " * 100, *("失" * size for size in (999, 1000, 1001)))
    for attempts, error in enumerate(errors, start=1):
        async with outbox_sessions.begin() as session:
            await repository(session).mark_failed(event_id, error)
        expected[event_id].update(attempts=attempts, last_error=error[:1000])
        assert await snapshot() == (expected, pending_ids)

    async with outbox_sessions() as session:
        await repository(session).mark_published(event_id)
        await session.rollback()
    assert await snapshot() == (expected, pending_ids)

    async with outbox_sessions.begin() as session:
        await repository(session).mark_published(event_id)
    rows, pending = await snapshot()
    published_at = rows[event_id]["published_at"]
    assert isinstance(published_at, datetime)
    expected[event_id].update(
        status="published", attempts=len(errors) + 1, last_error=None, published_at=published_at
    )
    assert (rows, pending) == (expected, [sibling_id])

    for result in late_results:
        outcome = (
            pytest.raises(InvalidChannelGatewayOutboxTransitionError)
            if model is ChannelGatewayEventOutbox
            else nullcontext()
        )
        with outcome:
            async with outbox_sessions.begin() as session:
                if result == "success":
                    await repository(session).mark_published(event_id)
                else:
                    await repository(session).mark_failed(event_id, "late failure")
        rows, pending = await snapshot()
        assert pending == [sibling_id], result
        assert rows == expected, result


@pytest.mark.parametrize("model", [ChannelGatewayEventOutbox])
@pytest.mark.parametrize("second", ["success", "failure"])
async def test_channel_counts_both_results_when_the_first_failure_commits(model, outbox_sessions, second):
    event = Event.create("outbox.test", "channel-gateway", {})
    async with outbox_sessions.begin() as session:
        await ChannelGatewayEventOutboxRepository(session).add(event)

    async with outbox_sessions.begin() as waiter:
        loaded = await waiter.get(model, event.event_id)
        assert loaded.attempts == 0
        waiting_pid = await waiter.scalar(text("SELECT pg_backend_pid()"))
        repository = ChannelGatewayEventOutboxRepository(waiter)
        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
            async with outbox_sessions.begin() as first:
                await ChannelGatewayEventOutboxRepository(first).mark_failed(event.event_id, "first")
                tasks.create_task(
                    repository.mark_published(event.event_id) if second == "success"
                    else repository.mark_failed(event.event_id, "second")
                )
                while not await first.scalar(
                    text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"), {"pid": waiting_pid}
                ):
                    await asyncio.sleep(0.01)

    async with outbox_sessions() as session:
        row = await session.get(model, event.event_id)
        assert row.attempts == 2
        if second == "success":
            assert row.status == "published" and row.published_at and row.last_error is None
        else:
            assert (row.status, row.published_at, row.last_error) == ("pending", None, "second")
