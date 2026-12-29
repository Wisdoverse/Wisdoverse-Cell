from datetime import UTC, datetime
from itertools import product
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from agents.requirement_manager.api import feedback as feedback_api
from agents.requirement_manager.api.dependencies import get_requirement_feedback_use_case
from agents.requirement_manager.api.requirements import (
    delete_requirement,
    update_requirement,
)
from agents.requirement_manager.api.schemas import (
    DeleteRequirementRequest,
    OpenQuestionOut,
    RequirementUpdateRequest,
)
from agents.requirement_manager.core.feedback_use_cases import (
    BatchOperationSummary,
    RequirementFeedbackUseCase,
)
from agents.requirement_manager.core.requirement_mutation_workflow import (
    RequirementMutationWorkflow,
)
from agents.requirement_manager.db.unit_of_work import SqlAlchemyRequirementUnitOfWorkFactory
from agents.requirement_manager.models import Base, OpenQuestion, Requirement


def _requirement():
    now = datetime.now(UTC)
    requirement = MagicMock()
    requirement.id = "req_1"
    requirement.title = "Updated requirement"
    requirement.description = "Updated description"
    requirement.status = "pending"
    requirement.priority = "high"
    requirement.category = "Feature"
    requirement.source_quote = None
    requirement.source_meeting_ids = []
    requirement.confirmed_by = None
    requirement.confirmed_at = None
    requirement.open_questions = []
    requirement.history = []
    requirement.created_at = now
    requirement.updated_at = now
    return requirement


@pytest.mark.asyncio
async def test_update_requirement_route_delegates_to_mutation_use_case():
    mutations = MagicMock()
    mutations.update_requirement = AsyncMock(return_value=_requirement())

    result = await update_requirement(
        "req_1",
        RequirementUpdateRequest(title="Updated requirement", comment="pm"),
        mutations=mutations,
    )

    assert result.id == "req_1"
    mutations.update_requirement.assert_awaited_once_with(
        requirement_id="req_1",
        changes={"title": "Updated requirement", "comment": "pm"},
    )


@pytest.mark.asyncio
async def test_delete_requirement_route_delegates_to_mutation_use_case():
    mutations = MagicMock()
    mutations.delete_requirement = AsyncMock(return_value=_requirement())

    result = await delete_requirement(
        "req_1",
        DeleteRequirementRequest(deleted_by="pm"),
        mutations=mutations,
    )

    assert result.requirement_id == "req_1"
    assert result.title == "Updated requirement"
    mutations.delete_requirement.assert_awaited_once_with(
        requirement_id="req_1",
        deleted_by="pm",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("requirement_id", ["req_1", "req_2"])
@pytest.mark.parametrize("reviewer", ["ou_SyntheticReviewerA", "ou_SyntheticReviewerB"])
@pytest.mark.parametrize("initial_status", ["pending", "changed", "confirmed", "rejected"])
async def test_confirm_requirement_persists_only_valid_review_decisions(
    tmp_path, requirement_id, reviewer, initial_status
):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'requirements.sqlite'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    peer_id = "req_2" if requirement_id == "req_1" else "req_1"

    async def read_requirements():
        async with sessions() as session:
            rows = await session.execute(Requirement.__table__.select())
            return {row["id"]: dict(row) for row in rows.mappings()}

    async def check_committed_confirmation(result):
        row = (await read_requirements())[requirement_id]
        assert row["status"] == "confirmed"
        assert row["confirmed_by"] == reviewer
        assert result.requirement_id == requirement_id
        assert result.event.event_type == "requirement.confirmed"
        assert result.event.payload["requirement_id"] == requirement_id
        assert result.event.payload["confirmed_by"] == reviewer

    publish = AsyncMock(side_effect=check_committed_confirmation)
    feedback = RequirementFeedbackUseCase(
        mutation_workflow=RequirementMutationWorkflow(),
        side_effects=SimpleNamespace(publish_requirement_mutation_side_effects=publish),
        uow_factory=SqlAlchemyRequirementUnitOfWorkFactory(SimpleNamespace(async_session=sessions)),
    )
    app = FastAPI()
    app.include_router(feedback_api.router)
    app.dependency_overrides[get_requirement_feedback_use_case] = lambda: feedback

    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with sessions.begin() as session:
            target = Requirement(
                id=requirement_id,
                title="Export",
                description="Export data",
                status=initial_status,
                rejection_reason="Duplicate" if initial_status == "rejected" else None,
            )
            if initial_status in {"changed", "confirmed"}:
                target.confirmed_by = "ou_SyntheticPriorReviewer"
                target.confirmed_at = datetime(2026, 12, 1, tzinfo=UTC)
            session.add_all([
                target,
                Requirement(id=peer_id, title="Import", description="Import data"),
            ])
        before = await read_requirements()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.put(
                f"/api/v1/requirements/{requirement_id}/confirm",
                json={"confirmed_by": reviewer},
            )

        after = await read_requirements()
    finally:
        await engine.dispose()

    if initial_status in {"pending", "changed"}:
        assert response.status_code == 200
        body = response.json()
        assert (body["id"], body["status"], body["confirmed_by"]) == (
            requirement_id, "confirmed", reviewer
        )
        assert after.keys() == before.keys()
        assert after[peer_id] == before[peer_id]
        assert after[requirement_id]["status"] == "confirmed"
        assert after[requirement_id]["confirmed_by"] == reviewer
        publish.assert_awaited_once()
    else:
        assert response.status_code == 409
        assert response.json()["detail"] == {
            "code": "invalid_requirement_transition",
            "message": (
                f"illegal requirement transition requirement_id={requirement_id} "
                f"{initial_status} -> confirmed"
            ),
        }
        assert after == before
        publish.assert_not_called()


@pytest.mark.asyncio
async def test_batch_confirm_route_forwards_exact_actor_without_logging_it():
    actor = "ou_SyntheticHttpReviewer"
    requirement_ids = ["req_1", "req_2"]
    results = [
        {"requirement_id": req_id, "success": True, "error": None} for req_id in requirement_ids
    ]
    feedback = MagicMock()
    feedback.batch_confirm_requirements = AsyncMock(
        return_value=BatchOperationSummary(total=2, succeeded=2, failed=0, results=results)
    )
    app = FastAPI()
    app.include_router(feedback_api.router)
    app.dependency_overrides[get_requirement_feedback_use_case] = lambda: feedback

    with patch.object(feedback_api, "logger") as logger:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/v1/requirements/batch/confirm",
                json={"requirement_ids": requirement_ids, "confirmed_by": actor},
            )

    assert response.status_code == 200
    assert response.json() == {"total": 2, "succeeded": 2, "failed": 0, "results": results}
    feedback.batch_confirm_requirements.assert_awaited_once_with(
        requirement_ids=requirement_ids,
        confirmed_by=actor,
    )
    assert actor not in str(logger.mock_calls)


def test_question_timestamp_preserves_the_instant_of_an_offset_value():
    question = OpenQuestionOut(
        id="q_1",
        question="Which timezone?",
        context=None,
        status="open",
        answer=None,
        answered_by=None,
        created_at=datetime.fromisoformat("2026-12-01T04:30:00.123456+05:30"),
    )
    timestamp = question.model_dump(mode="json")["created_at"]
    assert datetime.fromisoformat(timestamp) == datetime(2026, 11, 30, 23, 0, 0, 123456, tzinfo=UTC)


@pytest.mark.asyncio
@pytest.mark.parametrize("statuses", product(("open", "answered"), repeat=3), ids="-".join)
async def test_list_open_questions_serializes_rows_after_unit_of_work_exit(statuses):
    questions_by_day = list(enumerate(statuses, start=1))
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    feedback = RequirementFeedbackUseCase(
        mutation_workflow=AsyncMock(),
        side_effects=AsyncMock(),
        uow_factory=SqlAlchemyRequirementUnitOfWorkFactory(MagicMock(async_session=sessions)),
    )
    app = FastAPI()
    app.include_router(feedback_api.router)
    app.dependency_overrides[get_requirement_feedback_use_case] = lambda: feedback

    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            empty = await client.get("/api/v1/questions/open")
            assert empty.status_code == 200
            assert empty.json() == []

            async with sessions.begin() as session:
                session.add(Requirement(id="req_1", title="Export", description="Export data"))
                for day, status in reversed(questions_by_day):
                    session.add(
                        OpenQuestion(
                            id=f"q_{day}",
                            requirement_id="req_1",
                            question=f"Question {day}",
                            context="Export filters" if day == 1 else None,
                            status=status,
                            answer="UTC" if status == "answered" else None,
                            created_at=datetime(2026, 12, day, tzinfo=UTC),
                        )
                    )

            response = await client.get("/api/v1/questions/open")
    finally:
        await engine.dispose()

    assert response.status_code == 200
    assert response.json() == [
        {
            "id": f"q_{day}",
            "question": f"Question {day}",
            "context": "Export filters" if day == 1 else None,
            "status": "open",
            "answer": None,
            "answered_by": None,
            "created_at": f"2026-12-0{day}T00:00:00Z",
        }
        for day, status in questions_by_day
        if status == "open"
    ]
