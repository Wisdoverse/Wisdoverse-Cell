"""Requirement read query orchestration tests."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from itertools import product
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from agents.requirement_manager.core.read_query_use_cases import (
    RequirementReadQueryUseCase,
)
from agents.requirement_manager.models import Base, Meeting, OpenQuestion, Requirement
from agents.requirement_manager.service.agent import RequirementManagerAgent
from shared.core.identifiers import MeetingId, RequirementId


class FakeUnitOfWork:
    def __init__(self):
        self.requirements = AsyncMock()
        self.meetings = AsyncMock()
        self.questions = AsyncMock()
        self.completed = False
        self.rolled_back = False

    async def rollback(self) -> None:
        self.completed = True
        self.rolled_back = True


def _uow_factory(uow: FakeUnitOfWork):
    @asynccontextmanager
    async def context():
        try:
            yield uow
        finally:
            if not uow.completed:
                await uow.rollback()

    return context


def _requirement(**overrides):
    values = {
        "id": "req_1",
        "title": "Offline mode",
        "description": "Support local capture",
        "priority": "high",
        "category": "Feature",
        "source_quote": "Need offline mode",
        "status": "confirmed",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.mark.asyncio
async def test_list_pending_requirements_uses_uow_store_and_closes_read_context():
    uow = FakeUnitOfWork()
    uow.requirements.list_all = AsyncMock(
        return_value=([_requirement(id="req_1")], 3),
    )

    result, total, total_pages = await RequirementReadQueryUseCase(
        uow_factory=_uow_factory(uow),
    ).list_pending_requirements(page=2, page_size=1)

    uow.requirements.list_all.assert_awaited_once_with(
        status="pending",
        skip=1,
        limit=1,
    )
    assert result[0]["id"] == "req_1"
    assert total == 3
    assert total_pages == 3
    assert uow.rolled_back is True


@pytest.mark.asyncio
async def test_get_confirmed_requirements_uses_uow_store_projection():
    uow = FakeUnitOfWork()
    uow.requirements.list_all = AsyncMock(return_value=([_requirement()], 1))

    result = await RequirementReadQueryUseCase(
        uow_factory=_uow_factory(uow),
    ).get_confirmed_requirements()

    uow.requirements.list_all.assert_awaited_once_with(
        status="confirmed",
        limit=1000,
    )
    assert result == [
        {
            "id": "req_1",
            "title": "Offline mode",
            "description": "Support local capture",
            "priority": "high",
            "category": "Feature",
            "source_quote": "Need offline mode",
            "status": "confirmed",
        }
    ]
    assert uow.rolled_back is True


@pytest.mark.asyncio
async def test_get_requirement_and_meeting_use_uow_stores():
    uow = FakeUnitOfWork()
    requirement = _requirement()
    meeting = SimpleNamespace(id="mtg_1")
    uow.requirements.get_by_id = AsyncMock(return_value=requirement)
    uow.meetings.get_by_id = AsyncMock(return_value=meeting)

    use_case = RequirementReadQueryUseCase(uow_factory=_uow_factory(uow))

    assert await use_case.get_requirement("req_1") is requirement
    assert await use_case.get_meeting("mtg_1") is meeting
    uow.requirements.get_by_id.assert_awaited_once_with(RequirementId("req_1"))
    uow.meetings.get_by_id.assert_awaited_once_with(MeetingId("mtg_1"))


@pytest.mark.asyncio
async def test_list_open_questions_with_uow_supports_legacy_session_adapter():
    uow = FakeUnitOfWork()
    questions = [SimpleNamespace(id="qst_1")]
    uow.questions.list_open = AsyncMock(return_value=questions)

    result = await RequirementReadQueryUseCase(
        uow_factory=_uow_factory(FakeUnitOfWork()),
    ).list_open_questions_with_uow(uow, limit=10)

    assert result is questions
    uow.questions.list_open.assert_awaited_once_with(limit=10)
    assert uow.rolled_back is False


@pytest_asyncio.fixture
async def persisted_read_sessions():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with sessions.begin() as session:
            session.add_all(
                [
                    Meeting(
                        id="mtg_1",
                        source="feishu",
                        source_id="notes_1",
                        title="Capture review",
                        raw_content="Need offline mode",
                    ),
                    Requirement(
                        id="req_2",
                        title="Search",
                        description="Find saved notes",
                        priority="medium",
                        category="Feature",
                        status="confirmed",
                        source_quote="Find my notes",
                        created_at=datetime(2026, 12, 1, tzinfo=UTC),
                    ),
                    Requirement(
                        id="req_1",
                        title="Offline mode",
                        description="Support local capture",
                        priority="high",
                        category="Feature",
                        status="pending",
                        source_quote="Need offline mode",
                        source_meeting_ids=["mtg_1"],
                        context_message_ids=["msg_1"],
                        created_at=datetime(2026, 12, 2, tzinfo=UTC),
                    ),
                    OpenQuestion(
                        id="qst_1",
                        requirement_id="req_1",
                        question="How long should local notes last?",
                        status="open",
                    ),
                ],
            )

        yield sessions
    finally:
        await engine.dispose()


@pytest.fixture
def persisted_read_queries(persisted_read_sessions):
    return RequirementManagerAgent(db=MagicMock(async_session=persisted_read_sessions))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("newer_status", "older_status"),
    product(("pending", "changed", "confirmed", "rejected"), repeat=2),
)
async def test_requirement_reads_filter_and_order_persisted_status_pairs(
    persisted_read_queries, persisted_read_sessions, newer_status, older_status
):
    async with persisted_read_sessions.begin() as session:
        newer = await session.get(Requirement, "req_1")
        older = await session.get(Requirement, "req_2")
        newer.status = newer_status
        older.status = older_status

    newest_first = [
        (
            {
                "id": "req_1",
                "title": "Offline mode",
                "description": "Support local capture",
                "priority": "high",
                "category": "Feature",
            },
            "Need offline mode",
            newer_status,
        ),
        (
            {
                "id": "req_2",
                "title": "Search",
                "description": "Find saved notes",
                "priority": "medium",
                "category": "Feature",
            },
            "Find my notes",
            older_status,
        ),
    ]
    pending = [row for row, _, status in newest_first if status == "pending"]
    for page in (1, 2, 3):
        rows, total, total_pages = await persisted_read_queries.list_pending_requirements(
            page=page, page_size=1
        )
        assert rows == pending[page - 1 : page], page
        assert (total, total_pages) == (len(pending), max(1, len(pending))), page

    assert await persisted_read_queries.get_confirmed_requirements() == [
        {**row, "source_quote": source_quote, "status": status}
        for row, source_quote, status in newest_first
        if status == "confirmed"
    ]

    requirement = await persisted_read_queries.get_requirement("req_1")

    assert isinstance(requirement, Requirement)
    assert requirement.id == "req_1"
    assert requirement.title == "Offline mode"
    assert requirement.status == newer_status
    assert requirement.source_quote == "Need offline mode"
    assert requirement.source_meeting_ids == ["mtg_1"]
    assert requirement.context_message_ids == ["msg_1"]
    assert [(question.id, question.status) for question in requirement.open_questions] == [
        ("qst_1", "open"),
    ]
    assert await persisted_read_queries.get_requirement("missing") is None


@pytest.mark.asyncio
async def test_get_meeting_fields_are_available_after_read(persisted_read_queries):
    meeting = await persisted_read_queries.get_meeting("mtg_1")

    assert isinstance(meeting, Meeting)
    assert (meeting.id, meeting.source, meeting.source_id) == ("mtg_1", "feishu", "notes_1")
    assert meeting.title == "Capture review"
    assert meeting.raw_content == "Need offline mode"
    assert await persisted_read_queries.get_meeting("missing") is None


@pytest.mark.asyncio
async def test_list_open_question_fields_are_available_after_read(persisted_read_queries):
    (question,) = await persisted_read_queries.list_open_questions()

    assert isinstance(question, OpenQuestion)
    assert (question.id, question.requirement_id, question.status) == ("qst_1", "req_1", "open")
    assert question.question == "How long should local notes last?"


@pytest.mark.asyncio
async def test_list_open_questions_preserves_caller_session_identity(
    persisted_read_queries, persisted_read_sessions
):
    async with persisted_read_sessions() as session:
        question = await session.get(OpenQuestion, "qst_1")
        transaction = session.get_transaction()

        (result,) = await persisted_read_queries.list_open_questions(session=session, limit=1)

        assert result is question
        assert result in session
        assert transaction is not None
        assert session.get_transaction() is transaction
