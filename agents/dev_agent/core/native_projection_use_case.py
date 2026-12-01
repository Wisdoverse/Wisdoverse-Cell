"""Read bounded current native delivery evidence from the owner-local task."""

import asyncio
from typing import cast

from pydantic import ValidationError

from shared.core.identifiers import WorkPackageId
from shared.schemas.native_delivery import (
    NativeChildProjection,
    NativeChildProjectionRequest,
    NativeChildProjectionResponse,
    NativeChildStatus,
    NativeQAReceipt,
)

from .domain.lifecycle.task_lifecycle import COMPLETED, FAILED, REVIEWING
from .domain.native_delivery import NativeChild, NativeDispatch
from .domain.qa_handoff import DevQAHandoff
from .event_use_cases import DevResultCollectorFactory, DevResultCollectorPort
from .repositories import DevTaskSnapshot
from .unit_of_work_ports import DevUnitOfWorkFactory


class NativeProjectionUseCase:
    def __init__(
        self, *, uow_factory: DevUnitOfWorkFactory,
        result_collector_factory: DevResultCollectorFactory,
    ) -> None:
        self._uow_factory = uow_factory
        self._result_collector_factory = result_collector_factory

    async def read(self, request: NativeChildProjectionRequest) -> NativeChildProjectionResponse:
        async with self._uow_factory() as uow:
            tasks = {task.wp_id: task for task in await uow.tasks.get_by_wp_ids(request.child_wp_ids)}
            collector = self._result_collector_factory(uow.tasks, uow.workflow_logs)
        slots = asyncio.Semaphore(8)
        deadline = asyncio.get_running_loop().time() + 22
        rows = await asyncio.gather(*(
            self._read_child(request, wp_id, tasks.get(WorkPackageId(wp_id)), collector, slots, deadline)
            for wp_id in request.child_wp_ids
        ))
        return NativeChildProjectionResponse(children=rows)

    @staticmethod
    async def _read_child(
        request: NativeChildProjectionRequest, wp_id: int, task: DevTaskSnapshot | None,
        collector: DevResultCollectorPort | None, slots: asyncio.Semaphore, deadline: float,
    ) -> NativeChildProjection:
        if task is None:
            return NativeChildProjection(child_wp_id=wp_id, status="pending")
        expected = NativeChild(
            **request.delivery_context.model_dump(), parent_wp_id=request.parent_wp_id,
            dev_handoff_event_id=request.dev_handoff_event_id, child_wp_id=wp_id,
        )
        if task.native_child != expected.model_dump():
            return NativeChildProjection(child_wp_id=wp_id, status="conflict")
        status: str = task.status
        receipt = None
        try:
            dispatch = NativeDispatch.model_validate(task.native_dispatch) if task.native_dispatch else None
            if dispatch and dispatch.attempt == task.retry_count and dispatch.phase in ("creating", "starting"):
                status = "reconciliation_required"
            if task.qa_handoff is not None and status in (REVIEWING, COMPLETED, FAILED):
                handoff = DevQAHandoff.model_validate(task.qa_handoff)
                accepted = handoff.accepted_result
                if handoff.recovery_reason is not None:
                    status = "reconciliation_required"
                elif (
                    status in (COMPLETED, FAILED) and accepted is not None and collector is not None
                    and dispatch is not None and dispatch.phase == "started"
                    and dispatch.attempt == task.retry_count and dispatch.workflow_id == task.workflow_id
                    and accepted.verdict == ("PASS" if status == COMPLETED else "FAIL")
                    and handoff.binds_task(workflow_id=task.workflow_id, wp_id=task.wp_id,
                        gitlab_project_id=task.gitlab_project_id, mr_iid=task.mr_iid)
                    and accepted.matches(handoff)
                ):
                    async with asyncio.timeout_at(deadline), slots:
                        current = await collector.verify_qa_result(task, handoff)
                    if current is not None and current.recovery_reason is None:
                        receipt = NativeQAReceipt.model_validate(accepted.model_dump())
        except (ValidationError, TimeoutError):
            status = "reconciliation_required"
        if status == COMPLETED and receipt is None:
            status = "reconciliation_required"
        return NativeChildProjection(
            child_wp_id=wp_id, status=cast(NativeChildStatus, status), task_id=task.id,
            workflow_id=task.workflow_id, qa_receipt=receipt,
            forge_source_provenance="unverified" if receipt is not None else None,
        )
