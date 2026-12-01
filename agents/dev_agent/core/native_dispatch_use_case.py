"""Send each native child workflow submission at most once per approved plan."""

from datetime import UTC, datetime
from typing import Any, Protocol

from pydantic import ValidationError

from shared.control_plane import ApprovalCategory
from shared.control_plane.models import ApprovalRequest, ApprovalStatus
from shared.core.identifiers import DevTaskId
from shared.schemas.event import Event, EventTypes
from shared.utils.logger import get_logger

from ..models.schemas import WorkflowPlan
from .domain.delivery_policy import DevDeliveryWorkflowPolicy
from .domain.lifecycle.task_lifecycle import AWAITING_APPROVAL, EXECUTING, PLANNING
from .domain.native_delivery import NativeChild, NativeChildAuthority, NativeDispatch
from .domain.task_values import RiskLevel
from .repositories import AmbiguousWorkflowLogError
from .unit_of_work_ports import DevUnitOfWorkFactory
from .workflow_execution_use_cases import DevForgeWorkflowClientPort, workflow_plan_hash

logger = get_logger("dev_agent.native_dispatch")


class NativeForgeWorkflowClientPort(DevForgeWorkflowClientPort, Protocol):
    async def get_status(self, workflow_id: str) -> dict[str, Any]: ...


class NativeApprovalPort(Protocol):
    async def get_sensitive_action_approval(self, approval_id: str) -> ApprovalRequest | None: ...


def approved_for_native_dispatch(
    approval: ApprovalRequest | None, child: NativeChild, task_id: DevTaskId, dispatch: NativeDispatch,
) -> bool:
    now = datetime.now(UTC)
    return bool(
        approval is not None
        and approval.approval_id == dispatch.approval_id
        and approval.status == ApprovalStatus.APPROVED
        and approval.category == ApprovalCategory.TECHNICAL
        and approval.source_agent_id == "dev-agent"
        and approval.requested_by == "agent:dev-agent"
        and approval.company_id == child.company_id
        and approval.goal_id == child.goal_id
        and approval.work_item_id == child.work_item_id
        and approval.run_id == child.delivery_run_id
        and approval.trace_id == child.trace_id
        and approval.proposed_action == f"Start high-risk AgentForge workflow for WP#{child.child_wp_id}"
        and approval.affected_resources == [
            f"dev_task:{task_id}", f"openproject:wp:{child.child_wp_id}", "agentforge:workflow",
        ]
        and approval.artifact_links == [f"sha256:{dispatch.plan_hash}"]
        and approval.resolved_by
        and approval.resolved_by != approval.requested_by
        and approval.resolved_at is not None
        and approval.created_at.astimezone(UTC) <= approval.resolved_at.astimezone(UTC) <= now
        and approval.expires_at is not None
        and now < approval.expires_at.astimezone(UTC)
    )


class NativeDispatchUseCase:
    def __init__(
        self, *, uow_factory: DevUnitOfWorkFactory,
        forge: NativeForgeWorkflowClientPort, approvals: NativeApprovalPort, native_authority: NativeChildAuthority | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._forge = forge
        self._approvals = approvals
        self._native_authority = native_authority

    async def reconcile(self) -> None:
        async with self._uow_factory() as uow:
            candidates = await uow.tasks.list_native_dispatch_tasks()
        for task in candidates:
            try:
                async with self._uow_factory() as uow:
                    if not await uow.tasks.mark_polled(
                        task.id, polled_at=datetime.now(UTC), expected_status=task.status,
                    ):
                        continue
                    await uow.commit()
                await self.advance(task.id)
            except Exception as exc:
                logger.warning("native_dispatch_pending_reconciliation", task_id=task.id, error_type=type(exc).__name__)

    async def advance(self, task_id: DevTaskId) -> None:
        async with self._uow_factory() as uow:
            task = await uow.tasks.lock_by_id(task_id)
            if task is None or task.status not in (PLANNING, AWAITING_APPROVAL):
                return
            try:
                child = NativeChild.model_validate(task.native_child)
                current = NativeDispatch.model_validate(task.native_dispatch)
                log = await uow.workflow_logs.get_latest_plan(task_id)
                plan = WorkflowPlan.model_validate(log.workflow_json if log else None)
            except (ValidationError, AmbiguousWorkflowLogError):
                return
            if (
                child.child_wp_id != task.wp_id or current.attempt != task.retry_count
                or current.plan_hash != workflow_plan_hash(plan)
                or current.approval_id != log.workflow_json.get("control_plane_approval_id")
            ):
                return

            policy = DevDeliveryWorkflowPolicy()
            risk = RiskLevel(task.risk_level)
            if policy.rejects_automatic_delivery(risk):
                return
            if current.phase in ("ready", "created"):
                intake = await uow.workflow_logs.get_original_intake(task_id)
                task_hash = (intake.workflow_json or {}).get("native_task_hash") if intake else None
                if task_hash is None or self._native_authority is None:
                    return
                if not await self._native_authority(child.authorization(task_hash)):
                    return
                if policy.requires_workflow_approval(risk):
                    if current.approval_id is None or task.status != AWAITING_APPROVAL:
                        return
                    approval = await self._approvals.get_sensitive_action_approval(current.approval_id)
                    if not approved_for_native_dispatch(approval, child, task_id, current):
                        return

            if current.phase == "ready" and current.workflow_id is None:
                claimed = current.model_copy(update={"phase": "creating"})
            elif current.phase == "created" and current.workflow_id is not None:
                claimed = current.model_copy(update={"phase": "starting"})
            elif current.phase == "starting" and current.workflow_id is not None:
                claimed = current
            else:
                return
            await uow.tasks.save_native_dispatch(task_id, claimed.model_dump())
            await uow.commit()

        if current.phase == "ready":
            workflow_id = await self._forge.create_workflow(plan)
            result = NativeDispatch.model_validate({
                **claimed.model_dump(), "phase": "created", "workflow_id": workflow_id,
            })
        elif current.phase == "created" and current.workflow_id is not None:
            await self._forge.run_workflow(current.workflow_id)
            result = claimed.model_copy(update={"phase": "started"})
        elif current.workflow_id is not None:
            status = await self._forge.get_status(current.workflow_id)
            workflow = status.get("workflow")
            if (
                not isinstance(workflow, dict) or workflow.get("id") != current.workflow_id
                or workflow.get("status") not in ("running", "paused", "completed", "failed", "cancelled")
            ):
                return
            result = claimed.model_copy(update={"phase": "started"})
        else:
            return

        async with self._uow_factory() as uow:
            task = await uow.tasks.lock_by_id(task_id)
            if (
                task is None or task.status not in (PLANNING, AWAITING_APPROVAL)
                or task.native_dispatch != claimed.model_dump() or task.retry_count != claimed.attempt
            ):
                return
            await uow.tasks.save_native_dispatch(task_id, result.model_dump())
            if result.phase == "started":
                if not await uow.tasks.update_status(
                    task_id, EXECUTING, workflow_id=result.workflow_id,
                    workflow_started_at=datetime.now(UTC), last_polled_at=None,
                ):
                    return
                await uow.outbox.add(Event.create(
                    event_type=EventTypes.DEV_WORKFLOW_CREATED, source_agent="dev-agent",
                    payload={"task_id": str(task_id), "workflow_id": result.workflow_id, "node_count": len(plan.nodes)},
                    trace_id=log.trace_id,
                ))
            await uow.commit()
