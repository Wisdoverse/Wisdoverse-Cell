"""QA event and authenticated API smoke through PostgreSQL and pinned GitLab fixtures."""

import asyncio
import os
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
import sqlalchemy as sa
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from agents.qa_agent.app.main import app
from agents.qa_agent.db.database import DatabaseManager
from agents.qa_agent.db.unit_of_work import SqlAlchemyQAUnitOfWork
from agents.qa_agent.models.qa import QAAcceptanceRun, QAEventOutbox
from agents.qa_agent.service.agent import QAAgent
from shared.app.runtime import AgentRuntime
from shared.config import settings
from shared.infra.event_bus import EventBus
from shared.schemas.event import Event, EventTypes
from shared.schemas.event_payloads import QAAcceptanceCompletedPayload

pytestmark = [pytest.mark.requires_infra, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def verified_database():
    database_url = os.environ.get("TEST_QA_VERIFIED_DATABASE_URL")
    if not database_url or not database_url.startswith("postgresql+asyncpg://"):
        pytest.skip("Set TEST_QA_VERIFIED_DATABASE_URL to an isolated PostgreSQL database.")
    db = DatabaseManager(database_url=database_url)
    schema = f"qa_verified_{uuid4().hex}"
    db.engine.update_execution_options(schema_translate_map={None: schema})
    async with db.engine.begin() as connection:
        await connection.execute(sa.schema.CreateSchema(schema))
    try:
        await db.create_tables()
        yield db
    finally:
        async with db.engine.begin() as connection:
            await connection.execute(sa.schema.DropSchema(schema, cascade=True))
        await db.close()


@pytest.fixture
def verified_gitlab(gitlab_source_server, monkeypatch):
    monkeypatch.setattr(settings, "gitlab_api_url", gitlab_source_server.url)
    monkeypatch.setattr(settings, "gitlab_project_id", "42")
    monkeypatch.setattr(settings, "gitlab_qa_token", SecretStr("synthetic"))
    return gitlab_source_server


async def test_verified_source_persists_event_and_manual_api_receipts(
    verified_gitlab, verified_database, monkeypatch
):
    fixture = verified_gitlab
    db = verified_database
    monkeypatch.setattr(settings, "internal_service_key", "synthetic-qa-key")
    notifier = AsyncMock()
    notifier.notify_all.return_value = {}
    publisher = AsyncMock()
    publisher.publish.return_value = True
    qa = QAAgent(db=db, notifier=notifier, event_publisher=publisher)
    monkeypatch.setattr("agents.qa_agent.api.qa.get_agent", lambda: qa)

    event = Event.create(
        event_type=EventTypes.QA_RUN_REQUESTED,
        source_agent="dev-agent",
        payload={
            "agent_name": "dev-agent",
            "gitlab_project_id": 42,
            "mr_iid": 1,
            "commit_sha": fixture.passing,
            "level": "all",
            "requested_by": "dev-agent",
        },
    )
    try:
        fixture.fault["kind"] = "missing-base"
        await qa.handle_event(event)
        unavailable = QAAcceptanceCompletedPayload.model_validate(
            publisher.publish.call_args.args[0].payload
        )
        assert unavailable.summary.l0_gate == "ERROR"
        assert unavailable.source_retryable is True
        assert unavailable.qa_trigger_event_id == event.event_id
        assert unavailable.source_evidence is None

        # A restarted QA runtime sees the same receipt. Dev review uses a fresh trigger.
        await db.close()
        qa = QAAgent(db=db, notifier=notifier, event_publisher=publisher)
        fixture.fault["kind"] = ""
        reads = len(fixture.requests)
        await qa.handle_event(event)
        assert len(fixture.requests) == reads
        publisher.publish.assert_awaited_once()

        retry = Event.create(
            event_type=event.event_type, source_agent=event.source_agent, payload=dict(event.payload)
        )
        await asyncio.gather(qa.handle_event(retry), qa.handle_event(retry))
        published = QAAcceptanceCompletedPayload.model_validate(
            publisher.publish.call_args.args[0].payload
        )
        assert published.summary.l0_gate == "PASS"
        assert (published.gitlab_project_id, published.mr_iid, published.commit_sha) == (
            42, 1, fixture.passing,
        )
        assert published.source_evidence.qa_trigger_event_id == retry.event_id
        assert published.run_id != unavailable.run_id

        async with db.session() as session:
            prior = await session.get(QAAcceptanceRun, unavailable.run_id)
            assert prior.trigger_event_id == event.event_id
            assert prior.commit_sha == fixture.passing
            assert prior.l0_status == "ERROR"
            assert prior.raw_report["source_retryable"] is True
            assert prior.raw_report["qa_trigger_event_id"] == event.event_id
            run = (await session.scalars(
                sa.select(QAAcceptanceRun).where(QAAcceptanceRun.trigger_event_id == retry.event_id)
            )).one()
            assert run.id == published.run_id
            assert run.commit_sha == fixture.passing
            assert run.target_path == "agents/dev_agent"
            assert run.raw_report["source_evidence"] == published.source_evidence.model_dump()
            checked_paths = [
                fixture.source_path,
                "agents/dev_agent/helpers.py",
                "agents/dev_agent/helpers/parser.py",
                "agents/dev_agent/tests/__init__.py",
            ]
            assert run.raw_report["checked_files"] == checked_paths
            assert [entry["path"] for entry in run.raw_report["source_manifest"]] == checked_paths
            outbox = (await session.scalars(
                sa.select(QAEventOutbox).where(
                    QAEventOutbox.payload["run_id"].astext.in_([unavailable.run_id, published.run_id])
                )
            )).all()
            assert len(outbox) == 2
            dispositions = {row.payload["run_id"]: row.payload for row in outbox}
            assert dispositions[unavailable.run_id]["qa_trigger_event_id"] == event.event_id
            assert {"gitlab_project_id", "mr_iid", "commit_sha"}.isdisjoint(dispositions[unavailable.run_id])
            assert dispositions[published.run_id]["source_evidence"] == published.source_evidence.model_dump()

        reads = len(fixture.requests)
        await qa.handle_event(retry)
        assert len(fixture.requests) == reads
        assert publisher.publish.await_count == 2

        headers = {"X-Internal-Key": "synthetic-qa-key"}
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://qa", headers=headers
        ) as client:
            response = await client.post(
                "/api/v1/qa/run",
                json={"agent_name": "dev-agent", "gitlab_project_id": 42, "mr_iid": 2},
            )
            assert response.status_code == 200
            result = response.json()
            assert result["status"] == "failed"
            assert result["level"] == "l0"
            detail = await client.get(f"/api/v1/qa/runs/{result['run_id']}")
            assert detail.status_code == 200
            report = detail.json()["raw_report"]
            assert report["source_evidence"]["head_sha"] == fixture.failing
            assert report["source_evidence"]["qa_trigger_event_id"] is None

            fixture.fault["kind"] = "missing-refs"
            temporary = await client.post(
                "/api/v1/qa/run",
                json={"agent_name": "dev-agent", "gitlab_project_id": 42, "mr_iid": 2},
            )
            assert temporary.status_code == 200
            assert temporary.json()["status"] == "error"
            detail = await client.get(f"/api/v1/qa/runs/{temporary.json()['run_id']}")
            assert detail.status_code == 200
            report = detail.json()["raw_report"]
            assert report["source_retryable"] is True
            assert "qa_trigger_event_id" not in report
            assert "source_evidence" not in report
    finally:
        await db.close()


@pytest.mark.skipif(not os.environ.get("TEST_REDIS_URL"), reason="TEST_REDIS_URL must provide disposable Redis")
async def test_verified_request_remains_pending_until_qa_commits_after_restart(
    verified_gitlab, verified_database, monkeypatch
):
    redis_url = os.environ["TEST_REDIS_URL"]
    operation_timeout = settings.event_handler_timeout_seconds + 30

    fixture = verified_gitlab
    db = verified_database
    bus = EventBus(redis_url=redis_url, queue_prefix=f"qa-verified:{uuid4().hex}")
    await bus.connect()
    redis = bus._redis
    notifier = AsyncMock()
    notifier.notify_all.return_value = {}
    first = AgentRuntime(QAAgent(db=db, bus=bus, notifier=notifier))
    group = first.agent_id
    event = Event.create(
        event_type=EventTypes.QA_RUN_REQUESTED,
        source_agent="dev-agent",
        payload={
            "agent_name": "dev-agent",
            "gitlab_project_id": 42,
            "mr_iid": 1,
            "commit_sha": fixture.passing,
            "level": "l0",
        },
        trace_id="trace-qa-retry",
    )
    input_stream = bus._get_stream_key(event.event_type)
    completion_stream = bus._get_stream_key(EventTypes.QA_ACCEPTANCE_COMPLETED)
    failed_commit = asyncio.Event()

    async def fail_commit(uow):
        failed_commit.set()
        raise OSError("Synthetic database commit failure.")

    async def wait_for_input_to_settle():
        async with asyncio.timeout(operation_timeout):
            while True:
                state = next(g for g in await redis.xinfo_groups(input_stream) if g["name"] == group)
                if state["lag"] == 0 and state["pending"] == 0:
                    return
                await asyncio.sleep(0.02)

    try:
        with monkeypatch.context() as fault:
            fault.setattr(SqlAlchemyQAUnitOfWork, "commit", fail_commit)
            await first.startup()
            first.start_event_loop()
            listener = first._listener_task
            assert listener is not None
            try:
                assert await bus.publish(event) is True
                async with asyncio.timeout(operation_timeout):
                    await failed_commit.wait()
                    lock = bus._processing_event_key(group, event.event_id)
                    while await redis.exists(lock):
                        await asyncio.sleep(0.02)
                assert await bus.get_pending_count(event.event_type, group) == 1
                assert await bus.get_dead_letter_count() == 0
                assert await redis.xlen(completion_stream) == 0
                notifier.notify_all.assert_not_awaited()
                async with db.session() as session:
                    assert not (await session.scalars(sa.select(QAAcceptanceRun))).all()
                    assert not (await session.scalars(sa.select(QAEventOutbox))).all()
            finally:
                await asyncio.wait_for(first.shutdown(), timeout=30)

        assert listener.done()
        [pending] = await redis.xpending_range(input_stream, group, "-", "+", 1)
        owner = pending["consumer"]
        message_id = pending["message_id"]
        # Keep the existing PEL entry with its stopped owner and age it for real reclaim.
        reclaim_idle_ms = bus._pending_claim_idle_ms()
        aged = await redis.xclaim(
            input_stream, group, owner, min_idle_time=0, message_ids=[message_id],
            idle=reclaim_idle_ms + 1, justid=True,
        )
        assert aged == [message_id]
        [aged_pending] = await redis.xpending_range(input_stream, group, "-", "+", 1)
        assert aged_pending["consumer"] == owner
        assert aged_pending["times_delivered"] == pending["times_delivered"]
        assert aged_pending["time_since_delivered"] >= reclaim_idle_ms

        failed_reads = len(fixture.requests)
        replacement_bus = EventBus(redis_url=redis_url, queue_prefix=bus.queue_prefix)
        monkeypatch.setattr(replacement_bus, "_consumer_name", lambda: f"{owner}-replacement")
        replacement = AgentRuntime(QAAgent(db=db, bus=replacement_bus, notifier=notifier))
        await replacement.startup()
        replacement.start_event_loop()
        try:
            await wait_for_input_to_settle()
            assert await redis.xlen(input_stream) == 1
            assert len(fixture.requests) > failed_reads > 0
            committed_reads = len(fixture.requests)

            # The durable receipt still prevents rereads after the broker marker expires.
            await redis.delete(bus._processed_event_key(group, event.event_id))
            assert await bus.publish(event) is True
            await wait_for_input_to_settle()
            assert len(fixture.requests) == committed_reads
            notifier.notify_all.assert_awaited_once()
            assert await bus.get_dead_letter_count() == 0
            [(_, fields)] = await redis.xrange(completion_stream)
            completion = Event.model_validate_json(fields["data"])
            receipt = QAAcceptanceCompletedPayload.model_validate(completion.payload)
            assert receipt.summary.l0_gate == "PASS"
            assert receipt.source_evidence.qa_trigger_event_id == event.event_id
            assert completion.metadata.trace_id == event.metadata.trace_id

            async with db.session() as session:
                run = (await session.scalars(sa.select(QAAcceptanceRun))).one()
                delivery = (await session.scalars(sa.select(QAEventOutbox))).one()
                assert run.trigger_event_id == event.event_id
                assert run.id == receipt.run_id
                assert delivery.event_id == completion.event_id
                assert delivery.status == "published"
        finally:
            await asyncio.wait_for(replacement.shutdown(), timeout=30)
            await replacement_bus.disconnect()
    finally:
        keys = [key async for key in redis.scan_iter(match=f"{bus.queue_prefix}:*")]
        if keys:
            await redis.delete(*keys)
        await bus.disconnect()
