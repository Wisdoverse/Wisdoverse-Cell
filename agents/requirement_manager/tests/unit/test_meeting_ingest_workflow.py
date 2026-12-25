"""Requirement meeting ingestion workflow tests."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agents.requirement_manager.core.domain.extraction_materialization import (
    RequirementExtractionPublicationPolicy,
)
from agents.requirement_manager.core.meeting_ingest_workflow import (
    RequirementMeetingIngestWorkflow,
    create_requirements_extracted_event,
)
from shared.core.identifiers import MeetingId
from shared.schemas.event import EventTypes


def _extracted_requirement(**overrides):
    values = {
        "title": "Offline capture",
        "description": "Capture notes without connectivity",
        "category": "功能",
        "priority": "high",
        "source_quote": "We need offline mode",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _extracted_question(**overrides):
    values = {
        "question": "Which platforms need offline mode?",
        "context": "Scope is unclear",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class FakeMeetingStore:
    def __init__(self):
        self.created = []
        self.processed: list[MeetingId] = []

    async def create(self, meeting):
        record = SimpleNamespace(id="mtg_1", **meeting.meeting_kwargs())
        self.created.append(record)
        return record

    async def mark_processed(self, meeting_id: MeetingId):
        self.processed.append(meeting_id)


class FakeRequirementStore:
    def __init__(self):
        self.created = []

    async def create_batch(self, requirements):
        records = [
            SimpleNamespace(id=f"req_{index}", **requirement.requirement_kwargs())
            for index, requirement in enumerate(requirements, start=1)
        ]
        self.created.extend(records)
        return records


class FakeQuestionStore:
    def __init__(self):
        self.created = []

    async def create_batch(self, questions):
        records = [
            SimpleNamespace(id=f"q_{index}", **question.open_question_kwargs())
            for index, question in enumerate(questions, start=1)
        ]
        self.created.extend(records)
        return records


class FakeOutbox:
    def __init__(self):
        self.staged = []

    async def stage(self, event):
        self.staged.append(event)


def _uow():
    return SimpleNamespace(
        meetings=FakeMeetingStore(),
        requirements=FakeRequirementStore(),
        questions=FakeQuestionStore(),
        outbox=FakeOutbox(),
    )


@pytest.mark.asyncio
async def test_failed_extraction_leaves_no_writes_in_a_caller_owned_transaction():
    extractor = AsyncMock()
    extractor.extract.side_effect = RuntimeError("extraction failed")
    uow = _uow()
    workflow = RequirementMeetingIngestWorkflow(extractor=extractor)

    with pytest.raises(RuntimeError, match="extraction failed"):
        await workflow.ingest_meeting(content="Meeting notes", source="upload", uow=uow)

    assert not uow.meetings.created
    assert not uow.meetings.processed
    assert not uow.requirements.created
    assert not uow.questions.created
    assert not uow.outbox.staged


@pytest.mark.asyncio
async def test_ingest_meeting_persists_requirements_questions_and_event():
    extractor = AsyncMock()
    extractor.extract = AsyncMock(
        return_value=SimpleNamespace(
            requirements=[_extracted_requirement(), _extracted_requirement(title="Sync")],
            open_questions=[_extracted_question()],
        ),
    )
    uow = _uow()

    result = await RequirementMeetingIngestWorkflow(extractor=extractor).ingest_meeting(
        content="Meeting notes",
        source="upload",
        uow=uow,
        title="Planning",
        meeting_date=datetime(2026, 5, 22, 10, 0, tzinfo=UTC),
        participants=["Alice"],
        context="Sprint planning",
        source_id="src_1",
    )

    meeting = uow.meetings.created[0]
    assert meeting.id == "mtg_1"
    assert meeting.title == "Planning"
    assert meeting.source == "upload"
    assert meeting.source_id == "src_1"
    assert meeting.meeting_date == datetime(2026, 5, 22, 10, 0, tzinfo=UTC)
    assert meeting.participants == ["Alice"]
    extractor.extract.assert_awaited_once_with(
        content="Meeting notes",
        source="upload",
        meeting_date="2026-05-22T10:00:00+00:00",
        participants=["Alice"],
        context="Sprint planning",
    )
    assert result.meeting_id == "mtg_1"
    assert result.requirement_ids == ["req_1", "req_2"]
    assert result.requirements_extracted == 2
    assert result.questions_generated == 1
    assert uow.meetings.processed == [MeetingId("mtg_1")]
    assert len(uow.requirements.created) == 2
    assert uow.questions.created[0].requirement_id == "req_1"
    assert uow.outbox.staged[0].event_type == EventTypes.REQUIREMENT_EXTRACTED
    assert result.publication is not None
    assert result.publication.requirement_ids == ("req_1", "req_2")
    assert result.publication.event_payload() == uow.outbox.staged[0].payload
    assert "Capture notes without connectivity" not in repr(result)


@pytest.mark.asyncio
async def test_ingest_meeting_without_requirements_skips_publication_questions_and_event():
    extractor = AsyncMock()
    extractor.extract = AsyncMock(
        return_value=SimpleNamespace(requirements=[], open_questions=[]),
    )
    uow = _uow()

    result = await RequirementMeetingIngestWorkflow(extractor=extractor).ingest_meeting(
        content="Chit chat", source="upload", uow=uow
    )

    extractor.extract.assert_awaited_once_with(
        content="Chit chat",
        source="upload",
        meeting_date=None,
        participants=None,
        context=None,
    )
    assert result.requirements_extracted == 0
    assert result.questions_generated == 0
    assert result.requirement_ids == []
    assert uow.meetings.processed == [MeetingId("mtg_1")]
    assert uow.requirements.created == []
    assert uow.questions.created == []
    assert uow.outbox.staged == []
    assert result.publication is None


def test_create_requirements_extracted_event_uses_requirement_contract():
    requirement = SimpleNamespace(
        id="req_1",
        title="Offline capture",
        description="Capture notes without connectivity",
        priority="high",
        category="功能",
    )
    publication = RequirementExtractionPublicationPolicy().build(
        meeting_id=MeetingId("mtg_1"),
        requirements=[requirement],
    )

    event = create_requirements_extracted_event(
        publication=publication,
    )

    assert event.event_type == EventTypes.REQUIREMENT_EXTRACTED
    assert event.source_agent == "requirement-manager"
    assert event.payload["meeting_id"] == "mtg_1"
    assert event.payload["requirement_ids"] == ["req_1"]
