"""Application use cases for Dev workflow execution."""
from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any, Callable, Protocol

from shared.control_plane import ApprovalCategory
from shared.core.identifiers import DevTaskId, WorkPackageId
from shared.schemas.event import Event, EventTypes
from shared.utils.logger import get_logger

from ..models.schemas import SanitizedTask, WorkflowNode, WorkflowPlan
from .domain.delivery_policy import DevDeliveryWorkflowPolicy
from .domain.lifecycle.task_lifecycle import (
    AWAITING_APPROVAL,
    EXECUTING,
    FAILED,
    PENDING,
    PLANNING,
)
from .domain.native_delivery import (
    NativeChild,
    NativeChildAuthority,
    NativeChildConflict,
    NativeDispatch,
)
from .domain.task_values import RiskLevel
from .repositories import DevTaskRecord, DevTaskRepositoryPort, DevWorkflowLogRepositoryPort
from .workflow_planner import inject_project_id

logger = get_logger("dev_agent.workflow_execution")


class DevWorkflowPlannerPort(Protocol):
    """Plans an AgentForge workflow for a sanitized task."""

    async def plan(self, task: SanitizedTask) -> WorkflowPlan | None:
        """Return a workflow plan or None when planning fails."""


class DevWorkflowValidationResultPort(Protocol):
    """Validation result consumed by the execution use case."""

    is_valid: bool
    violations: list[str]


class DevWorkflowValidatorPort(Protocol):
    """Validates generated AgentForge workflow plans."""

    def validate(self, plan: WorkflowPlan) -> DevWorkflowValidationResultPort:
        """Return validation result for one workflow plan."""


class DevToolRouterPort(Protocol):
    """Selects the CLI tool for each workflow node."""

    def route(self, node: WorkflowNode) -> str:
        """Return the CLI tool name for one workflow node."""


class DevWorkflowApprovalGatePort(Protocol):
    """Control-plane approval boundary for high-risk workflow execution."""

    enforced: bool

    async def request_approval(
        self,
        *,
        category: ApprovalCategory,
        proposed_action: str,
        reason: str,
        risk: str,
        rollback_note: str,
        affected_resources: list[str],
        **scope: Any,
    ) -> Any:
        """Create a human approval request."""


class DevWorkflowEventFactoryPort(Protocol):
    """Event factory owned by the service shell."""

    def create_event(
        self,
        event_type: str,
        payload: dict[str, Any],
        trace_id: str | None = None,
    ) -> Event:
        """Create an event with service identity and trace metadata."""


class DevForgeWorkflowClientPort(Protocol):
    """External AgentForge workflow client boundary."""

    async def create_workflow(self, plan: WorkflowPlan) -> str:
        """Create a remote workflow and return its id."""

    async def run_workflow(self, workflow_id: str) -> None:
        """Start a remote workflow."""


class DevWorkflowExecutorPort(Protocol):
    """Workflow executor boundary used by planning and request approval flows."""

    async def execute_workflow(
        self,
        plan: WorkflowPlan,
        task_record: DevTaskRecord,
        repo: DevTaskRepositoryPort,
        trace_id: str | None = None,
    ) -> list[Event]:
        """Execute one validated workflow plan."""


RecordTaskFailure = Callable[[str], None]
RecordWorkflowCreated = Callable[[], None]


def _noop_task_failure(_reason: str) -> None:
    return None


def _noop_workflow_created() -> None:
    return None


class DevWorkflowExecutionUseCase:
    """Create, plan, approve, and submit Dev AgentForge workflows."""

    def __init__(
        self,
        *,
        planner: DevWorkflowPlannerPort,
        validator: DevWorkflowValidatorPort,
        router: DevToolRouterPort,
        approval_gate: DevWorkflowApprovalGatePort,
        event_factory: DevWorkflowEventFactoryPort,
        forge: DevForgeWorkflowClientPort | None,
        max_concurrent_workflows: int,
        agentforge_project_id: str | None,
        workflow_executor: DevWorkflowExecutorPort | None = None,
        forge_failure_types: tuple[type[BaseException], ...] = (Exception,),
        record_task_failure: RecordTaskFailure = _noop_task_failure,
        record_workflow_created: RecordWorkflowCreated = _noop_workflow_created,
        workflow_policy: DevDeliveryWorkflowPolicy | None = None,
        native_authority: NativeChildAuthority | None = None,
    ) -> None:
        self._planner = planner
        self._validator = validator
        self._router = router
        self._approval_gate = approval_gate
        self._event_factory = event_factory
        self._forge = forge
        self._max_concurrent_workflows = max_concurrent_workflows
        self._agentforge_project_id = agentforge_project_id
        self._workflow_executor = workflow_executor or self
        self._forge_failure_types = forge_failure_types
        self._record_task_failure = record_task_failure
        self._record_workflow_created = record_workflow_created
        self._workflow_policy = workflow_policy or DevDeliveryWorkflowPolicy()
        self._native_authority = native_authority

    async def process_single_task(
        self,
        sanitized: SanitizedTask,
        risk: RiskLevel,
        repo: DevTaskRepositoryPort,
        log_repo: DevWorkflowLogRepositoryPort,
        trace_id: str | None = None,
        *,
        native_child: NativeChild | None = None,
        native_task_hash: str | None = None,
    ) -> list[Event]:
        """Process a sanitized task through create -> plan -> execute."""
        events: list[Event] = []
        wp_id = WorkPackageId(sanitized.wp_id)
        risk = RiskLevel(risk)
        logger.info("task_accepted", wp_id=sanitized.wp_id, risk=risk.value)

        task_record = await repo.create_task(
            wp_id=wp_id,
            task_title=sanitized.title,
            risk_level=risk,
            **({"native_child": native_child.model_dump()} if native_child else {}),
        )
        if task_record is None:
            if native_child is not None:
                previous = await repo.get_by_wp_id(wp_id)
                intake = await log_repo.get_original_intake(previous.id) if previous else None
                if (
                    previous is None or previous.native_child != native_child.model_dump()
                    or intake is None or intake.workflow_json is None
                    or intake.workflow_json.get("native_task_hash") != native_task_hash
                    or intake.workflow_json.get("task_input") != sanitized.model_dump(mode="json")
                ):
                    raise NativeChildConflict("Native child handoff does not match the stored task")
            logger.info("task_already_exists", wp_id=sanitized.wp_id)
            return events

        task_id = DevTaskId(str(task_record.id))
        await log_repo.create_log(
            task_id=task_id,
            workflow_json={
                "task_input": sanitized.model_dump(mode="json"),
                **({"native_task_hash": native_task_hash} if native_child else {}),
                **({"metadata": {"trace_id": trace_id}} if trace_id else {}),
            },
        )

        if native_child is not None:
            if self._workflow_policy.rejects_automatic_delivery(risk):
                await repo.update_status(
                    task_id, FAILED, error_message="Critical risk requires human implementation", failed_step="policy",
                )
            return events

        active_count = await repo.count_active_workflows()
        capacity = self._workflow_policy.capacity_decision(
            active_count=active_count,
            max_concurrent_workflows=self._max_concurrent_workflows,
        )
        if not capacity.can_start:
            logger.info(
                "task_queued",
                wp_id=sanitized.wp_id,
                active=capacity.active_count,
            )
            return events

        return await self.plan_and_execute(
            sanitized,
            task_record,
            repo,
            log_repo,
            risk,
            trace_id=trace_id,
        )

    async def plan_and_execute(
        self,
        sanitized: SanitizedTask,
        task_record: DevTaskRecord,
        repo: DevTaskRepositoryPort,
        log_repo: DevWorkflowLogRepositoryPort,
        risk: RiskLevel,
        trace_id: str | None = None,
    ) -> list[Event]:
        """Plan a workflow and execute it, or queue it for approval."""
        events: list[Event] = []
        task_id = DevTaskId(str(task_record.id))
        risk = RiskLevel(risk)

        native = getattr(task_record, "native_child", None)
        if native is not None:
            task_record = await repo.lock_by_id(task_id)
            if task_record is None or task_record.status not in (PENDING, PLANNING):
                return events
            previous = task_record.native_dispatch
            if previous is not None and previous.get("attempt") == task_record.retry_count:
                return events
            child = NativeChild.model_validate(task_record.native_child)
            intake = await log_repo.get_original_intake(task_id)
            original = (intake.workflow_json or {}) if intake else {}
            if (
                child.child_wp_id != task_record.wp_id
                or original.get("task_input") != sanitized.model_dump(mode="json")
                or not original.get("native_task_hash")
                or self._native_authority is None
            ):
                return events
            try:
                allowed = await self._native_authority(child.authorization(original["native_task_hash"]))
            except Exception:
                allowed = False
            if not allowed:
                return events
        else:
            child = None

        if child is None or task_record.status != PLANNING:
            await repo.update_status(task_id, PLANNING)
        plan = await self._planner.plan(sanitized)
        if plan is None:
            await repo.update_status(
                task_id,
                FAILED,
                error_message="Workflow planning failed",
            )
            self._record_task_failure("planning")
            return events

        plan = inject_project_id(plan, self._agentforge_project_id)
        validation = self._validator.validate(plan)
        if not validation.is_valid:
            await repo.update_status(
                task_id,
                FAILED,
                error_message=f"Validation: {'; '.join(validation.violations)}",
            )
            self._record_task_failure("validation")
            return events

        for node in plan.nodes:
            tool = self._router.route(node)
            node.config["cliTool"] = tool

        plan_json = plan.model_dump()
        if trace_id:
            plan_json["metadata"] = {"trace_id": trace_id}
        requires_approval = self._workflow_policy.requires_workflow_approval(risk)
        if requires_approval:
            approval_id = await self.request_workflow_approval(
                sanitized=sanitized,
                task_id=task_id,
                plan_json=plan_json,
                **({"child": child, "plan_hash": workflow_plan_hash(plan)} if child else {}),
            )
            if approval_id:
                plan_json["control_plane_approval_id"] = approval_id

        await log_repo.create_log(
            task_id=task_id,
            workflow_json=plan_json,
        )

        if child is not None:
            checkpoint = NativeDispatch(
                attempt=task_record.retry_count, plan_hash=workflow_plan_hash(plan),
                approval_id=plan_json.get("control_plane_approval_id"),
            )
            await repo.save_native_dispatch(task_id, checkpoint.model_dump())

        if requires_approval:
            await repo.update_status(task_id, AWAITING_APPROVAL)
            logger.info("task_awaiting_approval", wp_id=sanitized.wp_id)
            return events

        if child is not None:
            return events

        return await self._workflow_executor.execute_workflow(
            plan,
            task_record,
            repo,
            trace_id=trace_id,
        )

    async def request_workflow_approval(
        self,
        *,
        sanitized: SanitizedTask,
        task_id: DevTaskId,
        plan_json: dict[str, Any],
        child: NativeChild | None = None,
        plan_hash: str | None = None,
    ) -> str | None:
        """Request control-plane approval for a high-risk workflow."""
        native_scope = {}
        if child is not None:
            native_scope = {
                "company_id": child.company_id, "goal_id": child.goal_id,
                "work_item_id": child.work_item_id,
                "run_id": child.delivery_run_id, "trace_id": child.trace_id,
                "artifact_links": [f"sha256:{plan_hash}"],
                "expires_at": datetime.now(UTC) + timedelta(hours=24),
            }
        try:
            approval = await self._approval_gate.request_approval(
                category=ApprovalCategory.TECHNICAL,
                proposed_action=(
                    f"Start high-risk AgentForge workflow for WP#{sanitized.wp_id}"
                ),
                reason=sanitized.title,
                risk=(
                    "HIGH risk dev task will create and run an AgentForge workflow "
                    f"with {len(plan_json.get('nodes', []))} nodes."
                ),
                rollback_note=(
                    "Cancel or mark the dev task failed before external workflow execution."
                ),
                affected_resources=[
                    f"dev_task:{task_id}",
                    f"openproject:wp:{sanitized.wp_id}",
                    "agentforge:workflow",
                ],
                **native_scope,
            )
        except Exception as exc:
            logger.error(
                "workflow_approval_request_failed",
                task_id=task_id,
                wp_id=sanitized.wp_id,
                error=str(exc),
                error_type=type(exc).__name__,
            )
            if self._approval_gate.enforced:
                raise
            return None
        return approval.approval_id if approval is not None else None

    async def execute_workflow(
        self,
        plan: WorkflowPlan,
        task_record: DevTaskRecord,
        repo: DevTaskRepositoryPort,
        trace_id: str | None = None,
    ) -> list[Event]:
        """Submit a validated workflow to AgentForge and update task status."""
        events: list[Event] = []
        if getattr(task_record, "native_child", None) is not None:
            return events
        if self._forge is None:
            logger.warning(
                "forge_not_initialized",
                wp_id=task_record.wp_id,
                msg="Skipping execution - ForgeClient not available",
            )
            return events

        try:
            plan = inject_project_id(plan, self._agentforge_project_id)
            workflow_id = await self._forge.create_workflow(plan)
            await self._forge.run_workflow(workflow_id)
            task_id = DevTaskId(str(task_record.id))
            await repo.update_status(
                task_id,
                EXECUTING,
                workflow_id=workflow_id,
                workflow_started_at=datetime.now(UTC),
            )
            self._record_workflow_created()
            events.append(
                self._event_factory.create_event(
                    EventTypes.DEV_WORKFLOW_CREATED,
                    {
                        "task_id": str(task_id),
                        "workflow_id": workflow_id,
                        "node_count": len(plan.nodes),
                    },
                    trace_id=trace_id,
                )
            )
        except Exception as exc:
            if not isinstance(exc, self._forge_failure_types):
                raise
            logger.error(
                "forge_client_error",
                wp_id=task_record.wp_id,
                error=str(exc),
                exc_info=True,
            )
            await repo.update_status(
                DevTaskId(str(task_record.id)),
                FAILED,
                error_message=str(exc),
            )
            self._record_task_failure("forge_error")
        return events


def workflow_plan_hash(plan: WorkflowPlan) -> str:
    data = json.dumps(plan.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()
