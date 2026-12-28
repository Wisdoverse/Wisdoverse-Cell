"""Tests for control-plane approval wiring in PJM decomposition."""

import re
import time
from contextlib import ExitStack, asynccontextmanager
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from agents.pjm_agent.core.config import PJMCoreConfig
from agents.pjm_agent.core.decompose import DecomposeError, DecomposeService
from agents.pjm_agent.core.decomposition_approval_workflow import (
    DecompositionApprovalWorkflow,
)
from agents.pjm_agent.core.decomposition_orchestrator import (
    DecompositionOrchestrator,
)
from agents.pjm_agent.core.decomposition_recovery_workflow import DecompositionRecoveryWorkflow
from agents.pjm_agent.core.decomposition_request_workflow import (
    DecompositionRequestWorkflow,
)
from agents.pjm_agent.core.domain.decomposition_proposal import (
    bind_legacy_proposal,
    legacy_proposal_resources,
)
from agents.pjm_agent.core.domain.native_delivery import (
    NativeDeliveryConflict,
    NativeDeliveryRelease,
    NativeDeliveryScope,
    wbs_approval_resources,
)
from agents.pjm_agent.core.push_service import PushService
from agents.pjm_agent.models.schemas import DecomposePayload, TaskCheckResult, WBSResult
from shared.api import ApiErrorCode
from shared.control_plane import ApprovalGateService
from shared.control_plane.models import ApprovalCategory, ApprovalRequest, ApprovalStatus
from shared.infra.input_validator import InputValidator
from shared.schemas.agent import RetryableEventError
from shared.schemas.event import Event, EventMetadata, EventTypes

COMPANY_ID = "cmp_pjm_delivery"
WRITE_TARGET = "a" * 64
RETRY_SCOPE = {"company_id": COMPANY_ID, "write_target": WRITE_TARGET, "requires_approval": True}


@pytest.mark.asyncio
async def test_decomposition_approval_request_returns_control_plane_id():
    approval_gate = MagicMock()
    approval_gate.request_approval = AsyncMock(
        return_value=SimpleNamespace(
            approval_id="appr_pjm_1",
            created_at=SimpleNamespace(isoformat=lambda: "2026-05-01T00:00:00+00:00"),
        )
    )
    approval_gate.enforced = False
    workflow = DecompositionRequestWorkflow(
        decomposition_store=MagicMock(),
        decompose_service=MagicMock(),
        push_service=MagicMock(),
        approval_gate=approval_gate,
        create_event_fn=MagicMock(),
        config=PJMCoreConfig(company_id=COMPANY_ID),
        write_target=WRITE_TARGET,
    )
    result_dict = {"summary": "Split feature"}

    approval_id = await workflow.request_decomposition_approval(
        wp_id=123,
        project_id=456,
        subject="Split feature",
        result_dict=result_dict,
        trace_id="trace-pjm",
    )

    assert approval_id == "appr_pjm_1"
    assert result_dict["approval_requested_at"] == "2026-05-01T00:00:00+00:00"
    approval_gate.request_approval.assert_awaited_once()
    request = approval_gate.request_approval.await_args.kwargs
    assert request["affected_resources"] == result_dict["proposal_resources"]
    assert request["company_id"] == COMPANY_ID
    assert request["trace_id"] == result_dict["proposal_trace_id"] == "trace-pjm"
    assert len(result_dict["proposal_id"]) == 32
    assert "native_wbs_review" not in (request.get("metadata") or {})
    assert "native_wbs_review_version" not in result_dict


@pytest.mark.asyncio
async def test_decomposition_router_forwards_operator_identity():
    from agents.pjm_agent.api import decomposition as api
    from agents.pjm_agent.core.api_use_cases import PMApiUseCase

    agent = MagicMock()
    agent.approve_decomposition = AsyncMock(
        return_value={"subject": "Split feature", "story_count": 1, "task_count": 2}
    )

    result = await api.approve_decomposition(
        123,
        api.ApproveRequest(operator="human:pm", proposal_id="proposal-1"),
        pm_api=PMApiUseCase(agent),
    )

    assert result.success is True
    agent.approve_decomposition.assert_awaited_once_with(
        123,
        approved_by="human:pm",
        proposal_id="proposal-1",
    )


@pytest.mark.asyncio
async def test_decomposition_router_surfaces_approval_errors():
    from agents.pjm_agent.api import decomposition as api
    from agents.pjm_agent.core.api_use_cases import PMApiUseCase

    agent = MagicMock()
    agent.approve_decomposition = AsyncMock(
        return_value={"error": "approved_by required for control-plane approval"}
    )

    with pytest.raises(HTTPException) as exc_info:
        await api.approve_decomposition(
            123,
            api.ApproveRequest(),
            pm_api=PMApiUseCase(agent),
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "approved_by required for control-plane approval"
    assert (
        exc_info.value.headers["X-Error-Code"]
        == ApiErrorCode.PM_DECOMPOSITION_FORBIDDEN.value
    )
    agent.approve_decomposition.assert_awaited_once_with(123, approved_by="", proposal_id=None)


def _db_manager_with_session():
    db_manager = MagicMock()
    session = MagicMock()

    @asynccontextmanager
    async def _session():
        yield session

    db_manager.session = _session
    return db_manager


def _outbox_store():
    store = MagicMock()
    store.add = AsyncMock()
    store.stage = AsyncMock()
    store.list_pending = AsyncMock(return_value=[])
    store.mark_published = AsyncMock()
    store.mark_failed = AsyncMock()
    return store


class _TransactionContext:
    def __init__(self, transaction):
        self._transaction = transaction

    async def __aenter__(self):
        self._transaction.active = True
        return self._transaction

    async def __aexit__(self, exc_type, exc, tb):
        self._transaction.active = False
        return False


def _decomposition_store(transaction):
    transaction.stage_event = AsyncMock()
    transaction.commit = AsyncMock()
    transaction.rollback = AsyncMock()
    transaction.completed = False
    store = MagicMock()
    store.transaction.return_value = _TransactionContext(transaction)
    return store


class _MutableDecompositionTransaction:
    def __init__(self, *, fail_create: bool = False):
        self.record = None
        self.fail_create = fail_create
        self.staged_events = []
        self.completed = False

    async def get_by_wp_id(self, _wp_id, *, for_update=False):
        return self.record

    async def create(self, *, wp_id, project_id, decompose_result, assignee_id=None):
        if self.fail_create:
            raise RuntimeError("synthetic decomposition persistence failure")
        self.record = SimpleNamespace(
            id=1,
            approved_by=None,
            wp_id=wp_id,
            project_id=project_id,
            decompose_result=decompose_result,
            assignee_id=assignee_id,
            status="pending",
        )
        return self.record

    async def update_status(self, _wp_id, status, approved_by=None, *, decompose_result=None):
        self.record.status = status
        if decompose_result is not None:
            self.record.decompose_result = decompose_result
        if approved_by is not None:
            self.record.approved_by = approved_by
        return True

    async def delete_by_wp_id(self, _wp_id):
        self.record = None
        return True

    async def stage_event(self, event):
        self.staged_events.append(event)

    async def commit(self):
        self.completed = True

    async def rollback(self):
        self.completed = True


def _mutable_decomposition_store(transaction):
    store = MagicMock()
    store.transaction.return_value = _TransactionContext(transaction)
    return store


def _delivery_event(*, company_id="cmp_pjm_delivery", trace_id="trace-rm-pjm", native_intake=None):
    return Event.create(
        event_type=EventTypes.SYNC_TASK_NEEDS_DECOMPOSE,
        source_agent="requirement-manager",
        payload={
            "company_id": company_id,
            "requirement_id": "req_synthetic_001",
            "requirement_hash": "a" * 64,
            "goal_id": "goal_synthetic_001",
            "work_item_id": "work_synthetic_001",
            "wp_id": 321,
            "project_id": 654,
            "subject": "Deliver reviewed export",
            "description": "Preserve the reviewed requirement context.",
            "wp_type": "Feature",
            "project_name": "Synthetic project",
            **({"native_intake": native_intake} if native_intake else {}),
        },
        trace_id=trace_id,
    )


def _request_workflow(*, store, decompose_service, create_event_fn, messenger=None, gate=None):
    card_renderer = MagicMock()
    card_renderer.build_decomposition_approval_card.return_value = {"card": "synthetic"}
    return DecompositionRequestWorkflow(
        decomposition_store=store,
        decompose_service=decompose_service,
        push_service=MagicMock(),
        approval_gate=gate or _disabled_gate(),
        create_event_fn=create_event_fn,
        config=PJMCoreConfig.from_values(
            company_id="cmp_pjm_delivery",
            decompose_notify_open_id="ou_synthetic_reviewer",
        ),
        write_target=WRITE_TARGET,
        messenger=messenger,
        card_renderer=card_renderer,
    ), card_renderer


def _wbs_result():
    return WBSResult(
        summary="Reviewed export delivery",
        subtasks=[
            {
                "subject": "Implement export",
                "estimated_days": 2,
                "children": [{"subject": "Add endpoint", "estimated_hours": 4}],
            }
        ],
    )


def _create_event(event_type, payload, trace_id=None):
    return Event.create(
        event_type=event_type,
        source_agent="pjm-agent",
        payload=payload,
        trace_id=trace_id,
    )


def _disabled_gate():
    return ApprovalGateService(source_agent_id="pjm-agent", enabled=False, enforced=False)


def _approval_workflow(transaction, *, gate=None, writer=None, write_target=WRITE_TARGET):
    return DecompositionApprovalWorkflow(
        decomposition_store=_mutable_decomposition_store(transaction),
        approval_gate=gate or _disabled_gate(),
        op_writer=MagicMock(),
        push_service=MagicMock(),
        create_event_fn=_create_event,
        write_workflow=writer or SimpleNamespace(run=AsyncMock()),
        company_id=COMPANY_ID,
        write_target=write_target,
    )


async def _bound_proposal(transaction, *, gated=False, plan=None):
    if plan is None:
        plan = _wbs_result().model_dump()
    bind_legacy_proposal(
        plan,
        company_id=COMPANY_ID,
        project_id=654,
        wp_id=321,
        assignee_id=789,
        write_target=WRITE_TARGET,
        trace_id="trace-pjm",
        requires_approval=gated,
        run_id=None,
        goal_id="goal_1",
        work_item_id="work_1",
    )
    if gated:
        plan["control_plane_approval_id"] = "appr_pjm_1"
    await transaction.create(wp_id=321, project_id=654, assignee_id=789, decompose_result=plan)
    return plan


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["approve_decomposition", "reject_decomposition"])
@pytest.mark.parametrize(
    ("operator", "stale", "expected"),
    [
        (" ", False, "decomposition_operator_required"),
        ("human:pm", True, "decomposition_proposal_mismatch"),
    ],
)
async def test_decision_requires_operator_and_current_proposal(operation, operator, stale, expected):
    transaction = _MutableDecompositionTransaction()
    plan = await _bound_proposal(transaction)
    approval = _approval_workflow(transaction)
    decision = getattr(approval, operation)

    result = await decision(321, operator, proposal_id="stale" if stale else plan["proposal_id"])

    assert result.response["error_code"] == expected
    assert transaction.record.status == "pending"
    approval._write_workflow.run.assert_not_awaited()


def _decomposition_record(status, *, native=False, record_id=1):
    record = SimpleNamespace(
        id=record_id, wp_id=123, status=status, project_id=456,
        assignee_id=789, approved_by=None, decompose_result={},
    )
    if native:
        record.decompose_result = {
            "delivery_context": {
                "native_intake": {
                    "control_plane_run_id": "run-native-test",
                    "native_request_hash": "1" * 64,
                }
            }
        }
    return record


_NATIVE_RETRY_MARKERS = (
    "native_write_target", "native_wbs_review_version", "native_delivery_claim",
    "native_delivery_release", "native_write",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    None, "status", "native", "write", "missing", "source", "type", "version", "trace",
    "normalized_trace", "proposal_scope", "proposal_lineage", "malformed", "oversized",
    "missing_retry_scope", "retry_company", "retry_target", "gate_downgrade", "retry_gate_integer",
    "wp_id", "project_id", "assignee_id", "company_id", "requirement_id",
    "requirement_hash", "goal_id", "work_item_id", *_NATIVE_RETRY_MARKERS,
])
async def test_requeue_reserved_retry_requires_matching_scoped_pjm_event(change):
    from agents.pjm_agent.core.decomposition_recovery_workflow import requeue_reserved_retry

    context = {
        "company_id": COMPANY_ID, "requirement_id": "req_1", "requirement_hash": "b" * 64,
        "goal_id": "goal_1", "work_item_id": "work_1",
    }
    trace_id = "\u00a0trace-retry\u00a0"
    record = _decomposition_record("pending" if change == "status" else "failed")
    retry_scope = dict(RETRY_SCOPE)
    record.decompose_result = {
        "delivery_context": {**context, "trace_id": trace_id},
        "retry_event_id": "evt_reserved",
        "retry_scope": retry_scope,
    }
    if change == "missing_retry_scope":
        del record.decompose_result["retry_scope"]
    if change == "retry_company":
        retry_scope["company_id"] = "cmp_other"
    if change == "retry_target":
        retry_scope["write_target"] = "b" * 64
    if change == "retry_gate_integer":
        retry_scope["requires_approval"] = 1
    payload = {
        **context,
        "wp_id": 123, "project_id": 456, "assignee_id": 789, "subject": "Recover", "wp_type": "Feature",
    }
    if change == "native":
        record.decompose_result["delivery_context"]["native_intake"] = {"run_id": "run_1"}
    if change == "write":
        record.decompose_result["openproject_write"] = {"attempted": True}
    if change in _NATIVE_RETRY_MARKERS:
        record.decompose_result[change] = None
    if change == "trace":
        record.decompose_result["proposal_trace_id"] = "tr_other"
    if change == "proposal_scope":
        record.decompose_result["proposal_scope"] = {"company_id": "cmp_other"}
    if change == "proposal_lineage":
        record.decompose_result["proposal_lineage"] = {"goal_id": "goal_other"}
    if change == "malformed":
        payload["wp_id"] = "123"
    if change in payload:
        payload[change] = 999 if isinstance(payload[change], int) else "different"
    if change == "oversized":
        payload["provider_note"] = "Synthetic note. " * 33
    event = Event(
        event_id="evt_reserved",
        event_type=EventTypes.PM_DECOMPOSE_COMPLETED if change == "type" else EventTypes.SYNC_TASK_NEEDS_DECOMPOSE,
        source_agent="sync-module" if change == "source" else "pjm-agent",
        schema_version="2.0" if change == "version" else "1.0",
        payload=payload,
        metadata=EventMetadata(trace_id=trace_id.strip() if change == "normalized_trace" else trace_id),
    )
    transaction = SimpleNamespace(
        get_by_wp_id=AsyncMock(return_value=record),
        get_published_event=AsyncMock(return_value=None if change == "missing" else event),
        update_status=AsyncMock(return_value=True),
    )
    result = await requeue_reserved_retry(
        _decomposition_store(transaction), wp_id=123, expected_event_id=event.event_id, company_id=COMPANY_ID,
        write_target=WRITE_TARGET, requires_approval=change != "gate_downgrade",
        validate_retry_payload=InputValidator(max_payload_bytes=512).validate,
    )
    if change is not None:
        assert result is None
        transaction.update_status.assert_not_awaited()
        transaction.stage_event.assert_not_awaited()
        transaction.commit.assert_not_awaited()
        return

    transaction.stage_event.assert_awaited_once()
    (replacement,) = transaction.stage_event.await_args.args
    assert result == replacement.event_id != event.event_id
    assert replacement.payload == event.payload
    assert replacement.metadata == event.metadata
    transaction.update_status.assert_awaited_once_with(
        123, "failed", decompose_result={**record.decompose_result, "retry_event_id": result},
    )
    transaction.commit.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "native"),
    [
        ("pending", False),
        ("writing", False),
        ("approved", False),
        ("write_failed", False),
        ("failed", True),
        ("rejected", True),
    ],
)
async def test_handle_decompose_preserves_records_that_block_replay(status, native):
    decompose_service = MagicMock()
    decompose_service.decompose = AsyncMock()
    orchestrator = DecompositionOrchestrator(
        validate_retry_payload=InputValidator().validate,
        db_manager=_db_manager_with_session(),
        op_writer=MagicMock(),
        decompose_service=decompose_service,
        push_service=MagicMock(),
        create_event_fn=MagicMock(),
        event_publisher=MagicMock(),
        outbox_store=_outbox_store(),
    )
    repo = MagicMock()
    repo.get_by_wp_id = AsyncMock(return_value=_decomposition_record(status, native=native))
    repo.delete_by_wp_id = AsyncMock()
    orchestrator._decomposition_store = _decomposition_store(repo)

    event = Event.create(
        event_type=EventTypes.SYNC_TASK_NEEDS_DECOMPOSE,
        source_agent="sync-module",
        payload={
            "wp_id": 123,
            "project_id": 456,
            "subject": "Split feature",
            "wp_type": "Feature",
        },
    )

    result = await orchestrator.handle_decompose(event)

    assert result == []
    repo.delete_by_wp_id.assert_not_awaited()
    repo.commit.assert_not_awaited()
    repo.stage_event.assert_not_awaited()
    decompose_service.decompose.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["removed", "reserved", "replaced"])
async def test_failed_intake_preserves_a_changed_record(change):
    record = _decomposition_record("failed")
    record.wp_id, record.project_id = 321, 654

    async def current(wp_id, *, for_update=False):
        if for_update:
            if change == "removed":
                return None
            if change == "reserved":
                record.decompose_result = {"retry_event_id": "evt_new"}
            else:
                record.status = "pending"
        return record

    repo = AsyncMock()
    repo.get_by_wp_id.side_effect = current
    repo.delete_by_wp_id.side_effect = AssertionError("Changed proposals must survive intake")
    service = AsyncMock()
    workflow, _ = _request_workflow(
        store=_decomposition_store(repo), decompose_service=service, create_event_fn=_create_event,
    )

    assert await workflow.handle_decompose(_delivery_event()) == []
    service.decompose.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("save_outcome", ["committed", "update_failed", "commit_failed"])
@pytest.mark.parametrize(
    ("wp_type", "error_code", "message"),
    [
        (
            "Feature",
            "pm.decomposition_failed",
            "Decomposition could not generate a plan. Check the decomposition service.",
        ),
        (
            "Task",
            "pm.task_detail_check_failed",
            "Task detail could not be checked. Check the decomposition service.",
        ),
    ],
)
async def test_handle_decompose_failure_keeps_safe_evidence(
    wp_type, error_code, message, save_outcome
):
    private_input = "customer@example.test"
    provider_body = "provider-body-marker"
    decompose_service = MagicMock()
    decompose_service.decompose = AsyncMock(side_effect=DecomposeError(provider_body))
    decompose_service.check_task_detail = AsyncMock(side_effect=DecomposeError(provider_body))
    messenger = MagicMock(send_message=AsyncMock(side_effect=RuntimeError(provider_body)))
    push_service = PushService(
        messenger, config=PJMCoreConfig(decompose_notify_open_id="oc_test")
    )
    create_event = MagicMock(side_effect=_create_event)
    event_publisher = MagicMock()
    outbox_store = _outbox_store()
    orchestrator = DecompositionOrchestrator(
        validate_retry_payload=InputValidator().validate,
        db_manager=_db_manager_with_session(),
        op_writer=MagicMock(),
        decompose_service=decompose_service,
        push_service=push_service,
        create_event_fn=create_event,
        event_publisher=event_publisher,
        outbox_store=outbox_store,
    )
    repo = MagicMock()
    repo.get_by_wp_id = AsyncMock(return_value=None)
    repo.create = AsyncMock()
    repo.update_status = AsyncMock(return_value=save_outcome != "update_failed")
    orchestrator._decomposition_store = _decomposition_store(repo)
    if save_outcome == "commit_failed":
        repo.commit.side_effect = RuntimeError(provider_body)

    event = Event.create(
        event_type=EventTypes.SYNC_TASK_NEEDS_DECOMPOSE,
        source_agent="sync-module",
        payload={
            "wp_id": 123,
            "project_id": 456,
            "subject": private_input,
            "wp_type": wp_type,
        },
        trace_id="trace_decompose",
    )

    with (
        patch("agents.pjm_agent.core.decomposition_request_workflow.logger") as workflow_logger,
        patch("agents.pjm_agent.core.push_service.logger") as push_logger,
    ):
        result = await orchestrator.handle_decompose(event)

    evidence = repo.create.await_args.kwargs["decompose_result"]
    assert evidence == {"error": message, "error_code": error_code}
    repo.update_status.assert_awaited_once_with(123, "failed")
    if save_outcome == "update_failed":
        repo.commit.assert_not_awaited()
    else:
        repo.commit.assert_awaited_once()
    assert workflow_logger.error.call_count == (1 if save_outcome == "committed" else 2)
    assert all(
        call.kwargs["trace_id"] == "trace_decompose"
        for call in workflow_logger.error.call_args_list
    )
    repo.stage_event.assert_not_awaited()
    outbox_store.add.assert_not_awaited()
    event_publisher.publish.assert_not_called()
    if wp_type == "Feature" and save_outcome == "committed":
        (completion,) = result
        assert completion.event_type == EventTypes.PM_DECOMPOSE_COMPLETED
        assert completion.metadata.trace_id == "trace_decompose"
        assert completion.payload == {
            "wp_id": 123,
            "status": "failed",
            "user_story_count": 0,
            "task_count": 0,
        }
    else:
        assert result == []
        create_event.assert_not_called()
    if wp_type == "Feature":
        messenger.send_message.assert_awaited_once()
        content = messenger.send_message.await_args.kwargs["content"]
        assert message in content
        assert "#123" in content
        push_logger.error.assert_called_once()
    else:
        messenger.send_message.assert_not_awaited()

    outputs = repr(
        (evidence, result, messenger.mock_calls, workflow_logger.mock_calls, push_logger.mock_calls)
    )
    assert private_input not in outputs
    assert provider_body not in outputs


@pytest.mark.asyncio
async def test_delivery_company_mismatch_is_rejected_before_decomposition():
    store = MagicMock()
    decompose_service = MagicMock()
    decompose_service.decompose = AsyncMock()
    workflow, _ = _request_workflow(
        store=store,
        decompose_service=decompose_service,
        create_event_fn=MagicMock(),
    )

    with pytest.raises(ValueError, match="delivery_handoff_company_mismatch"):
        await workflow.handle_decompose(_delivery_event(company_id="cmp_unexpected_company"))

    decompose_service.decompose.assert_not_awaited()
    store.transaction.assert_not_called()


@pytest.mark.asyncio
async def test_delivery_context_and_trace_survive_persistence_and_approved_dev_handoff():
    transaction = _MutableDecompositionTransaction()
    store = _mutable_decomposition_store(transaction)
    decompose_service = MagicMock()
    decompose_service.decompose = AsyncMock(return_value=_wbs_result())
    messenger = MagicMock()
    messenger.send_card = AsyncMock()
    request_workflow, card_renderer = _request_workflow(
        store=store,
        decompose_service=decompose_service,
        create_event_fn=_create_event,
        messenger=messenger,
    )

    inbound_event = _delivery_event()
    request_events = await request_workflow.handle_decompose(inbound_event)

    persisted_context = transaction.record.decompose_result["delivery_context"]
    assert persisted_context == {
        "company_id": "cmp_pjm_delivery",
        "requirement_id": "req_synthetic_001",
        "requirement_hash": "a" * 64,
        "goal_id": "goal_synthetic_001",
        "work_item_id": "work_synthetic_001",
        "trace_id": "trace-rm-pjm",
        "handoff_event_id": inbound_event.event_id,
    }
    assert transaction.record.status == "pending"
    assert len(request_events) == 1
    assert request_events[0].event_type == EventTypes.PM_DECOMPOSE_COMPLETED
    assert request_events[0].metadata.trace_id == "trace-rm-pjm"
    messenger.send_card.assert_awaited_once()
    card_renderer.build_decomposition_approval_card.assert_called_once()

    async def run(**kwargs):
        assert not transaction.active
        assert transaction.completed
        assert transaction.record.status == "writing"
        assert kwargs["wbs_result"] == transaction.record.decompose_result
        assert kwargs["wbs_result"]["delivery_context"] == persisted_context
        assert kwargs["wbs_result"]["proposal_trace_id"] == "trace-rm-pjm"
        assert kwargs["wbs_result"]["openproject_write"] == {
            "confirmed_ids": [], "pending_marker": None,
        }
        assert kwargs["record_id"] == transaction.record.id
        assert kwargs["approved_by"] == "human:pm"
        return {"success": True}, ()

    writer = SimpleNamespace(run=AsyncMock(side_effect=run))
    approval = _approval_workflow(transaction, writer=writer)
    proposal_id = transaction.record.decompose_result["proposal_id"]
    assert card_renderer.build_decomposition_approval_card.call_args.kwargs["wbs_result"][
        "proposal_id"
    ] == proposal_id
    approved = await approval.approve_decomposition(321, "human:pm", proposal_id=proposal_id)

    assert approved.response["success"]
    writer.run.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("trace_id", "receipt_trace"),
    [
        pytest.param(None, None, id="absent"),
        pytest.param("", None, id="empty"),
        pytest.param(" \t ", "", id="blank"),
        pytest.param("\u00a0trace-rm-pjm\u00a0", "trace-rm-pjm", id="nbsp-padded"),
        pytest.param("trace-rm-pjm", "trace-rm-pjm", id="canonical"),
        pytest.param("x" * 64, "x" * 64, id="maximum"),
        pytest.param("\x1ctrace\x1c", "\x1ctrace\x1c", id="record-separator"),
    ],
)
async def test_failed_handoff_retry_preserves_raw_trace_and_approval_receipt(trace_id, receipt_trace):
    transaction = _MutableDecompositionTransaction()
    store = _mutable_decomposition_store(transaction)
    gate = MagicMock(enabled=True, enforced=True)
    gate.request_approval_once = AsyncMock(side_effect=lambda request: request)
    decompose = AsyncMock(side_effect=[DecomposeError("Synthetic failure"), _wbs_result()])
    request, _ = _request_workflow(
        store=store, create_event_fn=_create_event, decompose_service=SimpleNamespace(decompose=decompose),
        gate=gate,
    )
    request._push.send_decompose_failure = AsyncMock()
    recovery = DecompositionRecoveryWorkflow(
        decomposition_store=store,
        op_client=SimpleNamespace(get_work_package=AsyncMock(return_value={"subject": "Retry"})),
        approval_workflow=_approval_workflow(transaction, gate=gate), request_workflow=request,
        validate_retry_payload=InputValidator().validate, company_id=COMPANY_ID, write_target=WRITE_TARGET,
        requires_approval=True,
    )
    await request.handle_decompose(_delivery_event(trace_id=trace_id))
    assert transaction.record.status == "failed"
    (staged,) = (await recovery.retry_decompose(321)).staged_events
    retry = staged.event
    assert retry.metadata.trace_id == trace_id
    if trace_id != receipt_trace:
        changed = retry.model_copy(update={"metadata": EventMetadata(trace_id=receipt_trace)})
        with pytest.raises(RetryableEventError, match="retry scope does not match"):
            await request.handle_decompose(changed)
        decompose.assert_awaited_once()
        gate.request_approval_once.assert_not_awaited()

    (pending,) = await request.handle_decompose(retry)
    assert pending.payload["status"] == transaction.record.status == "pending"
    assert pending.metadata.trace_id == trace_id
    plan = transaction.record.decompose_result
    assert plan["delivery_context"]["trace_id"] == trace_id
    assert "retry_event_id" not in plan
    gate.request_approval_once.assert_awaited_once()
    (receipt,) = gate.request_approval_once.await_args.args
    assert receipt.trace_id == receipt_trace
    assert plan["control_plane_approval_id"] == receipt.approval_id


@pytest.mark.asyncio
async def test_delivery_persistence_failure_prevents_approval_card_and_success_event():
    transaction = _MutableDecompositionTransaction(fail_create=True)
    store = _mutable_decomposition_store(transaction)
    decompose_service = MagicMock()
    decompose_service.decompose = AsyncMock(return_value=_wbs_result())
    messenger = MagicMock()
    messenger.send_card = AsyncMock()
    create_event_fn = MagicMock()
    workflow, card_renderer = _request_workflow(
        store=store,
        decompose_service=decompose_service,
        create_event_fn=create_event_fn,
        messenger=messenger,
    )

    with pytest.raises(RuntimeError, match="synthetic decomposition persistence failure"):
        await workflow.handle_decompose(_delivery_event())

    create_event_fn.assert_not_called()
    messenger.send_card.assert_not_awaited()
    card_renderer.build_decomposition_approval_card.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["failed", "rejected"])
@pytest.mark.parametrize(
    ("subject", "raw_description", "context", "expected_description"),
    [
        ("Split feature", "Break it down", {}, "Break it down"),
        ("Split feature", None, {}, ""),
        ("Split feature", False, {}, None),
        ("Split feature", 0, {}, None),
        ("Split feature", {}, {}, None),
        ({}, "Break it down", {}, None),
        ("Split feature", "Valid", {"goal_id": "goal_1"}, "Valid"),
    ],
)
async def test_retry_decompose_requeues_legacy_recoverable_records(
    status, subject, raw_description, context, expected_description
):
    op_client = MagicMock()
    op_client.get_work_package = AsyncMock(
        return_value={
            "subject": subject,
            "description": {"raw": raw_description},
            "_links": {
                "type": {"title": "Feature"},
                "project": {"title": "Cell"},
                "assignee": {"title": "Alice"},
            },
        }
    )
    event_publisher = MagicMock()
    event_publisher.publish = AsyncMock()
    outbox_store = _outbox_store()
    orchestrator = DecompositionOrchestrator(
        validate_retry_payload=InputValidator().validate,
        db_manager=_db_manager_with_session(),
        op_writer=MagicMock(write_target=WRITE_TARGET),
        decompose_service=MagicMock(),
        push_service=MagicMock(),
        create_event_fn=MagicMock(),
        event_publisher=event_publisher,
        op_client=op_client,
        approval_gate=MagicMock(enabled=True, enforced=False),
        outbox_store=outbox_store,
        config=PJMCoreConfig(company_id=COMPANY_ID),
    )
    orchestrator._mark_pjm_event_published = AsyncMock()
    orchestrator._mark_pjm_event_failed = AsyncMock()
    repo = MagicMock()
    record = _decomposition_record(status)
    if context:
        record.decompose_result["delivery_context"] = context
    original_result = dict(record.decompose_result)
    repo.get_by_wp_id = AsyncMock(return_value=record)

    async def update_status(_wp_id, new_status, *, decompose_result=None):
        record.status = new_status
        record.decompose_result = decompose_result
        return True

    repo.update_status = AsyncMock(side_effect=update_status)
    repo.delete_by_wp_id = AsyncMock(return_value=True)
    orchestrator._decomposition_store = _decomposition_store(repo)

    result = await orchestrator.retry_decompose(123)

    if expected_description is None:
        assert result["error"]
        assert result["error_code"]
        op_client.get_work_package.assert_awaited_once_with(123)
        assert record.status == status
        assert record.decompose_result == original_result
        repo.delete_by_wp_id.assert_not_awaited()
        repo.stage_event.assert_not_awaited()
        repo.update_status.assert_not_awaited()
        repo.commit.assert_not_awaited()
        event_publisher.publish.assert_not_awaited()
        return

    assert result == {"status": "retrying", "wp_id": 123}
    duplicate = await orchestrator.retry_decompose(123)
    assert duplicate["error_code"] == "decomposition_retry_pending"
    op_client.get_work_package.assert_awaited_once_with(123)
    assert record.status == status
    assert record.decompose_result == original_result | {
        "retry_event_id": repo.stage_event.await_args.args[0].event_id,
        "retry_scope": RETRY_SCOPE,
    }
    assert record.decompose_result["retry_scope"]["requires_approval"] is True
    repo.delete_by_wp_id.assert_not_awaited()
    repo.stage_event.assert_awaited_once()
    event_publisher.publish.assert_awaited_once()
    published = event_publisher.publish.await_args.args[0]
    assert published.event_type == EventTypes.SYNC_TASK_NEEDS_DECOMPOSE
    payload = DecomposePayload.model_validate(published.payload)
    assert payload.company_id == COMPANY_ID
    assert payload.subject == subject
    assert payload.description == expected_description
    assert payload.assignee_id == 789
    assert payload.goal_id == context.get("goal_id")
    orchestrator._mark_pjm_event_published.assert_awaited_once_with(published)
    orchestrator._mark_pjm_event_failed.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("after_provider_read", [False, True], ids=["initial", "recheck"])
@pytest.mark.parametrize(
    ("status", "native", "saved_result"),
    [
        ("pending", False, None),
        ("writing", False, None),
        ("write_failed", False, None),
        ("approved", False, None),
        ("failed", True, None),
        ("rejected", True, None),
        ("write_failed", True, None),
        pytest.param("failed", False, {"retry_proposal": {"handoff_event_id": "evt_old"}}, id="failed-orphan"),
        pytest.param("rejected", False, {"retry_proposal": {"handoff_event_id": "evt_old"}}, id="rejected-orphan"),
        pytest.param("failed", False, {"delivery_context": {"company_id": "cmp_other"}}, id="context-company"),
        pytest.param("failed", False, {"proposal_scope": {"company_id": "cmp_other"}}, id="scope-company"),
        *(
            pytest.param("failed", False, {"proposal_scope": {key: 999}}, id=f"scope-{key}")
            for key in ("wp_id", "project_id", "assignee_id")
        ),
        *(
            pytest.param(status, False, {"proposal_scope": {"write_target": "b" * 64}}, id=f"{status}-scope-target")
            for status in ("failed", "rejected")
        ),
        *(
            pytest.param("failed", False, {
                "delivery_context": {key: "original"}, "proposal_lineage": {key: "other"},
            }, id=f"lineage-{key}")
            for key in ("goal_id", "work_item_id")
        ),
        pytest.param("failed", False, {
            "delivery_context": {"trace_id": "trace_original"}, "proposal_trace_id": "trace_other",
        }, id="conflicting-traces"),
        *(
            pytest.param("failed", False, {"delivery_context": {key: value}}, id=f"{kind}-{key}")
            for key, canonical in (
                ("company_id", COMPANY_ID), ("goal_id", "goal_1"), ("work_item_id", "work_1"),
            )
            for kind, value in (("noncanonical", f" {canonical} "), ("overlong", canonical.ljust(49, "x")))
        ),
        pytest.param("failed", False, {"delivery_context": {"trace_id": "t" * 65}}, id="overlong-trace"),
        pytest.param("failed", False, {"proposal_lineage": {"run_id": " run "}}, id="noncanonical-run"),
        pytest.param("failed", False, {"proposal_lineage": {"run_id": "r" * 49}}, id="overlong-run"),
        pytest.param("failed", False, ["invalid"], id="malformed-result"),
        *(
            pytest.param("failed", False, {key: []}, id=f"malformed-{key}")
            for key in ("delivery_context", "proposal_scope", "proposal_lineage")
        ),
        pytest.param("failed", False, {"delivery_context": {"native_intake": {}}}, id="empty-native-intake"),
        *(pytest.param("failed", False, {key: None}, id=key) for key in _NATIVE_RETRY_MARKERS),
    ],
)
async def test_retry_decompose_checks_status_and_lineage_twice(status, native, saved_result, after_provider_read):
    record = _decomposition_record(status, native=native)
    if saved_result is not None:
        record.decompose_result = saved_result
    if status == "pending":
        record.decompose_result["proposal_id"] = "current"
    original_result = deepcopy(record.decompose_result)
    target_mismatch = isinstance(saved_result, dict) and saved_result.get("proposal_scope") == {
        "write_target": "b" * 64,
    }
    initial_record = _decomposition_record(status if target_mismatch else "failed")
    if target_mismatch:
        initial_record.decompose_result["proposal_scope"] = {"write_target": WRITE_TARGET}
    snapshots = [initial_record if after_provider_read else record, record]
    repo = MagicMock(
        get_by_wp_id=AsyncMock(side_effect=snapshots),
        delete_by_wp_id=AsyncMock(), update_status=AsyncMock(return_value=True),
    )
    fetch = AsyncMock(return_value={"subject": "Split feature"})
    publish = AsyncMock()
    orchestrator = DecompositionOrchestrator(
        validate_retry_payload=InputValidator().validate,
        db_manager=MagicMock(),
        op_writer=MagicMock(write_target=WRITE_TARGET),
        decompose_service=MagicMock(),
        push_service=MagicMock(),
        create_event_fn=MagicMock(),
        event_publisher=MagicMock(publish=publish),
        op_client=MagicMock(get_work_package=fetch),
        approval_gate=MagicMock(enabled=True, enforced=False),
        decomposition_store=_decomposition_store(repo),
        config=PJMCoreConfig(company_id=COMPANY_ID),
    )

    result = await orchestrator.retry_decompose(123)

    if target_mismatch:
        assert result["error_code"] == "decomposition_proposal_invalid"
    elif saved_result is not None:
        assert result["error_code"]
    elif native:
        assert result["error_code"] == "native_intake_reconciliation_required"
    elif status in {"writing", "write_failed"} and not after_provider_read:
        assert result["error_code"] == "openproject_reconciliation_required"
    else:
        assert result["error_code"] == "pm.decomposition_retry_not_allowed"
    if saved_result is None:
        assert result["status"] == status
    assert record.status == status
    assert record.decompose_result == original_result
    assert fetch.await_count == int(after_provider_read)
    if after_provider_read:
        repo.get_by_wp_id.assert_awaited_with(123, for_update=True)
    repo.delete_by_wp_id.assert_not_awaited()
    repo.update_status.assert_not_awaited()
    repo.stage_event.assert_not_awaited()
    repo.commit.assert_not_awaited()
    publish.assert_not_awaited()


@pytest.mark.asyncio
async def test_retry_decompose_requires_wp_id_error_code():
    orchestrator = DecompositionOrchestrator(
        validate_retry_payload=InputValidator().validate,
        db_manager=MagicMock(),
        op_writer=MagicMock(),
        decompose_service=MagicMock(),
        push_service=MagicMock(),
        create_event_fn=MagicMock(),
        event_publisher=MagicMock(),
    )

    result = await orchestrator.retry_decompose(0)

    assert result == {
        "error": "wp_id is required",
        "error_code": "wp_id_required",
    }


@pytest.mark.asyncio
async def test_retry_decompose_missing_record_error_code():
    orchestrator = DecompositionOrchestrator(
        validate_retry_payload=InputValidator().validate,
        db_manager=_db_manager_with_session(),
        op_writer=MagicMock(),
        decompose_service=MagicMock(),
        push_service=MagicMock(),
        create_event_fn=MagicMock(),
        event_publisher=MagicMock(),
        outbox_store=_outbox_store(),
    )
    repo = MagicMock()
    repo.get_by_wp_id = AsyncMock(return_value=None)
    orchestrator._decomposition_store = _decomposition_store(repo)

    result = await orchestrator.retry_decompose(123)

    assert result == {
        "error": "record not found",
        "error_code": "pm.decomposition_not_found",
    }


@pytest.mark.asyncio
async def test_approve_decomposition_publishes_only_committed_worker_events(monkeypatch):
    transaction = _MutableDecompositionTransaction()
    plan = await _bound_proposal(transaction)
    event = _create_event(
        EventTypes.PM_DECOMPOSE_COMPLETED,
        {"wp_id": 321, "status": "approved", "user_story_count": 1, "task_count": 1},
    )
    outcome = {"success": True, "subject": "Split feature", "story_count": 1, "task_count": 1}
    approval = _approval_workflow(
        transaction, writer=SimpleNamespace(run=AsyncMock(return_value=(outcome, (event,))))
    )
    event_publisher = MagicMock(publish=AsyncMock(return_value=True))
    outbox_store = _outbox_store()
    orchestrator = DecompositionOrchestrator(
        validate_retry_payload=InputValidator().validate,
        db_manager=MagicMock(),
        op_writer=MagicMock(),
        decompose_service=MagicMock(),
        push_service=MagicMock(),
        create_event_fn=_create_event,
        event_publisher=event_publisher,
        outbox_store=outbox_store,
    )
    monkeypatch.setattr(orchestrator, "_approval_workflow", lambda: approval)

    result = await orchestrator.approve_decomposition(321, "human:pm", proposal_id=plan["proposal_id"])

    assert result == outcome
    event_publisher.publish.assert_awaited_once_with(event)
    outbox_store.mark_published.assert_awaited_once_with(event.event_id)
    outbox_store.mark_failed.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "expected_status"),
    [
        ("foreign_company", "reconciliation_required"),
        ("wrong_action", "reconciliation_required"),
        ("changed_wbs", "reconciliation_required"),
        ("expired", "reconciliation_required"),
        ("rejected", "rejected"),
        ("legacy_pending", "reconciliation_required"),
        ("legacy_approved", "reconciliation_required"),
        ("legacy_released", "released"),
        ("unbound_default_types", "ready_for_release"),
        ("bound_configured_types", "ready_for_release"),
        ("marked_reviewed", "ready_for_release"),
        ("marked_naive_expired", "reconciliation_required"),
        ("marked_naive_unexpired", "ready_for_release"),
        ("marked_missing_review", "reconciliation_required"),
        ("marked_malformed_review", "reconciliation_required"),
        ("marked_changed_review", "reconciliation_required"),
        ("marked_unmatched_review_hash", "reconciliation_required"),
        ("marked_missing_confirmed_hash", "reconciliation_required"),
        ("marked_malformed_confirmed_hash", "reconciliation_required"),
        ("marked_unmatched_confirmed_hash", "reconciliation_required"),
        ("marked_unsupported_version", "reconciliation_required"),
        ("unbound_configured_types", "reconciliation_required"),
        ("changed_write_target", "reconciliation_required"),
        ("tampered_write_target", "reconciliation_required"),
        ("long_child_title", "reconciliation_required"),
        ("flat_task_with_children", "reconciliation_required"),
    ],
)
async def test_native_release_requires_matching_approval_and_preserves_old_rows(
    scenario, expected_status, monkeypatch,
):
    transaction = _MutableDecompositionTransaction()
    result = {
        **_wbs_result().model_dump(mode="json"),
        "delivery_context": {
            "company_id": "cmp_native",
            "goal_id": "goal_native",
            "work_item_id": "work_native",
            "requirement_id": "req_native",
            "requirement_hash": "1" * 64,
            "trace_id": "trace_native",
            "handoff_event_id": "evt_" + "0" * 26,
            "native_intake": {
                "control_plane_run_id": "run_intake",
                "native_request_hash": "2" * 64,
            },
        },
        "control_plane_approval_id": "appr_native",
    }
    if scenario == "changed_write_target":
        result["native_write_target"] = "b" * 64
    if scenario == "long_child_title":
        result["subtasks"][0]["children"][0]["subject"] = "x" * 201
    if scenario == "flat_task_with_children":
        result["type"] = "task_refinement"
        result["subtasks"][0]["estimated_hours"] = 4
    if scenario == "bound_configured_types":
        result["native_write_target"] = WRITE_TARGET
    if scenario.startswith("marked_"):
        result["native_write_target"] = WRITE_TARGET
        result["native_wbs_review_version"] = 2 if scenario == "marked_unsupported_version" else 1
    if scenario == "legacy_released":
        claim = {"delivery_run_id": "run_delivery", "wbs_approval_id": "appr_native"}
        result["native_delivery_claim"] = claim
        result["native_delivery_release"] = {
            "event_id": "evt_" + "1" * 26,
            "payload": {
                "wp_id": 321,
                "delivery_context": {**result["delivery_context"], "project_id": 654, **claim},
                "tasks": [{"id": 801}],
            },
        }
    await transaction.create(wp_id=321, project_id=654, decompose_result=result)
    approval = ApprovalRequest(
        approval_id="appr_native",
        company_id="cmp_foreign" if scenario == "foreign_company" else "cmp_native",
        category=ApprovalCategory.CUSTOMER,
        status=ApprovalStatus.REJECTED if scenario == "rejected" else ApprovalStatus.APPROVED,
        requested_by="agent:pjm-agent",
        source_agent_id="pjm-agent",
        proposed_action=(
            "Another sensitive action" if scenario == "wrong_action"
            else "Write approved decomposition for OP WP#321"
        ),
        reason="Review the export changes",
        risk="Creates work packages",
        rollback_note="Remove the created work packages",
        affected_resources=wbs_approval_resources(654, 321, result),
        run_id="run_intake",
        work_item_id="work_native",
        goal_id="goal_native",
        trace_id="trace_native",
        resolved_by="human:operator",
        resolved_at=datetime.now(UTC),
        expires_at=datetime.now(UTC) - timedelta(seconds=1) if scenario == "expired" else None,
    )
    if scenario.startswith("marked_"):
        digest = approval.affected_resources[2].removeprefix("pjm:wbs:sha256:")
        review = {
            "version": 1,
            "project_id": 654,
            "parent_wp_id": 321,
            "intent_hash": digest,
            "stories": [
                {
                    "subject": "Implement export",
                    "estimated_hours": 16,
                    "tasks": [{"subject": "Add endpoint", "estimated_hours": 4}],
                },
            ],
        }
        approval.metadata = {"native_wbs_review": review, "reviewed_intent_hash": digest}
        if scenario == "marked_missing_review":
            del approval.metadata["native_wbs_review"]
        if scenario == "marked_malformed_review":
            review["stories"][0]["tasks"][0]["estimated_hours"] = 4.0
        if scenario == "marked_changed_review":
            review["stories"][0]["tasks"][0]["subject"] = "Create endpoint"
        if scenario == "marked_unmatched_review_hash":
            review["intent_hash"] = "f" * 64
        if scenario == "marked_missing_confirmed_hash":
            del approval.metadata["reviewed_intent_hash"]
        if scenario == "marked_malformed_confirmed_hash":
            approval.metadata["reviewed_intent_hash"] = [digest]
        if scenario == "marked_unmatched_confirmed_hash":
            approval.metadata["reviewed_intent_hash"] = "f" * 64
    if scenario == "changed_wbs":
        result["subtasks"][0]["children"][0]["subject"] = "Unreviewed change"
    if scenario == "legacy_pending":
        approval.affected_resources.pop()
    if scenario == "tampered_write_target":
        result["native_write_target"] = WRITE_TARGET
    if scenario in {"legacy_approved", "legacy_released"}:
        transaction.record.status = "approved"
        result["native_write"] = {
            "story_ids": [504],
            "task_ids": [801],
            "requires_reconciliation": False,
        }
    workflow = DecompositionApprovalWorkflow(
        decomposition_store=_mutable_decomposition_store(transaction),
        approval_gate=MagicMock(get_sensitive_action_approval=AsyncMock(return_value=approval)),
        op_writer=MagicMock(
            write_wbs=AsyncMock(
                return_value={
                    "stories_created": 1,
                    "tasks_created": 1,
                    "story_ids": [504],
                    "written_tasks": [{"id": 801, "title": "Add endpoint"}],
                }
            ),
            uses_default_types=scenario not in {
                "legacy_released", "unbound_configured_types", "bound_configured_types",
            },
        ),
        push_service=MagicMock(),
        create_event_fn=_create_event,
        write_workflow=MagicMock(),
        company_id=COMPANY_ID,
        write_target=WRITE_TARGET,
    )
    scope = NativeDeliveryScope("cmp_native", "goal_native", "work_native", "run_intake")
    release = NativeDeliveryRelease(scope, "run_delivery", "appr_native")
    naive_expiry = {
        "marked_naive_expired": (-1, "EST5"),
        "marked_naive_unexpired": (1, "CET-1"),
    }.get(scenario)
    with ExitStack() as cleanup:
        if naive_expiry is not None:
            minutes, timezone = naive_expiry
            expiry = datetime.now(UTC) + timedelta(minutes=minutes)
            approval.expires_at = expiry.replace(tzinfo=None)
            # Restore TZ before refreshing the process timezone.
            cleanup.callback(time.tzset)
            cleanup.enter_context(monkeypatch.context()).setenv("TZ", timezone)
            time.tzset()
        status = await workflow.get_native_delivery(321, scope)
        if expected_status == "ready_for_release":
            outcome = await workflow.approve_decomposition(321, "", release=release)
            assert outcome.response["status"] == "released"
            assert outcome.response["child_wp_ids"] == [801]
            workflow._op_writer.write_wbs.assert_awaited_once()
            assert [event.event_type for event in transaction.staged_events] == [
                EventTypes.PM_DECOMPOSE_COMPLETED,
                EventTypes.PM_TASKS_READY_FOR_DEV,
            ]
        elif scenario in {"legacy_approved", "legacy_released"}:
            outcome = await workflow.approve_decomposition(321, "", release=release)
            assert outcome.response == status
        else:
            with pytest.raises(NativeDeliveryConflict, match="wbs_approval_required"):
                await workflow.approve_decomposition(321, "", release=release)
    if expected_status != "ready_for_release":
        workflow._op_writer.write_wbs.assert_not_awaited()
        assert not transaction.staged_events
    if scenario.startswith("marked_") and expected_status == "reconciliation_required":
        assert transaction.record.status == "pending"
        assert "native_delivery_claim" not in transaction.record.decompose_result
    assert status["status"] == expected_status
    assert status["child_wp_ids"] == ([801] if scenario == "legacy_released" else [])
    assert status["dev_handoff_event_id"] == (
        "evt_" + "1" * 26 if scenario == "legacy_released" else None
    )


def _recorded_legacy_approval(plan, **updates):
    values = {
        "approval_id": "appr_pjm_1",
        "company_id": COMPANY_ID,
        "category": ApprovalCategory.CUSTOMER,
        "requested_by": "agent:pjm-agent",
        "source_agent_id": "pjm-agent",
        "proposed_action": "Write approved decomposition for OP WP#321",
        "reason": "Review the proposed decomposition",
        "risk": "Creates work packages",
        "rollback_note": "Remove the created work packages",
        "affected_resources": plan["proposal_resources"],
        "trace_id": plan["proposal_trace_id"],
        **plan["proposal_lineage"],
        **updates,
    }
    return ApprovalRequest(**values)


@pytest.mark.asyncio
async def test_invalid_saved_proposal_blocks_approval_and_allows_rejection():
    transaction = _MutableDecompositionTransaction()
    plan = await _bound_proposal(
        transaction, gated=True,
        plan={"type": "task_refinement", "summary": "Refine export", "subtasks": []},
    )
    read_approval = AsyncMock(return_value=_recorded_legacy_approval(plan))

    async def reject(_approval_id, *, resolved_by):
        read_approval.return_value = read_approval.return_value.model_copy(update={
            "status": ApprovalStatus.REJECTED,
            "resolved_by": resolved_by,
            "resolved_at": datetime.now(UTC),
        })

    gate = MagicMock(
        get_sensitive_action_approval=read_approval,
        approve_for_sensitive_action=AsyncMock(),
        reject_for_sensitive_action=AsyncMock(side_effect=reject),
    )
    writer = SimpleNamespace(run=AsyncMock())
    workflow = _approval_workflow(transaction, gate=gate, writer=writer)

    approval = await workflow.approve_decomposition(
        321, "human:reviewer", proposal_id=plan["proposal_id"]
    )

    gate.approve_for_sensitive_action.assert_not_awaited()
    read_approval.assert_not_awaited()
    assert approval.response["error_code"] == "decomposition_proposal_invalid"
    assert transaction.record.status == "pending"
    assert not transaction.completed
    assert not transaction.staged_events

    rejection = await workflow.reject_decomposition(
        321, "human:reviewer", proposal_id=plan["proposal_id"]
    )

    assert rejection.response == {"subject": "Refine export"}
    assert transaction.record.status == "rejected"
    assert transaction.completed
    assert [event.payload["status"] for event in transaction.staged_events] == ["rejected"]
    gate.reject_for_sensitive_action.assert_awaited_once_with("appr_pjm_1", resolved_by="human:reviewer")
    writer.run.assert_not_awaited()


@pytest.mark.asyncio
async def test_approval_reads_the_committed_actor_after_lost_resolution_ack():
    transaction = _MutableDecompositionTransaction()
    plan = await _bound_proposal(transaction, gated=True)
    pending = _recorded_legacy_approval(plan)
    approved = pending.model_copy(update={
        "status": ApprovalStatus.APPROVED,
        "resolved_by": "human:recorded",
        "resolved_at": datetime.now(UTC),
    })
    reads = iter((pending, approved, approved))

    async def read(_approval_id):
        assert not transaction.active
        return next(reads)

    async def resolve(_approval_id, *, resolved_by):
        assert not transaction.active
        assert resolved_by == "human:requested"
        raise RuntimeError("lost commit acknowledgement")

    gate = MagicMock(
        get_sensitive_action_approval=AsyncMock(side_effect=read),
        approve_for_sensitive_action=AsyncMock(side_effect=resolve),
    )

    async def run(**kwargs):
        assert not transaction.active
        assert transaction.completed
        assert transaction.record.approved_by == kwargs["approved_by"] == "human:recorded"
        assert transaction.record.status == "writing"
        return {"success": False, "status": "writing"}, ()

    writer = SimpleNamespace(run=AsyncMock(side_effect=run))
    workflow = _approval_workflow(transaction, gate=gate, writer=writer)
    result = await workflow.approve_decomposition(
        321, "human:requested", proposal_id=plan["proposal_id"]
    )

    assert result.response == {"success": False, "status": "writing"}
    assert gate.get_sensitive_action_approval.await_count == 2

    from agents.pjm_agent.core.decomposition_ports import DecompositionSnapshot

    resumed = await workflow.resume_legacy_write(DecompositionSnapshot.from_record(transaction.record))

    assert resumed.response == result.response
    assert gate.get_sensitive_action_approval.await_count == 3
    gate.approve_for_sensitive_action.assert_awaited_once()
    assert writer.run.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operator", "expected_reason"),
    [("human:recorded", "Split scope first"), ("human:requested", "")],
)
async def test_rejection_reason_requires_the_recorded_actor(operator, expected_reason):
    transaction = _MutableDecompositionTransaction()
    plan = await _bound_proposal(transaction, gated=True)
    recorded = _recorded_legacy_approval(
        plan,
        status=ApprovalStatus.REJECTED,
        resolved_by="human:recorded",
        resolved_at=datetime.now(UTC),
    )
    gate = MagicMock(
        get_sensitive_action_approval=AsyncMock(return_value=recorded),
        reject_for_sensitive_action=AsyncMock(),
    )
    workflow = _approval_workflow(transaction, gate=gate)

    result = await workflow.reject_decomposition(
        321, operator, reason="  Split scope first  ", proposal_id=plan["proposal_id"]
    )

    assert result.response == {"subject": plan["summary"]}
    assert transaction.record.status == "rejected"
    assert transaction.record.approved_by == recorded.resolved_by
    assert transaction.completed
    (event,) = transaction.staged_events
    assert event.event_type == EventTypes.PM_DECOMPOSE_COMPLETED
    assert event.payload["reason"] == expected_reason
    gate.reject_for_sensitive_action.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", [
    "company", "resources", "trace", "expired", "rejected", "missing_id", "unreadable",
    "changed_plan", "changed_target", "changed_assignee", "malformed_context", "enforced_after_intake",
])
async def test_approval_denies_mismatched_review_evidence(scenario):
    transaction = _MutableDecompositionTransaction()
    plan = await _bound_proposal(transaction, gated=scenario != "enforced_after_intake")
    approval = _recorded_legacy_approval(plan)
    read = AsyncMock(return_value=approval)
    gate = MagicMock(
        enforced=scenario == "enforced_after_intake",
        get_sensitive_action_approval=read,
        approve_for_sensitive_action=AsyncMock(),
    )
    write_target = WRITE_TARGET
    if scenario == "company":
        approval.company_id = "cmp_unrelated"
    elif scenario == "resources":
        approval.affected_resources = approval.affected_resources[:2]
    elif scenario == "trace":
        approval.trace_id = "unrelated-trace"
    elif scenario == "expired":
        approval.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    elif scenario == "rejected":
        approval.status = ApprovalStatus.REJECTED
        approval.resolved_by = "human:reviewer"
        approval.resolved_at = datetime.now(UTC)
    elif scenario == "missing_id":
        plan.pop("control_plane_approval_id")
    elif scenario == "unreadable":
        read.side_effect = RuntimeError("approval lookup failed")
    elif scenario == "changed_plan":
        plan["subtasks"][0]["children"][0]["subject"] = "Unreviewed substitution"
    elif scenario == "changed_target":
        write_target = "b" * 64
    elif scenario == "changed_assignee":
        transaction.record.assignee_id = 888
    elif scenario == "malformed_context":
        plan["delivery_context"] = ["unexpected value"]

    workflow = _approval_workflow(transaction, gate=gate, write_target=write_target)
    result = await workflow.approve_decomposition(321, "human:reviewer", proposal_id=plan["proposal_id"])

    assert result.response["error_code"] in {
        "control_plane_approval_required", "decomposition_proposal_invalid",
    }
    assert transaction.record.status == "pending"
    assert not transaction.staged_events
    read_count = 0 if scenario in {
        "missing_id", "changed_plan", "changed_target", "changed_assignee",
        "malformed_context", "enforced_after_intake",
    } else 1
    assert read.await_count == read_count
    gate.approve_for_sensitive_action.assert_not_awaited()
    workflow._write_workflow.run.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["approve_decomposition", "reject_decomposition"])
async def test_unpersisted_decision_creates_no_effects(operation):
    transaction = _MutableDecompositionTransaction()
    plan = await _bound_proposal(transaction)
    transaction.update_status = AsyncMock(return_value=False)
    workflow = _approval_workflow(transaction)

    result = await getattr(workflow, operation)(
        321, "human:reviewer", proposal_id=plan["proposal_id"]
    )

    assert result.response["error_code"] == "decomposition_proposal_changed"
    assert not transaction.staged_events
    assert not transaction.completed
    workflow._write_workflow.run.assert_not_awaited()


@pytest.mark.asyncio
async def test_task_refinement_persists_its_trace_and_proposal_before_card():
    transaction = _MutableDecompositionTransaction()
    store = _mutable_decomposition_store(transaction)
    decompose_service = SimpleNamespace(
        check_task_detail=AsyncMock(return_value=TaskCheckResult(
            detailed=False, reason="Needs steps",
            subtasks=[{"subject": "Draft the review", "estimated_hours": 3}],
        )),
    )

    async def send_card(**_kwargs):
        assert not transaction.active
        assert transaction.completed
        assert transaction.record.decompose_result["proposal_id"]

    messenger = SimpleNamespace(send_card=AsyncMock(side_effect=send_card))
    workflow, renderer = _request_workflow(
        store=store, create_event_fn=_create_event, decompose_service=decompose_service,
        messenger=messenger,
    )
    feature_event = _delivery_event()
    task_event = Event.create(
        event_type=feature_event.event_type,
        source_agent=feature_event.source_agent,
        payload={**feature_event.payload, "wp_type": "Task"},
        trace_id=feature_event.metadata.trace_id,
    )
    events = await workflow.handle_decompose(task_event)

    plan = transaction.record.decompose_result
    assert plan["type"] == "task_refinement"
    assert plan["proposal_trace_id"] == events[0].metadata.trace_id == task_event.metadata.trace_id
    assert plan["delivery_context"]["requirement_id"] == task_event.payload["requirement_id"]
    assert renderer.build_task_refinement_approval_card.call_args.kwargs[
        "proposal_id"
    ] == plan["proposal_id"]
    messenger.send_card.assert_awaited_once()

    transaction.record = None
    transaction.fail_create = True
    messenger.send_card.reset_mock()
    with pytest.raises(RuntimeError, match="synthetic decomposition persistence failure"):
        await workflow.handle_decompose(task_event)
    messenger.send_card.assert_not_awaited()


@pytest.mark.asyncio
async def test_historical_pending_review_retains_plan_and_cannot_reuse_old_approval():
    transaction = _MutableDecompositionTransaction()
    old = _wbs_result().model_dump()
    old["delivery_context"] = {
        "company_id": COMPANY_ID,
        "goal_id": "goal_old",
        "work_item_id": "work_old",
        "trace_id": "trace_old",
        "requirement_id": "req_old",
        "requirement_hash": "1" * 64,
        "handoff_event_id": "evt_old",
    }
    old["control_plane_approval_id"] = "appr_pjm_1"
    await transaction.create(wp_id=321, project_id=654, assignee_id=789, decompose_result=old)
    previous = _recorded_legacy_approval(
        {"proposal_resources": [], "proposal_trace_id": "trace_old", "proposal_lineage": {}},
        affected_resources=["openproject:project:654", "openproject:wp:321"],
        status=ApprovalStatus.APPROVED, resolved_by="human:previous",
        resolved_at=datetime.now(UTC),
    )

    async def read(approval_id):
        assert not transaction.active
        assert approval_id == previous.approval_id
        return previous

    async def request(**kwargs):
        assert not transaction.active
        assert kwargs["goal_id"] == "goal_old"
        assert kwargs["work_item_id"] == "work_old"
        assert kwargs["trace_id"] == "trace_old"
        return previous.model_copy(update={"approval_id": "appr_fresh"})

    gate = MagicMock(
        enabled=True, enforced=True,
        get_sensitive_action_approval=AsyncMock(side_effect=read),
        request_approval=AsyncMock(side_effect=request),
    )
    store = _mutable_decomposition_store(transaction)
    approval = _approval_workflow(transaction, gate=gate)
    workflow, _renderer = _request_workflow(
        store=store, create_event_fn=_create_event, decompose_service=MagicMock(), gate=gate,
    )
    recovery = DecompositionRecoveryWorkflow(
        decomposition_store=store, op_client=None,
        approval_workflow=approval, request_workflow=workflow,
        validate_retry_payload=InputValidator().validate,
        company_id=COMPANY_ID, write_target=WRITE_TARGET, requires_approval=True,
    )
    old_decision = await approval.approve_decomposition(321, "human:previous")
    assert old_decision.response["error_code"] == "decomposition_proposal_mismatch"

    result = await recovery.retry_decompose(321)

    current = transaction.record.decompose_result
    assert result.response == {"status": "pending", "wp_id": 321, "proposal_id": current["proposal_id"]}
    assert current["subtasks"] == old["subtasks"]
    assert current["delivery_context"] == old["delivery_context"]
    assert current["control_plane_approval_id"] == "appr_fresh"
    assert current["previous_approval_id"] == previous.approval_id
    resources = gate.request_approval.await_args.kwargs["affected_resources"]
    assert resources == current["proposal_resources"] == legacy_proposal_resources(654, 321, current)
    without_previous = {key: value for key, value in current.items() if key != "previous_approval_id"}
    assert resources != legacy_proposal_resources(654, 321, without_previous)
    assert transaction.record.approved_by is None
    assert not transaction.staged_events
    assert gate.get_sensitive_action_approval.await_count == 2
    gate.request_approval.assert_awaited_once()
    approval._write_workflow.run.assert_not_awaited()


async def test_native_decomposition_requests_review_of_the_ordered_write_plan():
    transaction = _MutableDecompositionTransaction()
    wbs = WBSResult(
        summary="Reviewed export delivery",
        subtasks=[
            {
                "subject": " Publish export ",
                "estimated_days": 2,
                "children": [
                    {"subject": "Write endpoint", "estimated_hours": 7},
                    {"subject": " Add contract test ", "estimated_hours": 3},
                ],
            },
            {
                "subject": "Check delivery",
                "estimated_days": 1,
                "children": [{"subject": "Read the export", "estimated_hours": 4}],
            },
        ],
    )
    gate = MagicMock(enforced=True)
    gate.request_approval = AsyncMock(
        return_value=SimpleNamespace(approval_id="appr_native", created_at=datetime.now(UTC))
    )
    workflow, _ = _request_workflow(
        store=_mutable_decomposition_store(transaction),
        decompose_service=MagicMock(decompose=AsyncMock(return_value=wbs)),
        create_event_fn=_create_event,
        gate=gate,
    )
    event = _delivery_event(
        native_intake={"control_plane_run_id": "run_intake", "native_request_hash": "2" * 64}
    )

    await workflow.handle_decompose(event)

    saved = transaction.record.decompose_result
    assert saved["native_write_target"] == WRITE_TARGET
    assert type(saved.get("native_wbs_review_version")) is int
    assert saved["native_wbs_review_version"] == 1
    assert saved["subtasks"] == wbs.model_dump()["subtasks"]
    assert set(saved) == set(wbs.model_dump()) | {
        "delivery_context",
        "native_write_target",
        "native_wbs_review_version",
        "approval_requested_at",
        "control_plane_approval_id",
    }
    gate.request_approval.assert_awaited_once()
    request = gate.request_approval.await_args.kwargs
    resources = request["affected_resources"]
    assert resources == wbs_approval_resources(654, 321, saved)
    digest = resources[2].removeprefix("pjm:wbs:sha256:")
    assert re.fullmatch(r"[0-9a-f]{64}", digest)
    assert resources == ["openproject:project:654", "openproject:wp:321", f"pjm:wbs:sha256:{digest}"]
    assert request["metadata"] == {
        "native_wbs_review": {
            "version": 1,
            "project_id": 654,
            "parent_wp_id": 321,
            "intent_hash": digest,
            "stories": [
                {
                    "subject": " Publish export ",
                    "estimated_hours": 16,
                    "tasks": [
                        {"subject": "Write endpoint", "estimated_hours": 7},
                        {"subject": " Add contract test ", "estimated_hours": 3},
                    ],
                },
                {
                    "subject": "Check delivery",
                    "estimated_hours": 8,
                    "tasks": [{"subject": "Read the export", "estimated_hours": 4}],
                },
            ],
        },
    }
    unmarked = {key: value for key, value in saved.items() if key != "native_wbs_review_version"}
    assert resources != wbs_approval_resources(654, 321, unmarked)
    tampered = {**saved, "native_write_target": "b" * 64}
    assert resources != wbs_approval_resources(654, 321, tampered)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("subject_length", "native", "expected_status"),
    [
        pytest.param(2000, True, "pending", id="native-2000"),
        pytest.param(2001, True, "failed", id="native-2001"),
        pytest.param(2001, False, "pending", id="legacy-2001"),
    ],
)
async def test_story_subject_limit_applies_to_native_review(
    subject_length, native, expected_status
):
    subject = "x" * subject_length
    wbs = _wbs_result()
    wbs.subtasks[0].subject = subject
    llm = MagicMock(complete=AsyncMock(return_value=wbs.model_dump_json()))
    gate = MagicMock(enabled=True, enforced=True)
    gate.request_approval = AsyncMock(
        return_value=SimpleNamespace(approval_id="appr_wbs", created_at=datetime.now(UTC))
    )
    transaction = _MutableDecompositionTransaction()
    op_writer = MagicMock(write_target=WRITE_TARGET)
    orchestrator = DecompositionOrchestrator(
        validate_retry_payload=InputValidator().validate,
        db_manager=MagicMock(),
        op_writer=op_writer,
        decompose_service=DecomposeService(llm),
        push_service=MagicMock(send_decompose_failure=AsyncMock()),
        create_event_fn=_create_event,
        event_publisher=MagicMock(),
        approval_gate=gate,
        decomposition_store=_mutable_decomposition_store(transaction),
        config=PJMCoreConfig(company_id=COMPANY_ID),
    )
    intake = {"control_plane_run_id": "run_intake", "native_request_hash": "2" * 64}
    event = _delivery_event(native_intake=intake if native else None)

    with patch(
        "agents.pjm_agent.core.decompose.resolve_agent_system_prompt",
        new=AsyncMock(return_value="Generate a work breakdown."),
    ):
        (completion,) = await orchestrator.handle_decompose(event)

    assert transaction.completed
    assert transaction.record.status == expected_status
    assert not op_writer.mock_calls
    assert completion.event_type == EventTypes.PM_DECOMPOSE_COMPLETED
    assert completion.metadata.trace_id == event.metadata.trace_id
    planned_count = int(expected_status == "pending")
    assert completion.payload == {
        "wp_id": 321,
        "status": expected_status,
        "user_story_count": planned_count,
        "task_count": planned_count,
    }
    saved = transaction.record.decompose_result
    if expected_status == "failed":
        gate.request_approval.assert_not_called()
        assert saved["error_code"] == "pm.decomposition_failed"
        assert saved["delivery_context"]["native_intake"] == intake
        assert "control_plane_approval_id" not in saved
        return

    assert saved["control_plane_approval_id"] == "appr_wbs"
    assert saved["subtasks"][0]["subject"] == subject
    gate.request_approval.assert_awaited_once()
    metadata = gate.request_approval.await_args.kwargs.get("metadata", {})
    if native:
        assert metadata["native_wbs_review"]["stories"][0]["subject"] == subject
    else:
        assert "native_wbs_review" not in metadata
        assert saved["proposal_id"]
