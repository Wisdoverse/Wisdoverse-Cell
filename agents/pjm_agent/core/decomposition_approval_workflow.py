"""Approval and write workflow for PJM decomposition records."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from pydantic import ValidationError

from shared.control_plane import ApprovalGateService, ApprovalRequiredError
from shared.control_plane.models import ApprovalCategory, ApprovalRequest, ApprovalStatus
from shared.core import request_error
from shared.core.identifiers import OpenProjectProjectId, WorkPackageId
from shared.observability.privacy import hash_identifier
from shared.schemas.event import Event, EventTypes
from shared.schemas.event_payloads import PMTasksReadyForDevPayload
from shared.schemas.native_delivery import (
    NativeChildProjectionRequest,
    NativeDeliveryContext,
    native_task_hash,
)
from shared.utils.logger import get_logger

from .decomposition_ports import (
    PJMDecompositionRecord,
    PJMDecompositionStore,
    PJMDecompositionTransaction,
)
from .domain.decomposition_values import DecompositionRejectionReason
from .domain.lifecycle.decomposition_lifecycle import (
    APPROVED,
    PENDING,
    REJECTED,
    WRITE_FAILED,
    WRITING,
    DecompositionStatus,
)
from .domain.native_delivery import (
    NativeDeliveryConflict,
    NativeDeliveryRelease,
    NativeDeliveryScope,
    wbs_approval_resources,
)

logger = get_logger("pjm_agent.decomposition_approval_workflow")


class PJMOpenProjectWriterPort(Protocol):
    async def write_wbs(
        self,
        parent_wp_id: WorkPackageId,
        project_id: OpenProjectProjectId,
        wbs_result: dict,
        assignee_id: int | None = None,
    ) -> dict:
        """Write a decomposition WBS to OpenProject."""

    async def write_task_subtasks(
        self,
        parent_wp_id: WorkPackageId,
        project_id: OpenProjectProjectId,
        subtasks: list[dict],
        assignee_id: int | None = None,
    ) -> dict:
        """Write a task refinement decomposition to OpenProject."""


class PJMDecompositionPushPort(Protocol):
    async def send_decompose_failure(
        self,
        wp_id: WorkPackageId,
        subject: str,
        error_message: str,
    ) -> bool:
        """Notify operators that an approved decomposition failed to write."""


@dataclass(frozen=True)
class StagedPJMEvent:
    """Event already staged in the local PJM transaction."""

    event: Event
    wp_id: WorkPackageId | None = None


@dataclass(frozen=True)
class DecompositionApprovalWorkflowResult:
    """Approval workflow response plus post-commit events ready for publish."""

    response: dict | None
    staged_events: tuple[StagedPJMEvent, ...] = ()


class DecompositionApprovalWorkflow:
    """Owns approval, write, and rejection state transitions for decompositions."""

    def __init__(
        self,
        *,
        decomposition_store: PJMDecompositionStore,
        approval_gate: ApprovalGateService,
        op_writer: PJMOpenProjectWriterPort,
        push_service: PJMDecompositionPushPort,
        create_event_fn: Callable[..., Event],
    ) -> None:
        self._decomposition_store = decomposition_store
        self._approval_gate = approval_gate
        self._op_writer = op_writer
        self._push = push_service
        self._create_event = create_event_fn

    async def get_native_delivery(
        self,
        wp_id: WorkPackageId,
        scope: NativeDeliveryScope,
        delivery_run_id: str | None = None,
    ) -> dict | None:
        async with self._decomposition_store.transaction() as decomposition:
            record = await decomposition.get_by_wp_id(wp_id)
            if not record or not scope.matches(
                (record.decompose_result or {}).get("delivery_context", {})
            ):
                return None
            claim = (record.decompose_result or {}).get("native_delivery_claim", {})
            if delivery_run_id is not None and claim.get("delivery_run_id") != delivery_run_id:
                return None
            return await self._native_delivery_projection(record)

    async def _native_wbs_approval(self, record: PJMDecompositionRecord) -> ApprovalRequest | None:
        result = record.decompose_result or {}
        approval_id = result.get("control_plane_approval_id")
        if not approval_id:
            return None
        context = result["delivery_context"]
        approval = await self._approval_gate.get_sensitive_action_approval(approval_id)
        if not approval or (
            approval.company_id != context.get("company_id")
            or approval.goal_id != context.get("goal_id")
            or approval.work_item_id != context.get("work_item_id")
            or approval.run_id != context["native_intake"].get("control_plane_run_id")
            or approval.trace_id != context.get("trace_id")
            or approval.source_agent_id != "pjm-agent"
            or approval.requested_by != "agent:pjm-agent"
            or approval.category != ApprovalCategory.CUSTOMER
            or approval.proposed_action != f"Write approved decomposition for OP WP#{record.wp_id}"
            or approval.affected_resources
            != wbs_approval_resources(record.project_id, record.wp_id, result)
        ):
            return None
        if approval.expires_at and approval.expires_at.astimezone(UTC) <= datetime.now(UTC):
            return None
        return approval

    async def _native_delivery_projection(self, record: PJMDecompositionRecord) -> dict:
        result = record.decompose_result or {}
        context = {**result["delivery_context"], "project_id": record.project_id}
        approval_id = result.get("control_plane_approval_id")
        claim = result.get("native_delivery_claim", {})
        if claim:
            context.update(claim)
        release = result.get("native_delivery_release")
        status = "reconciliation_required"
        if (
            record.status == APPROVED
            and claim
            and release
            and release["payload"]["delivery_context"] == context
            and release["payload"]["wp_id"] == record.wp_id
        ):
            status = "released"
        elif record.status == WRITING and claim:
            status = "writing"
        elif record.status == REJECTED:
            status = "rejected"
        elif record.status == PENDING:
            approval = await self._native_wbs_approval(record)
            if approval is not None:
                if approval.status == ApprovalStatus.PENDING:
                    status = "pending_approval"
                elif approval.status == ApprovalStatus.REJECTED:
                    status = "rejected"
                elif (
                    approval.status == ApprovalStatus.APPROVED
                    and approval.resolved_by
                    and approval.resolved_at
                ):
                    status = "ready_for_release"
        return {
            "status": status,
            "delivery_context": context,
            "parent_wp_id": record.wp_id,
            "wbs_approval_id": approval_id,
            "dev_handoff_event_id": release["event_id"] if status == "released" else None,
            "child_wp_ids": (
                [task["id"] for task in release["payload"]["tasks"]] if status == "released" else []
            ),
            "child_task_hashes": (
                {str(task["id"]): native_task_hash(task) for task in release["payload"]["tasks"]}
                if status == "released" else {}
            ),
        }

    async def approve_decomposition(
        self,
        wp_id: WorkPackageId,
        approved_by: str,
        *,
        release: NativeDeliveryRelease | None = None,
    ) -> DecompositionApprovalWorkflowResult:
        async with self._decomposition_store.transaction() as decomposition:
            record = await decomposition.get_by_wp_id(wp_id, for_update=release is not None)
            if not record:
                return DecompositionApprovalWorkflowResult(None)
            wbs_result = record.decompose_result or {}
            context = wbs_result.get("delivery_context", {})
            native = bool(context.get("native_intake"))
            approval_id = wbs_result.get("control_plane_approval_id")
            if release is not None:
                if not release.scope.matches(context):
                    return DecompositionApprovalWorkflowResult(None)
                if approval_id != release.wbs_approval_id:
                    raise NativeDeliveryConflict("wbs_approval_mismatch")
                claim = {
                    "delivery_run_id": release.delivery_run_id,
                    "wbs_approval_id": release.wbs_approval_id,
                }
                existing = wbs_result.get("native_delivery_claim")
                if existing:
                    if existing != claim:
                        raise NativeDeliveryConflict("delivery_run_conflict")
                    return DecompositionApprovalWorkflowResult(
                        await self._native_delivery_projection(record)
                    )
                if record.status != PENDING:
                    return DecompositionApprovalWorkflowResult(
                        await self._native_delivery_projection(record)
                    )
                approval = await self._native_wbs_approval(record)
                if (
                    not approval
                    or approval.status != ApprovalStatus.APPROVED
                    or not approval.resolved_by
                    or not approval.resolved_at
                ):
                    raise NativeDeliveryConflict("wbs_approval_required")
                try:
                    NativeDeliveryContext.model_validate(
                        {**context, "project_id": record.project_id, **claim}
                    )
                except ValidationError as exc:
                    raise NativeDeliveryConflict("delivery_context_invalid") from exc
                approved_by = approval.resolved_by
                wbs_result = {**wbs_result, "native_delivery_claim": claim}
            elif record.status != PENDING:
                return DecompositionApprovalWorkflowResult(None)
            elif native:
                return DecompositionApprovalWorkflowResult(
                    request_error(
                        "Native delivery requires a control-plane release.",
                        "control_plane_delivery_release_required",
                        wp_id=wp_id,
                    )
                )
            if approval_id and not approved_by:
                return DecompositionApprovalWorkflowResult(
                    request_error(
                        "approved_by required for control-plane approval",
                        "control_plane_approval_resolver_required",
                        wp_id=wp_id,
                        control_plane_approval_id=approval_id,
                    )
                )
            try:
                if not native:
                    await self._approval_gate.approve_for_sensitive_action(
                        approval_id,
                        resolved_by=approved_by,
                    )
            except ApprovalRequiredError as exc:
                logger.warning(
                    "decompose_control_plane_approval_required",
                    wp_id=wp_id,
                    approval_id=approval_id,
                    error=str(exc),
                )
                return DecompositionApprovalWorkflowResult(
                    request_error(
                        str(exc),
                        "control_plane_approval_required",
                        wp_id=wp_id,
                    )
                )
            await decomposition.update_status(
                wp_id,
                WRITING,
                approved_by=approved_by,
                **({"decompose_result": wbs_result} if native else {}),
            )
            project_id = record.project_id
            assignee_id = record.assignee_id
            await decomposition.commit()

        staged_events: list[StagedPJMEvent] = []
        native_write = {"requires_reconciliation": True}
        try:
            story_count, task_count, op_result = await self._write_to_openproject(
                wp_id=wp_id,
                project_id=project_id,
                assignee_id=assignee_id,
                wbs_result=wbs_result,
            )
            final_status = APPROVED if task_count > 0 or story_count > 0 else WRITE_FAILED
            written_tasks = None
            if native:
                planned_stories, planned_tasks = story_count, task_count
                story_count = op_result.get("stories_created", 0)
                task_count = op_result.get("tasks_created", 0)
                written_tasks = op_result.get("written_tasks", [])
                story_ids = op_result.get("story_ids", [])
                task_ids = [task["id"] for task in written_tasks]
                provider_ids = [*story_ids, *task_ids]
                complete = (
                    task_count == len(written_tasks) == planned_tasks > 0
                    and story_count == len(story_ids) == planned_stories
                    and not op_result.get("errors")
                    and all(
                        type(value) is int and value > 0 and value != wp_id
                        for value in provider_ids
                    )
                    and len(set(provider_ids)) == len(provider_ids)
                )
                final_status = APPROVED if complete else WRITE_FAILED
                native_write = {
                    "story_ids": story_ids,
                    "task_ids": task_ids,
                    "requires_reconciliation": not complete,
                }
            completion_event = self._create_event(
                EventTypes.PM_DECOMPOSE_COMPLETED,
                {
                    "wp_id": wp_id,
                    "status": final_status,
                    "user_story_count": story_count,
                    "task_count": task_count,
                },
            )
            dev_event = self._build_dev_handoff_event(
                wp_id=wp_id,
                wbs_result=wbs_result,
                final_status=final_status,
                written_tasks=written_tasks,
                project_id=project_id,
            )
            if native and dev_event is not None:
                NativeChildProjectionRequest.model_validate(
                    {
                        "delivery_context": dev_event.payload["delivery_context"],
                        "parent_wp_id": wp_id,
                        "dev_handoff_event_id": dev_event.event_id,
                        "child_wp_ids": task_ids,
                    }
                )
                wbs_result = {
                    **wbs_result,
                    "native_delivery_release": dev_event.model_dump(mode="json"),
                }

            async with self._decomposition_store.transaction() as decomposition:
                if native:
                    await decomposition.update_status(
                        wp_id,
                        final_status,
                        decompose_result={**wbs_result, "native_write": native_write},
                    )
                else:
                    await decomposition.update_status(wp_id, final_status)
                await self._stage_event(decomposition, completion_event)
                staged_events.append(StagedPJMEvent(completion_event, wp_id=wp_id))
                if dev_event is not None:
                    await self._stage_event(decomposition, dev_event)
                    staged_events.append(StagedPJMEvent(dev_event, wp_id=wp_id))
                await decomposition.commit()
        except Exception as exc:
            wbs_result.pop("native_delivery_release", None)
            logger.error("decompose_op_write_failed", wp_id=wp_id, error_type=type(exc).__name__)
            staged_events.clear()
            final_status = WRITE_FAILED
            native_write["requires_reconciliation"] = True
            story_count = 0
            task_count = 0
            completion_event = self._create_event(
                EventTypes.PM_DECOMPOSE_COMPLETED,
                {
                    "wp_id": wp_id,
                    "status": "write_failed",
                    "user_story_count": story_count,
                    "task_count": task_count,
                },
            )
            try:
                async with self._decomposition_store.transaction() as decomposition:
                    if native:
                        current = await decomposition.get_by_wp_id(wp_id, for_update=True)
                        if current and current.status == APPROVED:
                            return DecompositionApprovalWorkflowResult(
                                await self._native_delivery_projection(current)
                            )
                        await decomposition.update_status(
                            wp_id,
                            WRITE_FAILED,
                            decompose_result={
                                **wbs_result,
                                "native_write": {**native_write, "requires_reconciliation": True},
                            },
                        )
                    else:
                        await decomposition.update_status(wp_id, WRITE_FAILED)
                    await self._stage_event(decomposition, completion_event)
                    staged_events.append(StagedPJMEvent(completion_event, wp_id=wp_id))
                    await decomposition.commit()
            except Exception as inner_exc:
                logger.error(
                    "decompose_write_failed_status_update_error",
                    wp_id=wp_id,
                    error=str(inner_exc),
                )
            try:
                await self._push.send_decompose_failure(
                    wp_id=wp_id,
                    subject=wbs_result.get("summary", f"WP#{wp_id}"),
                    error_message=(
                        "OpenProject writes require reconciliation."
                        if native
                        else f"OP write failed: {exc}"
                    ),
                )
            except Exception as notify_exc:
                logger.warning(
                    "write_failed_notify_error",
                    wp_id=wp_id,
                    error=str(notify_exc),
                )

        if release is not None:
            return DecompositionApprovalWorkflowResult(
                await self.get_native_delivery(wp_id, release.scope, release.delivery_run_id),
                tuple(staged_events),
            )
        return DecompositionApprovalWorkflowResult(
            {
                "subject": wbs_result.get("summary", ""),
                "story_count": story_count,
                "task_count": task_count,
            },
            tuple(staged_events),
        )

    async def reject_decomposition(
        self,
        wp_id: WorkPackageId,
        rejected_by: str,
        reason: str = "",
    ) -> DecompositionApprovalWorkflowResult:
        rejection_reason = DecompositionRejectionReason.from_text(reason)
        async with self._decomposition_store.transaction() as decomposition:
            record = await decomposition.get_by_wp_id(wp_id)
            if not record or record.status != PENDING:
                return DecompositionApprovalWorkflowResult(None)
            wbs_result = record.decompose_result or {}
            if wbs_result.get("delivery_context", {}).get("native_intake"):
                return DecompositionApprovalWorkflowResult(
                    request_error(
                        "Resolve native WBS approval through the control plane.",
                        "control_plane_wbs_resolution_required",
                        wp_id=wp_id,
                    )
                )
            subject = wbs_result.get("summary", "")
            approval_id = wbs_result.get("control_plane_approval_id")
            if approval_id and not rejected_by:
                return DecompositionApprovalWorkflowResult(
                    request_error(
                        "rejected_by required for control-plane rejection",
                        "control_plane_rejection_resolver_required",
                        wp_id=wp_id,
                        control_plane_approval_id=approval_id,
                    )
                )
            try:
                await self._approval_gate.reject_for_sensitive_action(
                    approval_id,
                    resolved_by=rejected_by,
                )
            except ApprovalRequiredError as exc:
                logger.warning(
                    "decompose_control_plane_rejection_required",
                    wp_id=wp_id,
                    approval_id=approval_id,
                    error=str(exc),
                )
                return DecompositionApprovalWorkflowResult(
                    request_error(
                        str(exc),
                        "control_plane_rejection_required",
                        wp_id=wp_id,
                    )
                )
            await decomposition.update_status(wp_id, REJECTED, approved_by=rejected_by)
            event = self._create_event(
                EventTypes.PM_DECOMPOSE_COMPLETED,
                {
                    "wp_id": wp_id,
                    "status": "rejected",
                    "reason": rejection_reason.to_event_payload(),
                    "user_story_count": 0,
                    "task_count": 0,
                },
            )
            await self._stage_event(decomposition, event)
            await decomposition.commit()

        logger.info(
            "decompose_rejected",
            wp_id=wp_id,
            operator_hash=hash_identifier(rejected_by),
            reason_hash=hash_identifier(rejection_reason.text),
            reason_length=rejection_reason.length,
        )
        return DecompositionApprovalWorkflowResult(
            {"subject": subject},
            (StagedPJMEvent(event, wp_id=wp_id),),
        )

    async def _write_to_openproject(
        self,
        *,
        wp_id: WorkPackageId,
        project_id: OpenProjectProjectId,
        assignee_id: int | None,
        wbs_result: dict,
    ) -> tuple[int, int, dict]:
        if wbs_result.get("type") == "task_refinement":
            op_result = await self._op_writer.write_task_subtasks(
                parent_wp_id=wp_id,
                project_id=project_id,
                subtasks=wbs_result.get("subtasks", []),
                assignee_id=assignee_id,
            )
            story_count = 0
            task_count = op_result.get("tasks_created", 0)
        else:
            op_result = await self._op_writer.write_wbs(
                parent_wp_id=wp_id,
                project_id=project_id,
                wbs_result=wbs_result,
                assignee_id=assignee_id,
            )
            story_count = len(wbs_result.get("subtasks", []))
            task_count = sum(
                len(story.get("children", [])) for story in wbs_result.get("subtasks", [])
            )

        logger.info(
            "decompose_written_to_op",
            wp_id=wp_id,
            story_count=story_count,
            task_count=task_count,
            result_keys=sorted(op_result.keys()),
        )
        return story_count, task_count, op_result

    def _build_dev_handoff_event(
        self,
        *,
        wp_id: WorkPackageId,
        wbs_result: dict,
        final_status: DecompositionStatus,
        written_tasks: list[dict] | None = None,
        project_id: OpenProjectProjectId,
    ) -> Event | None:
        if final_status != APPROVED:
            return None
        dev_tasks = (
            written_tasks if written_tasks is not None else self._build_dev_tasks(wp_id, wbs_result)
        )
        if not dev_tasks:
            logger.warning("no_dev_tasks_extracted", wp_id=wp_id)
            return None
        context = wbs_result.get("delivery_context", {})
        if written_tasks is not None:
            context = {**context, "project_id": project_id, **wbs_result["native_delivery_claim"]}
        payload = {"wp_id": wp_id, "tasks": dev_tasks, "delivery_context": context}
        if written_tasks is not None:
            payload = PMTasksReadyForDevPayload.model_validate(payload).model_dump(mode="json")
        return Event.create(
            event_type=EventTypes.PM_TASKS_READY_FOR_DEV,
            source_agent="pjm-agent",
            trace_id=context.get("trace_id"),
            payload=payload,
        )

    def _build_dev_tasks(self, wp_id: WorkPackageId, decompose_result: dict) -> list[dict]:
        """Build the dev-agent handoff payload from an approved decomposition."""
        if decompose_result.get("type") == "task_refinement":
            return [
                {
                    "id": wp_id * 10000 + idx + 1,
                    "title": task.get("subject", ""),
                    "description": "",
                    "estimated_hours": task.get("estimated_hours", 8),
                    "parent_story": "",
                    "related_files": [],
                }
                for idx, task in enumerate(decompose_result.get("subtasks", []))
            ]

        dev_tasks = []
        child_idx = 0
        for story in decompose_result.get("subtasks", []):
            for child in story.get("children", []):
                child_idx += 1
                dev_tasks.append(
                    {
                        "id": wp_id * 10000 + child_idx,
                        "title": child.get("subject", ""),
                        "description": "",
                        "estimated_hours": child.get("estimated_hours", 8),
                        "parent_story": story.get("subject", ""),
                        "related_files": [],
                    }
                )
        return dev_tasks

    async def _stage_event(
        self,
        transaction: PJMDecompositionTransaction,
        event: Event,
    ) -> None:
        await transaction.stage_event(event)
