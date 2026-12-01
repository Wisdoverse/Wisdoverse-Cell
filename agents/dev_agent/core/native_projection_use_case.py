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
from .event_use_cases import DevResultCollectorFactory
from .unit_of_work_ports import DevUnitOfWorkFactory


class NativeProjectionUseCase:
    def __init__(
        self, *, uow_factory: DevUnitOfWorkFactory,
        result_collector_factory: DevResultCollectorFactory,
    ) -> None:
        self._uow_factory = uow_factory
        self._result_collector_factory = result_collector_factory

    async def read(self, request: NativeChildProjectionRequest) -> NativeChildProjectionResponse:
        rows = []
        source_deadline = asyncio.get_running_loop().time() + 8
        async with self._uow_factory() as uow:
            collector = self._result_collector_factory(uow.tasks, uow.workflow_logs)
            for wp_id in request.child_wp_ids:
                expected = NativeChild(
                    **request.delivery_context.model_dump(), parent_wp_id=request.parent_wp_id,
                    dev_handoff_event_id=request.dev_handoff_event_id, child_wp_id=wp_id,
                )
                task = await uow.tasks.get_by_wp_id(WorkPackageId(wp_id))
                if task is None:
                    rows.append(NativeChildProjection(child_wp_id=wp_id, status="pending"))
                    continue
                if task.native_child != expected.model_dump():
                    rows.append(NativeChildProjection(child_wp_id=wp_id, status="conflict"))
                    continue

                dispatch = None
                status: str = task.status
                receipt = None
                try:
                    if task.native_dispatch is not None:
                        dispatch = NativeDispatch.model_validate(task.native_dispatch)
                        if dispatch.attempt == task.retry_count and dispatch.phase in ("creating", "starting"):
                            status = "reconciliation_required"
                    if status == REVIEWING and task.qa_handoff is not None:
                        if DevQAHandoff.model_validate(task.qa_handoff).recovery_reason is not None:
                            status = "reconciliation_required"
                    if status in (COMPLETED, FAILED) and task.qa_handoff is not None:
                        handoff = DevQAHandoff.model_validate(task.qa_handoff)
                        accepted = handoff.accepted_result
                        if (
                            dispatch is not None and dispatch.phase == "started"
                            and dispatch.attempt == task.retry_count and dispatch.workflow_id == task.workflow_id
                            and handoff.recovery_reason is None and accepted is not None
                            and accepted.verdict == ("PASS" if status == COMPLETED else "FAIL")
                            and handoff.binds_task(
                                workflow_id=task.workflow_id, wp_id=task.wp_id,
                                gitlab_project_id=task.gitlab_project_id, mr_iid=task.mr_iid,
                            )
                            and accepted.matches(handoff) and collector is not None
                        ):
                            async with asyncio.timeout_at(source_deadline):
                                current = await collector.verify_qa_result(task, handoff)
                            if current is not None and current.recovery_reason is None:
                                receipt = NativeQAReceipt.model_validate(accepted.model_dump())
                except (ValidationError, TimeoutError):
                    status = "reconciliation_required"
                if status == COMPLETED and receipt is None:
                    status = "reconciliation_required"
                rows.append(NativeChildProjection(
                    child_wp_id=wp_id, status=cast(NativeChildStatus, status), task_id=task.id,
                    workflow_id=task.workflow_id, qa_receipt=receipt,
                    forge_source_provenance="unverified" if receipt is not None else None,
                ))
        return NativeChildProjectionResponse(children=rows)
