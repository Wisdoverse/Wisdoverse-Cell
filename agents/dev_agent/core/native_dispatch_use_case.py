"""Send each native child workflow submission at most once per approved plan."""

from datetime import UTC, datetime
from typing import Any, Protocol

from pydantic import ValidationError

from shared.control_plane import ApprovalRequiredError
from shared.core.identifiers import DevTaskId
from shared.schemas.event import Event, EventTypes
from shared.utils.logger import get_logger

from ..models.schemas import WorkflowPlan
from .domain.delivery_policy import DevDeliveryWorkflowPolicy
from .domain.lifecycle.task_lifecycle import AWAITING_APPROVAL, EXECUTING, PLANNING
from .domain.native_delivery import NativeChild, NativeDispatch
from .domain.task_values import RiskLevel
from .repositories import AmbiguousWorkflowLogError
from .unit_of_work_ports import DevUnitOfWorkFactory
from .workflow_execution_use_cases import DevForgeWorkflowClientPort, workflow_plan_hash

logger = get_logger("dev_agent.native_dispatch")


class NativeForgeWorkflowClientPort(DevForgeWorkflowClientPort, Protocol):
    async def get_status(self, workflow_id: str) -> dict[str, Any]: ...


class NativeApprovalPort(Protocol):
    async def ensure_approved_for_sensitive_action(self, approval_id: str) -> Any: ...


class NativeDispatchUseCase:
    def __init__(
        self, *, uow_factory: DevUnitOfWorkFactory,
        forge: NativeForgeWorkflowClientPort, approvals: NativeApprovalPort,
    ) -> None:
        self._uow_factory = uow_factory
        self._forge = forge
        self._approvals = approvals

    async def reconcile(self) -> None:
        async with self._uow_factory() as uow:
            candidates = await uow.tasks.list_native_dispatch_tasks()
        for task in candidates:
            try:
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
            if current.phase in ("ready", "created") and policy.requires_workflow_approval(risk):
                if current.approval_id is None or task.status != AWAITING_APPROVAL:
                    return
                try:
                    approved = await self._approvals.ensure_approved_for_sensitive_action(current.approval_id)
                except ApprovalRequiredError:
                    approved = None
                if approved is None or not approved.approved or approved.approval_id != current.approval_id:
                    await uow.tasks.save_native_dispatch(task_id, current.model_dump())
                    await uow.commit()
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
