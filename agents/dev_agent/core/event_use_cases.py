"""Application use cases for Dev agent event dispatch."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from pydantic import ValidationError

from shared.core import is_qa_acceptance_failed, is_qa_acceptance_passed, request_error
from shared.core.identifiers import DevTaskId, is_valid_work_package_id
from shared.core.qa_acceptance import QA_GATE_ERROR
from shared.schemas.agent import RetryableEventError
from shared.schemas.event import Event, EventTypes
from shared.schemas.event_payloads import PMTasksReadyForDevPayload
from shared.schemas.native_delivery import NativeQAReceipt, native_task_hash
from shared.utils.logger import get_logger

from ..models.schemas import SanitizedTask, TaskInput
from .domain.delivery_policy import DevDeliveryWorkflowPolicy
from .domain.lifecycle.task_lifecycle import MR_CREATED, REVIEWING
from .domain.native_delivery import (
    NativeChild,
    NativeChildAuthority,
    NativeChildConflict,
    NativeDispatch,
)
from .domain.qa_handoff import (
    AcceptedQAResult,
    DevQAHandoff,
    QADeliveryResult,
    RetryableQASourceResult,
)
from .domain.task_values import RiskLevel
from .input_sanitizer import InputRejectedError
from .repositories import DevTaskRecord, DevTaskRepositoryPort, DevWorkflowLogRepositoryPort
from .unit_of_work_ports import DevStorageUnavailable, DevUnitOfWorkFactory

logger = get_logger("dev_agent.events")


class DevTaskSanitizerPort(Protocol):
    """Sanitizes inbound PJM task payloads."""

    def sanitize(self, task_input: TaskInput) -> SanitizedTask:
        """Return a safe task input model."""


class DevRiskAssessorPort(Protocol):
    """Assesses the implementation risk of a sanitized task."""

    def assess(self, task: SanitizedTask) -> RiskLevel:
        """Return the task risk level."""


class DevResultCollectorPort(Protocol):
    """Processes QA callback results for a Dev task."""

    async def handle_qa_result(
        self,
        task: DevTaskRecord,
        qa_payload: dict[str, Any],
    ) -> list[Event]:
        """Handle one QA result payload."""

    async def prepare_qa_handoff(
        self, task: DevTaskRecord, *, allow_retry: bool = False, supersede_reason: str | None = None
    ) -> Event | None:
        """Prepare the current MR head for QA."""

    async def verify_qa_result(
        self, task: DevTaskRecord, handoff: DevQAHandoff
    ) -> DevQAHandoff | None:
        """Verify a locally matched callback against the live MR."""

    async def notify_qa_result(self, task: DevTaskRecord, events: list[Event]) -> None:
        """Notify observers about a committed QA result."""


class DevEventFactoryPort(Protocol):
    """Event factory owned by the service shell."""

    def create_event(
        self,
        event_type: str,
        payload: dict[str, Any],
        trace_id: str | None = None,
    ) -> Event:
        """Create an event with the service identity."""


DevHasDb = Callable[[], bool]
DevResultCollectorFactory = Callable[
    [DevTaskRepositoryPort, DevWorkflowLogRepositoryPort],
    DevResultCollectorPort | None,
]
DevTaskProcessor = Callable[
    [SanitizedTask, RiskLevel, DevTaskRepositoryPort, DevWorkflowLogRepositoryPort],
    Awaitable[list[Event]],
]


class DevEventUseCase:
    """Dispatch and execute Dev event workflows outside the service shell."""

    def __init__(
        self,
        *,
        sanitizer: DevTaskSanitizerPort,
        risk_assessor: DevRiskAssessorPort,
        has_db: DevHasDb,
        uow_factory: DevUnitOfWorkFactory,
        result_collector_factory: DevResultCollectorFactory,
        task_processor: DevTaskProcessor,
        event_factory: DevEventFactoryPort,
        publish_staged_events: Callable[[list[Event]], Awaitable[dict[str, int]]],
        workflow_policy: DevDeliveryWorkflowPolicy | None = None,
        native_enabled: bool = False,
        native_authority: NativeChildAuthority | None = None,
    ) -> None:
        self._sanitizer = sanitizer
        self._risk_assessor = risk_assessor
        self._has_db = has_db
        self._uow_factory = uow_factory
        self._result_collector_factory = result_collector_factory
        self._task_processor = task_processor
        self._event_factory = event_factory
        self._publish_staged_events = publish_staged_events
        self._workflow_policy = workflow_policy or DevDeliveryWorkflowPolicy()
        self._native_enabled = native_enabled
        self._native_authority = native_authority

    async def handle(self, event: Event) -> list[Event]:
        if event.event_type == EventTypes.PM_TASKS_READY_FOR_DEV:
            try:
                return await self._handle_tasks_ready(event)
            except DevStorageUnavailable as exc:
                raise RetryableEventError("Dev could not persist the task handoff") from exc
            except NativeChildConflict:
                logger.warning("native_child_handoff_conflict", event_id=event.event_id)
                return []
        if event.event_type == EventTypes.QA_ACCEPTANCE_COMPLETED:
            try:
                return await self._handle_qa_result(event)
            except DevStorageUnavailable as exc:
                raise RetryableEventError("Dev could not persist the QA result") from exc
        return []

    async def _handle_tasks_ready(self, event: Event) -> list[Event]:
        if event.source_agent != "pjm-agent" or event.schema_version != "1.0":
            return []

        tasks = event.payload.get("tasks")
        if not isinstance(tasks, list) or not 1 <= len(tasks) <= 100:
            logger.warning("dev_handoff_invalid", event_id=event.event_id)
            return []
        try:
            payload = PMTasksReadyForDevPayload.model_validate(event.payload)
            wp_id = payload.wp_id
            if not is_valid_work_package_id(wp_id):
                raise ValueError("Invalid parent work package")

            task_inputs: list[TaskInput] = []
            seen_ids = {wp_id}
            for task in payload.tasks:
                if not is_valid_work_package_id(task.id) or task.id in seen_ids:
                    raise ValueError("Invalid child work package")
                if not task.title.strip():
                    raise ValueError("Blank task title")
                seen_ids.add(task.id)
                task_inputs.append(TaskInput(wp_id=task.id, **task.model_dump(exclude={"id"})))
        except ValueError:
            logger.warning("dev_handoff_invalid", event_id=event.event_id)
            return []

        trace_id = _trace_id(event)
        context = payload.delivery_context
        native_handoff = any(
            name in context
            for name in ("native_intake", "project_id", "delivery_run_id", "wbs_approval_id")
        )
        native_children: dict[int, NativeChild] = {}
        task_hashes: dict[int, str] = {}
        if native_handoff:
            if not self._native_enabled:
                return []
            try:
                for task_input, raw_task in zip(task_inputs, tasks, strict=True):
                    child = NativeChild.model_validate({
                        **context,
                        "parent_wp_id": wp_id,
                        "child_wp_id": task_input.wp_id,
                        "dev_handoff_event_id": event.event_id,
                    })
                    if child.trace_id != trace_id:
                        raise ValueError("Native handoff trace mismatch")
                    native_children[child.child_wp_id] = child
                    task_hashes[child.child_wp_id] = native_task_hash(raw_task)
            except ValueError:
                logger.warning("native_child_handoff_invalid", event_id=event.event_id)
                return []
        events: list[Event] = []
        sanitized_tasks: list[tuple[SanitizedTask, RiskLevel]] = []

        for task_input in task_inputs:
            try:
                sanitized = self._sanitizer.sanitize(task_input)
                risk = RiskLevel(self._risk_assessor.assess(sanitized))
                sanitized.risk_level = risk

                if not native_children and self._workflow_policy.rejects_automatic_delivery(risk):
                    logger.warning("task_rejected_critical", wp_id=sanitized.wp_id)
                    events.append(
                        self._event_factory.create_event(
                            EventTypes.DEV_TASK_FAILED,
                            {
                                "wp_id": sanitized.wp_id,
                                "error": (
                                    "CRITICAL risk - requires human implementation"
                                ),
                                "failed_node": "",
                                "runbook_url": "",
                            },
                            trace_id=trace_id,
                        )
                    )
                    continue

                sanitized_tasks.append((sanitized, risk))

            except InputRejectedError:
                if native_children:
                    logger.warning("native_child_input_rejected", event_id=event.event_id)
                    return []
                logger.warning("task_input_rejected", wp_id=task_input.wp_id)
            except Exception as exc:
                if native_children:
                    logger.warning("native_child_input_invalid", event_id=event.event_id)
                    return []
                logger.error(
                    "task_processing_error",
                    wp_id=wp_id,
                    error_type=type(exc).__name__,
                )
                events.append(
                    self._event_factory.create_event(
                        EventTypes.DEV_TASK_FAILED,
                        {
                            "wp_id": wp_id,
                            "error": "Could not prepare the development task",
                            "failed_node": "",
                            "runbook_url": "",
                        },
                        trace_id=trace_id,
                    )
                )

        if native_children:
            if set(native_children) != {task.wp_id for task, _ in sanitized_tasks}:
                return events
            sanitized_tasks.sort(key=lambda item: item[0].wp_id)
            if self._native_authority is None:
                return events
            for child in native_children.values():
                try:
                    allowed = await self._native_authority(
                        child.authorization(task_hashes[child.child_wp_id])
                    )
                except Exception as exc:
                    raise RetryableEventError("Native child authority is unavailable") from exc
                if not allowed:
                    return events

        if not sanitized_tasks:
            return events

        if not self._has_db():
            if native_children:
                raise DevStorageUnavailable("Dev database is not initialized")
            logger.warning("db_not_available", msg="Cannot process tasks - no DB")
            return events

        async with self._uow_factory() as uow:
            repo = uow.tasks
            log_repo = uow.workflow_logs
            for sanitized, risk in sanitized_tasks:
                try:
                    new_events = await self._task_processor(
                        sanitized,
                        risk,
                        repo,
                        log_repo,
                        trace_id=trace_id,
                        **({
                            "native_child": native_children[sanitized.wp_id],
                            "native_task_hash": task_hashes[sanitized.wp_id],
                        } if native_children else {}),
                    )
                    events.extend(new_events)
                except Exception as exc:
                    if native_children:
                        raise
                    logger.error(
                        "task_processing_error",
                        wp_id=sanitized.wp_id,
                        error_type=type(exc).__name__,
                    )
            await uow.commit()
        return events

    async def _handle_qa_result(self, event: Event) -> list[Event]:
        logger.info(
            "qa_result_received",
            event_id=event.event_id,
            trace_id=_trace_id(event),
            payload_keys=sorted(event.payload.keys()),
        )

        summary = event.payload.get("summary")
        if (
            event.source_agent != "qa-agent"
            or event.payload.get("trigger") != "event"
            or not isinstance(summary, dict)
        ):
            return []
        if event.payload.get("source_retryable") is True:
            if summary.get("l0_gate") == QA_GATE_ERROR:
                await self._record_retryable_qa_source(event.payload)
            return []
        if not (is_qa_acceptance_passed(summary) or is_qa_acceptance_failed(summary)):
            return []
        try:
            completed = QADeliveryResult.model_validate(event.payload)
        except ValidationError:
            logger.info("qa_result_unverified", event_id=event.event_id)
            return []

        if not self._has_db():
            raise DevStorageUnavailable("Dev database is not initialized")

        async with self._uow_factory() as uow:
            repo = uow.tasks
            task = await repo.lock_by_mr_iid(completed.gitlab_project_id, completed.mr_iid)
            if task is None:
                logger.warning("qa_result_task_not_found", mr_iid=completed.mr_iid)
                return []

            if task.status != REVIEWING:
                logger.info(
                    "qa_result_ignored_wrong_status",
                    mr_iid=completed.mr_iid,
                    status=task.status,
                )
                return []

            handoff = _waiting_qa_handoff(task)
            if handoff is None or not completed.matches(handoff):
                logger.info("qa_result_stale_or_unverified", event_id=event.event_id)
                return []

            native = getattr(task, "native_child", None)
            if native is not None:
                if not self._native_enabled:
                    return []
                try:
                    binding = NativeChild.model_validate(native)
                    dispatch = NativeDispatch.model_validate(task.native_dispatch)
                except ValidationError:
                    return []
                if (
                    binding.child_wp_id != task.wp_id or dispatch.phase != "started"
                    or dispatch.attempt != task.retry_count or dispatch.workflow_id != task.workflow_id
                ):
                    return []

            collector = self._result_collector_factory(repo, uow.workflow_logs)
            if collector is None:
                logger.warning("result_collector_not_available", task_id=task.id)
                if handoff.recovery_reason in (None, "qa_source_unavailable"):
                    unavailable = handoff.model_copy(update={"recovery_reason": "gitlab_mr_unavailable"})
                    await repo.save_qa_handoff(task.id, unavailable.model_dump(exclude_none=True))
                    await uow.commit()
                return []

            handoff = await collector.verify_qa_result(task, handoff)
            if handoff is None:
                return []
            if handoff.recovery_reason is not None:
                await repo.save_qa_handoff(task.id, handoff.model_dump(exclude_none=True))
                await uow.commit()
                return []
            accepted = AcceptedQAResult(
                **completed.model_dump(),
                verdict="PASS" if is_qa_acceptance_passed(summary) else "FAIL",
            )
            if native is not None:
                try:
                    NativeQAReceipt.model_validate(accepted.model_dump())
                except ValidationError:
                    logger.warning("native_qa_receipt_out_of_bounds", task_id=task.id)
                    return []
            result = await collector.handle_qa_result(task, event.payload)
            await repo.save_qa_handoff(
                task.id,
                handoff.model_copy(update={"accepted_result": accepted}).model_dump(
                    exclude_none=True
                ),
            )
            for result_event in result:
                await uow.outbox.add(result_event)
            await uow.commit()

        if result:
            await self._publish_staged_events(result)
        await collector.notify_qa_result(task, result)
        return []

    async def _record_retryable_qa_source(self, payload: dict[str, Any]) -> None:
        try:
            completion = RetryableQASourceResult.model_validate(payload)
        except ValidationError:
            return
        if not self._has_db():
            raise DevStorageUnavailable("Dev database is not initialized")
        async with self._uow_factory() as uow:
            repo = uow.tasks
            task = await repo.lock_by_qa_trigger(completion.qa_trigger_event_id)
            if task is None or task.status != REVIEWING:
                return
            handoff = _waiting_qa_handoff(task)
            if (
                handoff is None
                or handoff.agent_name != completion.agent_name
                or handoff.recovery_reason is not None
            ):
                return
            retryable = handoff.model_copy(update={"recovery_reason": "qa_source_unavailable"})
            await repo.save_qa_handoff(task.id, retryable.model_dump(exclude_none=True))
            await uow.commit()

    async def refresh_qa_handoff(self, request: dict[str, Any]) -> dict[str, Any]:
        task_id = request.get("task_id")
        if not isinstance(task_id, str) or not task_id.strip() or len(task_id) > 256:
            return request_error("task_id required", "task_id_required")
        supersede_reason = request.get("supersede_reason")
        if "supersede_reason" in request:
            if (
                not isinstance(supersede_reason, str) or not 1 <= len(supersede_reason.strip()) <= 240
                or not supersede_reason.strip().isprintable()
            ):
                return request_error("Invalid QA supersession reason", "qa_handoff_invalid_supersede_reason")
            supersede_reason = supersede_reason.strip()
        async with self._uow_factory() as uow:
            task = await uow.tasks.lock_by_id(DevTaskId(task_id))
            if task is None or task.status not in (MR_CREATED, REVIEWING):
                return request_error("Task is not awaiting QA", "dev_task_not_awaiting_qa")
            current = None
            if task.qa_handoff is not None:
                try:
                    current = DevQAHandoff.model_validate(task.qa_handoff).qa_trigger_event_id
                except ValidationError:
                    return request_error("Invalid stored QA handoff", "qa_handoff_invalid")
            if request.get("expected_qa_trigger_event_id") != current:
                return request_error("The QA trigger changed", "qa_handoff_trigger_conflict")
            collector = self._result_collector_factory(uow.tasks, uow.workflow_logs)
            if collector is None:
                return request_error("GitLab is not configured", "dev_gitlab_not_configured")
            staged = await collector.prepare_qa_handoff(
                task, allow_retry=True, supersede_reason=supersede_reason,
            )
            if staged is None:
                return {"status": "not_staged", "task_id": task_id}
            await uow.outbox.add(staged)
            await uow.commit()

        await self._publish_staged_events([staged])
        return {"status": "qa_requested", "task_id": task_id, "qa_trigger_event_id": staged.event_id}


def _waiting_qa_handoff(task: DevTaskRecord) -> DevQAHandoff | None:
    try:
        handoff = DevQAHandoff.model_validate(task.qa_handoff)
    except ValidationError:
        return None
    if handoff.accepted_result is not None or not handoff.binds_task(
        workflow_id=task.workflow_id, wp_id=task.wp_id,
        gitlab_project_id=task.gitlab_project_id, mr_iid=task.mr_iid,
    ):
        return None
    return handoff


def _trace_id(event: Event) -> str | None:
    return event.metadata.trace_id if event.metadata else None
