"""Verify Requirement Manager fault handling through its HTTP and outbox boundaries."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient, HTTPStatusError, Request, Response
from sqlalchemy import select, text

from agents.requirement_manager.api import dependencies
from agents.requirement_manager.app.main import app
from agents.requirement_manager.db.repository import (
    RequirementEventOutboxRepository,
    RequirementRepository,
)
from agents.requirement_manager.db.unit_of_work import SqlAlchemyRequirementUnitOfWork
from agents.requirement_manager.models import (
    Meeting,
    OpenQuestion,
    Requirement,
    RequirementEventOutbox,
)
from shared.infra.llm_gateway import llm_gateway
from shared.schemas.event import Event, EventTypes

pytestmark = [
    pytest.mark.resilience,
    pytest.mark.asyncio,
    pytest.mark.usefixtures("isolated_vector_index"),
]

UPLOAD = "/api/v1/ingest/upload"
REQUIREMENTS = "/api/v1/requirements"
EXTRACTED = EventTypes.REQUIREMENT_EXTRACTED


@pytest.fixture
def upload_payload(sample_meeting_content):
    return {"content": sample_meeting_content, "source": "upload", "title": "Resilience test"}


@pytest.fixture
def error_client(client: AsyncClient, monkeypatch) -> AsyncClient:
    monkeypatch.setattr(client._transport, "raise_app_exceptions", False)
    return client


async def _ingest_ids(test_db):
    async with test_db.session() as session:
        return {
            column.class_.__tablename__: set(await session.scalars(select(column)))
            for column in (
                Meeting.id,
                Requirement.id,
                OpenQuestion.id,
                RequirementEventOutbox.event_id,
            )
        }


def _assert_internal_error(response: Response):
    assert response.status_code == 500, response.text
    assert response.json()["code"] == response.headers["X-Error-Code"] == "internal.error"
    assert response.json()["trace_id"] == response.headers["X-Trace-ID"]


@pytest.mark.parametrize(
    ("failure", "last_error"),
    [
        pytest.param(False, "event_bus_publish_returned_false", id="publish-false"),
        pytest.param(
            TimeoutError("Broker publish timed out"), "Broker publish timed out", id="timeout"
        ),
    ],
)
async def test_ingest_commits_and_retries_failed_publish(
    client,
    test_db,
    test_event_bus,
    get_published_events,
    mock_llm,
    upload_payload,
    monkeypatch,
    failure,
    last_error,
):
    async def fail_publish(event):
        async with test_db.session() as session:
            meeting = await session.get(Meeting, event.payload["meeting_id"])
            assert meeting.processed is True
            outbox = await session.get(RequirementEventOutbox, event.event_id)
            assert outbox.status == "pending"
            assert outbox.attempts == 0
        if isinstance(failure, TimeoutError):
            raise failure
        return failure

    publish = AsyncMock(side_effect=fail_publish)
    with monkeypatch.context() as fault:
        fault.setattr(test_event_bus, "publish", publish)
        response = await client.post(UPLOAD, json=upload_payload)
    assert response.status_code == 200, response.text
    publish.assert_awaited_once()
    event = publish.await_args.args[0]
    assert response.json() == {
        "status": "ok",
        "meeting_id": event.payload["meeting_id"],
        "requirements_extracted": 3,
        "questions_generated": 2,
    }
    assert len(event.payload["requirement_ids"]) == 3
    assert not await get_published_events(EXTRACTED)

    async with test_db.session() as session:
        outbox = await session.get(RequirementEventOutbox, event.event_id)
        assert outbox.status == "pending"
        assert outbox.attempts == 1
        assert outbox.last_error == last_error
        assert outbox.published_at is None
        assert outbox.payload == event.payload
        requirements = await session.scalars(select(Requirement))
        assert {row.id: row.source_meeting_ids for row in requirements} == {
            req_id: [event.payload["meeting_id"]] for req_id in event.payload["requirement_ids"]
        }

    agent = dependencies.get_agent()
    assert await agent.publish_pending_requirement_events() == {
        "total": 1,
        "published": 1,
        "failed": 0,
    }
    (published,) = await get_published_events(EXTRACTED)
    assert published.event_id == event.event_id
    assert published.payload == event.payload

    async with test_db.session() as session:
        outbox = await session.get(RequirementEventOutbox, event.event_id)
        assert outbox.status == "published"
        assert outbox.attempts == 2
        assert outbox.last_error is None
        assert outbox.published_at is not None
    assert await agent.publish_pending_requirement_events() == {
        "total": 0,
        "published": 0,
        "failed": 0,
    }
    assert not await get_published_events(EXTRACTED)


async def test_database_read_failure_returns_internal_error(error_client, test_db, monkeypatch):
    async with test_db.session() as session:
        requirement = Requirement(
            title="Existing requirement", description="Keep the existing record."
        )
        session.add(requirement)
        await session.flush()
        requirement_id = requirement.id

    read = AsyncMock(side_effect=ConnectionError("Database read failed"))
    with monkeypatch.context() as fault:
        fault.setattr(RequirementRepository, "list_all", read)
        _assert_internal_error(await error_client.get(REQUIREMENTS))
    read.assert_awaited_once()

    response = await error_client.get(REQUIREMENTS)
    assert response.status_code == 200, response.text
    assert [row["id"] for row in response.json()["items"]] == [requirement_id]


async def test_partial_write_failure_rolls_back_and_previous_data_remains_readable(
    error_client,
    test_db,
    get_published_events,
    mock_llm,
    upload_payload,
    monkeypatch,
    isolated_vector_index,
):
    visible_at_index = []

    async def observe_index(_documents):
        visible_at_index.append(await _ingest_ids(test_db))
        raise ConnectionError("Search unavailable")

    isolated_vector_index.side_effect = observe_index
    response = await error_client.post(UPLOAD, json=upload_payload)
    assert response.status_code == 200, response.text
    (previous_event,) = await get_published_events(EXTRACTED)
    before = await _ingest_ids(test_db)

    add_to_outbox = RequirementEventOutboxRepository.add
    staged = []

    async def fail_after_flush(repository, event):
        row = await add_to_outbox(repository, event)
        staged.append(row.event_id)
        await repository.session.execute(text("SELECT 1 / 0"))

    with monkeypatch.context() as fault:
        fault.setattr(RequirementEventOutboxRepository, "add", fail_after_flush)
        response = await error_client.post(UPLOAD, json={**upload_payload, "title": "Failed write"})
        _assert_internal_error(response)
        response = await error_client.get(REQUIREMENTS)

    assert len(staged) == 1
    assert visible_at_index == [before]
    isolated_vector_index.assert_awaited_once()
    assert staged[0] != previous_event.event_id
    assert response.status_code == 200, response.text
    assert {row["id"] for row in response.json()["items"]} == before["requirements"]
    assert await _ingest_ids(test_db) == before
    assert not await get_published_events(EXTRACTED)


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(TimeoutError("LLM timed out"), id="timeout"),
        pytest.param(
            HTTPStatusError(
                "LLM rate limit exhausted",
                request=Request("POST", "https://provider.test/extract"),
                response=Response(429),
            ),
            id="rate-limit",
        ),
    ],
)
async def test_llm_failure_rolls_back_ingest(
    error_client,
    test_db,
    get_published_events,
    upload_payload,
    monkeypatch,
    failure,
):
    complete = AsyncMock(side_effect=failure)
    monkeypatch.setattr(llm_gateway, "complete", complete)

    before = await _ingest_ids(test_db)
    response = await error_client.post(UPLOAD, json=upload_payload)
    _assert_internal_error(response)
    assert str(failure) not in response.text
    complete.assert_awaited_once()
    assert await _ingest_ids(test_db) == before
    assert not await get_published_events(EXTRACTED)


@pytest.mark.parametrize(
    ("path", "field", "invalid"),
    [
        pytest.param(UPLOAD, "source", "x" * 33, id="long-source"),
        pytest.param(UPLOAD, "title", "x" * 257, id="long-title"),
        pytest.param("/api/v1/ingest/feishu", "meeting_id", "x" * 65, id="long-id"),
        pytest.param("/api/v1/ingest/feishu", "topic", "x" * 257, id="long-topic"),
        (UPLOAD, "content", "Review\x00notes"),
        (UPLOAD, "source", "up\x00load"),
        (UPLOAD, "title", "Bad\x00title"),
        (UPLOAD, "context", "Bad\x00context"),
        (UPLOAD, "participants", ["Team", "Bad\x00entry"]),
        ("/api/v1/ingest/feishu", "meeting_id", "meeting\x001"),
        ("/api/v1/ingest/feishu", "summary", "Review\x00notes"),
        ("/api/v1/ingest/feishu", "topic", "Bad\x00topic"),
        ("/api/v1/ingest/feishu", "participants", ["Bad\x00entry"]),
    ],
)
async def test_rejects_invalid_meeting_text_before_provider(
    error_client, test_db, monkeypatch, path, field, invalid
):
    complete = AsyncMock(return_value='{"requirements":[]}')
    monkeypatch.setattr(llm_gateway, "complete", complete)
    payload = (
        {"content": "Review export notes."}
        if path == UPLOAD
        else {"event_type": "meeting.summary", "summary": "Review export notes."}
    )
    before = await _ingest_ids(test_db)
    response = await error_client.post(path, json={**payload, field: invalid})
    assert response.status_code == 422
    attribute = {"topic": "title", "meeting_id": "source_id", "summary": "content"}.get(field, field)
    result = await dependencies.get_agent().handle_request(
        {
            "action": "ingest",
            "content": "Review export notes.",
            "source": "feishu",
            attribute: invalid,
        }
    )
    assert result == {"status": "error", "error": "invalid_meeting_metadata"}
    event = Event.create(
        event_type=EventTypes.MEETING_UPLOADED,
        source_agent="feishu-adapter",
        payload={"content": "Review", "source": "feishu", attribute: invalid},
    )
    with pytest.raises(ValueError, match="^invalid_meeting_metadata$"):
        await dependencies.get_agent().handle_event(event)
    complete.assert_not_awaited()
    assert await _ingest_ids(test_db) == before


async def test_invalid_extraction_is_visible_to_upload_request_and_event_callers(
    error_client, test_db, get_published_events, upload_payload, monkeypatch
):
    complete = AsyncMock(return_value="not json")
    monkeypatch.setattr(llm_gateway, "complete", complete)
    agent = dependencies.get_agent()
    before = await _ingest_ids(test_db)
    _assert_internal_error(await error_client.post(UPLOAD, json=upload_payload))
    result = await agent.handle_request({"action": "ingest", **upload_payload})
    assert result == {"status": "error", "error": "requirement_extraction_failed"}
    event = Event.create(
        event_type=EventTypes.MEETING_UPLOADED,
        source_agent="feishu-adapter",
        payload=upload_payload,
    )
    with pytest.raises(RuntimeError, match="^requirement_extraction_failed$"):
        await agent.handle_event(event)

    assert complete.await_count == 3
    assert await _ingest_ids(test_db) == before
    assert not await get_published_events(EXTRACTED)


@pytest.mark.parametrize("broken", ["not json", "{}", '{"requirements":[{"title":" "}]}'])
async def test_feishu_retries_invalid_extraction_then_deduplicates_success(
    error_client, test_db, get_published_events, monkeypatch, isolated_vector_index, broken
):
    endpoint = "/api/v1/ingest/feishu"
    payload = {
        "event_type": "meeting.summary",
        "meeting_id": "retry-synthetic",
        "summary": "Export notes for the review.",
    }
    complete = AsyncMock(side_effect=[broken, '{"requirements":[{"title":"Export notes"}]}'])
    monkeypatch.setattr(llm_gateway, "complete", complete)

    before = await _ingest_ids(test_db)
    _assert_internal_error(await error_client.post(endpoint, json=payload))
    assert await _ingest_ids(test_db) == before
    isolated_vector_index.assert_not_awaited()
    assert not await get_published_events(EXTRACTED)

    accepted = await error_client.post(endpoint, json=payload)
    assert accepted.status_code == 200
    assert accepted.json()["requirements_extracted"] == 1
    meeting_id = accepted.json()["meeting_id"]
    (event,) = await get_published_events(EXTRACTED)
    assert event.payload["meeting_id"] == meeting_id
    assert len(event.payload["requirement_ids"]) == 1
    saved = await _ingest_ids(test_db)
    assert saved["meetings"] == {meeting_id}
    assert saved["requirements"] == set(event.payload["requirement_ids"])
    assert saved["requirement_event_outbox"] == {event.event_id}

    with patch("agents.requirement_manager.api.ingest.logger") as logger:
        duplicate = await error_client.post(endpoint, json=payload)
    assert payload["meeting_id"] not in str(logger.mock_calls)
    assert duplicate.status_code == 200
    assert duplicate.json()["meeting_id"] == meeting_id
    assert duplicate.json()["requirements_extracted"] == 0
    replay = Event.create(
        event_type=EventTypes.MEETING_UPLOADED,
        source_agent="feishu-adapter",
        payload={
            "source": "feishu",
            "source_id": payload["meeting_id"],
            "content": payload["summary"],
        },
    )
    await dependencies.get_agent().handle_event(replay)
    assert complete.await_count == 2
    isolated_vector_index.assert_awaited_once()
    assert await _ingest_ids(test_db) == saved
    assert not await get_published_events(EXTRACTED)


@pytest.mark.parametrize(
    ("source", "retry_source", "rollback"),
    [
        ("feishu", "feishu", False),
        ("feishu_meeting", "feishu", False),
        ("feishu", "feishu_meeting", False),
        ("feishu_meeting", "feishu", True),
    ],
)
async def test_feishu_waits_for_the_source_owner_before_extracting(
    client, test_db, monkeypatch, source, retry_source, rollback
):
    complete = AsyncMock(return_value='{"requirements":[{"title":"Export notes"}]}')
    monkeypatch.setattr(llm_gateway, "complete", complete)
    agent = dependencies.get_agent()

    async def ingest(session, channel, source_id):
        return await agent.ingest_meeting_with_uow(
            content="Export notes after review.",
            source=channel,
            source_id=source_id,
            uow=SqlAlchemyRequirementUnitOfWork(session),
        )

    async with test_db.async_session() as first, test_db.async_session() as second:
        waiting_pid = await second.scalar(text("SELECT pg_backend_pid()"))
        original = await ingest(first, source, "Review-1")
        async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
            retry = tasks.create_task(ingest(second, retry_source, "Review-1"))
            while not retry.done():
                if await first.scalar(
                    text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"),
                    {"pid": waiting_pid},
                ):
                    break
                await asyncio.sleep(0.01)
            assert not retry.done()
            complete.assert_awaited_once()
            async with test_db.async_session() as other:
                different = await ingest(other, source, "review-1")
                assert different.meeting_id != original.meeting_id
                await other.rollback()
            if rollback:
                await first.rollback()
            else:
                await first.commit()
        await second.commit()

    result = retry.result()
    assert (result.meeting_id != original.meeting_id) is rollback
    assert result.requirements_extracted == int(rollback)
    assert len(result.staged_events) == int(rollback)
    assert complete.await_count == 2 + int(rollback)
    saved = await _ingest_ids(test_db)
    assert saved["meetings"] == {result.meeting_id}
    assert len(saved["requirements"]) == len(saved["requirement_event_outbox"]) == 1


async def test_feishu_replay_preserves_historical_duplicates(
    client, test_db, get_published_events, monkeypatch
):
    complete = AsyncMock()
    monkeypatch.setattr(llm_gateway, "complete", complete)
    async with test_db.session() as session:
        for meeting_id, source in [
            ("mtg_b", "feishu"),
            ("mtg_a", "feishu_meeting"),
            ("mtg_c", "feishu"),
        ]:
            session.add(
                Meeting(
                    id=meeting_id,
                    source=source,
                    source_id="legacy",
                    raw_content="Prior record",
                    processed=True,
                    created_at=text("TIMESTAMPTZ '2026-01-01 10:00:00+00'"),
                )
            )
    before = await _ingest_ids(test_db)
    response = await client.post(
        "/api/v1/ingest/feishu",
        json={
            "event_type": "meeting.summary",
            "meeting_id": "legacy",
            "summary": "Prior record",
        },
    )
    assert response.status_code == 200
    assert response.json()["meeting_id"] == "mtg_a"
    assert response.json()["requirements_extracted"] == 0
    assert await _ingest_ids(test_db) == before
    complete.assert_not_awaited()
    assert not await get_published_events(EXTRACTED)


async def test_valid_empty_extraction_commits_only_meeting(
    client,
    test_db,
    get_published_events,
    upload_payload,
    monkeypatch,
):
    complete = AsyncMock(return_value='{"requirements": [], "open_questions": []}')
    monkeypatch.setattr(llm_gateway, "complete", complete)

    response = await client.post(UPLOAD, json=upload_payload)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["requirements_extracted"] == result["questions_generated"] == 0
    complete.assert_awaited_once()

    async with test_db.session() as session:
        meeting = await session.get(Meeting, result["meeting_id"])
        assert meeting.processed is True
    assert await _ingest_ids(test_db) == {
        "meetings": {result["meeting_id"]},
        "requirements": set(),
        "open_questions": set(),
        "requirement_event_outbox": set(),
    }
    assert not await get_published_events(EXTRACTED)


async def test_redis_readiness_failure_keeps_liveness(client, test_db, test_event_bus, monkeypatch):
    runtime = app.state.runtime
    infra = runtime.get_plugin("infra-health")
    monkeypatch.setattr(runtime, "_started", True)
    monkeypatch.setattr(runtime, "_plugins", [infra])
    monkeypatch.setattr(runtime.agent, "health_check", AsyncMock(return_value={}))
    monkeypatch.setattr(infra, "_db_manager", test_db)
    monkeypatch.setattr(infra, "_event_bus", test_event_bus)
    monkeypatch.setattr(infra, "_redis_client", test_event_bus._redis)

    ready = await client.get("/health/ready")
    assert ready.status_code == 200, ready.text
    assert ready.json() == {"status": "ready", "agent": "requirement-manager"}

    ping = AsyncMock(side_effect=ConnectionError("Redis unavailable"))
    monkeypatch.setattr(test_event_bus._redis, "ping", ping)

    live = await client.get("/health")
    assert live.status_code == 200, live.text
    assert live.json() == {"status": "alive", "agent": "requirement-manager"}
    ping.assert_not_awaited()

    readiness = await client.get("/health/ready")
    assert readiness.status_code == 503, readiness.text
    assert readiness.json() == {"status": "not_ready", "agent": "requirement-manager"}
    ping.assert_awaited_once()
