from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from sqlalchemy.exc import SQLAlchemyError

from agents.requirement_manager.core import requirement_mutation_workflow
from agents.requirement_manager.core.requirement_mutation_workflow import (
    RequirementMutationResult,
    RequirementMutationWorkflow,
)
from shared.core.identifiers import OpenQuestionId, RequirementId
from shared.schemas.event import EventTypes


def _requirement(**overrides):
    values = {
        "id": "req_1",
        "title": "Original title",
        "description": "Original description",
        "priority": "MEDIUM",
        "category": "feature",
        "status": "pending",
        "add_history": MagicMock(),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _uow():
    return SimpleNamespace(
        requirements=AsyncMock(),
        questions=AsyncMock(),
        feedback=AsyncMock(),
        outbox=SimpleNamespace(stage=AsyncMock()),
    )


@pytest.mark.asyncio
async def test_confirm_requirement_preserves_actor_in_outbox_without_logging_it():
    actor = "ou_SyntheticReviewer"
    uow = _uow()
    requirement = _requirement()
    uow.requirements.confirm = AsyncMock(return_value=requirement)

    with patch.object(requirement_mutation_workflow, "logger") as logger:
        result = await RequirementMutationWorkflow().confirm_requirement(
            requirement_id=RequirementId("req_1"),
            confirmed_by=actor,
            uow=uow,
        )

    assert result.entity is requirement
    assert result.requirement_id == "req_1"
    uow.requirements.confirm.assert_awaited_once_with(RequirementId("req_1"), actor)
    assert result.event is not None
    assert result.event.event_type == EventTypes.REQUIREMENT_CONFIRMED
    assert result.event.source_agent == "requirement-manager"
    assert result.event.payload["confirmed_by"] == actor
    uow.outbox.stage.assert_awaited_once_with(result.event)
    assert actor not in str(logger.mock_calls)


@pytest.mark.asyncio
async def test_batch_confirm_preserves_actor_in_outbox_without_logging_it():
    actor = "ou_SyntheticBatchReviewer"
    requirement_ids = [RequirementId("req_1"), RequirementId("req_2")]
    uow = _uow()
    uow.requirements.confirm.side_effect = [
        _requirement(id=str(req_id)) for req_id in requirement_ids
    ]

    with patch.object(requirement_mutation_workflow, "logger") as logger:
        results, mutations = await RequirementMutationWorkflow().batch_confirm_requirements(
            requirement_ids=requirement_ids,
            confirmed_by=actor,
            uow=uow,
        )

    assert results == [
        {"requirement_id": str(req_id), "success": True, "error": None}
        for req_id in requirement_ids
    ]
    assert uow.requirements.confirm.await_args_list == [
        call(req_id, actor) for req_id in requirement_ids
    ]
    assert [mutation.event.payload["confirmed_by"] for mutation in mutations] == [actor, actor]
    assert uow.outbox.stage.await_args_list == [call(mutation.event) for mutation in mutations]
    batch_logs = [
        entry for entry in logger.mock_calls if entry.args[:1] != ("requirement_confirmed",)
    ]
    assert actor not in str(batch_logs)


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["confirm", "reject"])
async def test_batch_decision_hides_database_failure_details(decision):
    actor = "ou_R7"
    backend_detail = "private_backend_write_failure"
    error = SQLAlchemyError(f"{backend_detail}; reviewer={actor}")
    failed_id, missing_id, successful_id = map(RequirementId, ("req_1", "req_2", "req_3"))
    requirement = _requirement(id=str(successful_id), status=f"{decision}ed")
    reason = "Duplicate requirement"
    uow = _uow()
    workflow = RequirementMutationWorkflow()

    with patch.object(requirement_mutation_workflow, "logger") as logger:
        if decision == "confirm":
            uow.requirements.confirm.side_effect = [error, None, requirement]
            results, mutations = await workflow.batch_confirm_requirements(
                requirement_ids=[failed_id, missing_id, successful_id], confirmed_by=actor, uow=uow
            )
        else:
            uow.requirements.get_by_id.side_effect = [_requirement(), None, requirement]
            uow.requirements.reject.side_effect = [error, requirement]
            results, mutations = await workflow.batch_reject_requirements(
                requirement_ids=[failed_id, missing_id, successful_id],
                reason=reason,
                rejected_by=actor,
                uow=uow,
            )

    failed, missing, successful = results
    assert failed.keys() == {"requirement_id", "success", "error"}
    assert failed["requirement_id"] == str(failed_id)
    assert failed["success"] is False
    assert isinstance(failed["error"], str) and failed["error"]
    assert missing == {
        "requirement_id": str(missing_id),
        "success": False,
        "error": "需求不存在或已处理",
    }
    assert successful == {"requirement_id": str(successful_id), "success": True, "error": None}
    (mutation,) = mutations
    assert isinstance(mutation, RequirementMutationResult)
    assert mutation.entity is requirement
    assert mutation.requirement_id == str(successful_id)
    assert mutation.event is not None
    assert mutation.event.payload["requirement_id"] == str(successful_id)
    uow.outbox.stage.assert_awaited_once_with(mutation.event)
    if decision == "confirm":
        assert uow.requirements.confirm.await_args_list == [
            call(req_id, actor) for req_id in (failed_id, missing_id, successful_id)
        ]
        assert mutation.event.event_type == EventTypes.REQUIREMENT_CONFIRMED
        assert mutation.event.payload["confirmed_by"] == actor
    else:
        assert uow.requirements.reject.await_args_list == [
            call(req_id, reason=reason, rejected_by=actor) for req_id in (failed_id, successful_id)
        ]
        assert mutation.event.event_type == EventTypes.REQUIREMENT_REJECTED
        assert mutation.event.payload["reason"] == reason
        uow.feedback.create.assert_awaited_once()
        (feedback,) = uow.feedback.create.await_args.args
        assert (feedback.requirement_id, feedback.corrected_by) == (str(successful_id), actor)

    logger.error.assert_called_once()
    assert logger.error.call_args.args[0] == f"batch_{decision}_error"
    assert logger.error.call_args.kwargs["requirement_id"] == str(failed_id)
    failure_details = repr((failed["error"], logger.mock_calls))
    assert actor not in failure_details
    assert backend_detail not in failure_details


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["reject", "update"])
async def test_feedback_write_failure_hides_database_details(mutation):
    actor = "ou_R7"
    backend_detail = "private_backend_feedback_failure"
    requirement_id = RequirementId("req_1")
    uow = _uow()
    uow.requirements.get_by_id.return_value = _requirement()
    uow.feedback.create.side_effect = SQLAlchemyError(f"{backend_detail}; reviewer={actor}")
    workflow = RequirementMutationWorkflow()

    with patch.object(requirement_mutation_workflow, "logger") as logger:
        if mutation == "reject":
            requirement = _requirement(status="rejected")
            uow.requirements.reject.return_value = requirement
            reason = "Duplicate requirement"
            result = await workflow.reject_requirement(
                requirement_id=requirement_id, reason=reason, rejected_by=actor, uow=uow
            )
        else:
            requirement = _requirement(status="changed", title="Updated title")
            uow.requirements.update.return_value = requirement
            result = await workflow.update_requirement(
                requirement_id=requirement_id,
                changes={"title": requirement.title, "comment": actor},
                uow=uow,
            )

    assert isinstance(result, RequirementMutationResult)
    assert result.entity is requirement
    assert result.requirement_id == str(requirement_id)
    assert result.event is not None
    assert result.event.payload["requirement_id"] == str(requirement_id)
    uow.outbox.stage.assert_awaited_once_with(result.event)
    uow.feedback.create.assert_awaited_once()
    (feedback,) = uow.feedback.create.await_args.args
    assert (feedback.requirement_id, feedback.corrected_by) == (str(requirement_id), actor)
    if mutation == "reject":
        assert result.event.event_type == EventTypes.REQUIREMENT_REJECTED
        assert result.event.payload["reason"] == reason
    else:
        assert result.event.event_type == EventTypes.REQUIREMENT_CHANGED
        assert result.event.payload["changed_by"] == actor

    logger.warning.assert_called_once()
    assert logger.warning.call_args.args[0] == "feedback_recording_failed"
    assert logger.warning.call_args.kwargs["requirement_id"] == str(requirement_id)
    failure_details = repr(logger.mock_calls)
    assert actor not in failure_details
    assert backend_detail not in failure_details


@pytest.mark.asyncio
async def test_update_requirement_records_history_feedback_and_changed_event():
    uow = _uow()
    original = _requirement()
    updated = _requirement(title="Updated title", priority="HIGH")
    uow.requirements.get_by_id = AsyncMock(return_value=original)
    uow.requirements.update = AsyncMock(return_value=updated)
    uow.feedback.create = AsyncMock()

    result = await RequirementMutationWorkflow().update_requirement(
        requirement_id=RequirementId("req_1"),
        changes={"title": "Updated title", "priority": "HIGH", "comment": "pm"},
        uow=uow,
    )

    assert result.entity is updated
    uow.requirements.get_by_id.assert_awaited_once_with(RequirementId("req_1"))
    uow.requirements.update.assert_awaited_once_with(
        RequirementId("req_1"),
        title="Updated title",
        priority="HIGH",
        status="changed",
    )
    original.add_history.assert_called_once()
    uow.feedback.create.assert_awaited_once()
    assert result.event is not None
    assert result.event.event_type == EventTypes.REQUIREMENT_CHANGED
    assert result.event.payload["changed_fields"] == ["title", "priority"]
    assert result.event.payload["changed_by"] == "pm"
    uow.outbox.stage.assert_awaited_once_with(result.event)


@pytest.mark.asyncio
async def test_delete_requirement_defers_vector_delete_until_after_commit():
    uow = _uow()
    requirement = _requirement()
    uow.requirements.delete = AsyncMock(return_value=requirement)

    result = await RequirementMutationWorkflow().delete_requirement(
        requirement_id=RequirementId("req_1"),
        deleted_by="pm",
        uow=uow,
    )

    assert result.entity is requirement
    assert result.delete_vector_requirement_id == "req_1"
    uow.requirements.delete.assert_awaited_once_with(RequirementId("req_1"))
    assert result.event is not None
    assert result.event.event_type == EventTypes.REQUIREMENT_DELETED
    uow.outbox.stage.assert_awaited_once_with(result.event)


@pytest.mark.asyncio
async def test_answer_question_uses_typed_question_identity():
    uow = _uow()
    question = SimpleNamespace(id="qst_1", status="answered")
    uow.questions.answer = AsyncMock(return_value=question)

    result = await RequirementMutationWorkflow().answer_question(
        OpenQuestionId("qst_1"),
        answer="Use the web onboarding flow",
        answered_by="pm",
        uow=uow,
    )

    assert result.entity is question
    uow.questions.answer.assert_awaited_once_with(
        OpenQuestionId("qst_1"),
        answer="Use the web onboarding flow",
        answered_by="pm",
    )
