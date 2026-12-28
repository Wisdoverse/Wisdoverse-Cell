"""Approval and write workflow for PJM decomposition records."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Protocol

from pydantic import ValidationError

from shared.control_plane import ApprovalGateService
from shared.control_plane.models import ApprovalCategory, ApprovalRequest, ApprovalStatus
from shared.core import request_error
from shared.core.identifiers import OpenProjectProjectId, WorkPackageId, is_valid_work_package_id
from shared.schemas.event import Event, EventTypes
from shared.schemas.event_payloads import PMTasksReadyForDevPayload
from shared.schemas.native_delivery import (
    NativeChildProjectionRequest,
    NativeDeliveryContext,
    NativeWbsReview,
    native_task_hash,
)
from shared.utils.logger import get_logger

from .decomposition_ports import (
    DecompositionSnapshot,
    PJMDecompositionStore,
    PJMDecompositionTransaction,
)
from .domain.decomposition_proposal import (
    legacy_delivery_trace,
    legacy_proposal_resources,
    legacy_proposal_scope,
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
    native_wbs_review,
    wbs_approval_resources,
)
from .domain.openproject_write import OpenProjectWritePlan
from .legacy_decomposition_approval import legacy_approval_matches, legacy_approval_trace_matches

if TYPE_CHECKING:
    from .openproject_write_workflow import OpenProjectWriteWorkflow

logger = get_logger("pjm_agent.decomposition_approval_workflow")


def _approval_expired(expiry: datetime | None) -> bool:
    if expiry is None:
        return False
    if expiry.utcoffset() is None:
        expiry = expiry.replace(tzinfo=UTC)
    return expiry <= datetime.now(UTC)


class PJMOpenProjectWriterPort(Protocol):
    @property
    def uses_default_types(self) -> bool: ...

    async def write_wbs(
        self,
        parent_wp_id: WorkPackageId,
        project_id: OpenProjectProjectId,
        wbs_result: dict,
        assignee_id: int | None = None,
    ) -> dict:
        """Write a decomposition WBS to OpenProject."""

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
        write_workflow: OpenProjectWriteWorkflow,
        company_id: str,
        write_target: str,
    ) -> None:
        self._decomposition_store = decomposition_store
        self._approval_gate = approval_gate
        self._op_writer = op_writer
        self._push = push_service
        self._create_event = create_event_fn
        self._write_workflow = write_workflow
        self._company_id = company_id
        self._write_target = write_target

    async def get_native_delivery(
        self,
        wp_id: WorkPackageId,
        scope: NativeDeliveryScope,
        delivery_run_id: str | None = None,
    ) -> dict | None:
        record = await self._read_snapshot(wp_id)
        if not record or not scope.matches(record.decompose_result.get("delivery_context", {})):
            return None
        claim = record.decompose_result.get("native_delivery_claim", {})
        if delivery_run_id is not None and claim.get("delivery_run_id") != delivery_run_id:
            return None
        return await self._native_delivery_projection(record)

    async def _native_wbs_approval(self, record: DecompositionSnapshot) -> ApprovalRequest | None:
        result = record.decompose_result or {}
        approval_id = result.get("control_plane_approval_id")
        if not approval_id or result.get("type") not in (None, "wbs"):
            return None
        if "native_write_target" in result:
            if result["native_write_target"] != self._write_target:
                return None
        elif not self._op_writer.uses_default_types:
            return None
        try:
            plan = OpenProjectWritePlan.from_result(result)
            resources = wbs_approval_resources(record.project_id, record.wp_id, result)
        except (TypeError, ValueError):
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
            or approval.affected_resources != resources
        ):
            return None
        if _approval_expired(approval.expires_at):
            return None
        if "native_wbs_review_version" in result or "native_wbs_review" in approval.metadata:
            try:
                expected = native_wbs_review(
                    record.project_id, record.wp_id, result.get("native_wbs_review_version"),
                    resources[2], plan,
                )
                reviewed = NativeWbsReview.model_validate(approval.metadata.get("native_wbs_review"))
            except ValueError:
                return None
            if reviewed != expected or (
                approval.status == ApprovalStatus.APPROVED
                and approval.metadata.get("reviewed_intent_hash") != expected.intent_hash
            ):
                return None
        return approval

    async def _native_delivery_projection(self, record: DecompositionSnapshot) -> dict:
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
        proposal_id: str | None = None,
        release: NativeDeliveryRelease | None = None,
    ) -> DecompositionApprovalWorkflowResult:
        if release is not None:
            return await self._release_native_delivery(wp_id, release)
        return await self._decide_legacy_proposal(
            wp_id, approved_by, proposal_id, ApprovalStatus.APPROVED
        )

    async def reject_decomposition(
        self,
        wp_id: WorkPackageId,
        rejected_by: str,
        reason: str = "",
        *,
        proposal_id: str | None = None,
    ) -> DecompositionApprovalWorkflowResult:
        return await self._decide_legacy_proposal(
            wp_id, rejected_by, proposal_id, ApprovalStatus.REJECTED, reason
        )

    async def _read_snapshot(self, wp_id: WorkPackageId) -> DecompositionSnapshot | None:
        async with self._decomposition_store.transaction() as decomposition:
            record = await decomposition.get_by_wp_id(wp_id)
            return DecompositionSnapshot.from_record(record) if record is not None else None

    async def _decide_legacy_proposal(
        self,
        wp_id: WorkPackageId,
        operator: str,
        proposal_id: str | None,
        verdict: ApprovalStatus,
        reason: str = "",
    ) -> DecompositionApprovalWorkflowResult:
        snapshot = await self._read_snapshot(wp_id)
        if snapshot is None or snapshot.status != PENDING:
            return DecompositionApprovalWorkflowResult(None)
        plan = snapshot.decompose_result
        context = plan.get("delivery_context", {}) if isinstance(plan, dict) else None
        if not isinstance(context, dict):
            return self._denial(
                wp_id, "The saved proposal has invalid delivery context.",
                "decomposition_proposal_invalid",
            )
        if context.get("native_intake"):
            if verdict == ApprovalStatus.APPROVED:
                return self._denial(
                    wp_id, "Native delivery requires a control-plane release.",
                    "control_plane_delivery_release_required",
                )
            return self._denial(
                wp_id, "Resolve native WBS approval through the control plane.",
                "control_plane_wbs_resolution_required",
            )
        if not operator.strip():
            return self._denial(
                wp_id, "A human operator is required.", "decomposition_operator_required",
            )
        if not proposal_id or proposal_id != plan.get("proposal_id"):
            return self._denial(
                wp_id, "Review the current proposal before deciding.",
                "decomposition_proposal_mismatch",
            )
        if "openproject_write" in plan or not self._has_proposal_binding(snapshot):
            return self._denial(
                wp_id, "The saved proposal is no longer valid for this target.",
                "decomposition_proposal_invalid",
            )
        approved = verdict == ApprovalStatus.APPROVED
        if approved:
            try:
                OpenProjectWritePlan.from_result(plan)
            except ValueError:
                return self._denial(
                    wp_id,
                    "The saved proposal cannot be written to OpenProject. "
                    "Reject the proposal before retrying decomposition.",
                    "decomposition_proposal_invalid",
                )
        actor = await self._decision_actor(snapshot, verdict, operator=operator)
        if actor is None:
            return self._denial(
                wp_id, "The control-plane approval does not authorize this decision.",
                "control_plane_approval_required",
            )
        events: tuple[StagedPJMEvent, ...] = ()
        try:
            async with self._decomposition_store.transaction() as decomposition:
                locked = await decomposition.get_by_wp_id(wp_id, for_update=True)
                if locked is None or DecompositionSnapshot.from_record(locked) != snapshot:
                    return self._denial(
                        wp_id, "The proposal changed. Read the current decomposition.",
                        "decomposition_proposal_changed",
                    )
                if approved:
                    plan = {
                        **plan,
                        "openproject_write": {"confirmed_ids": [], "pending_marker": None},
                    }
                    updated = await decomposition.update_status(
                        wp_id, WRITING, approved_by=actor, decompose_result=plan,
                    )
                else:
                    updated = await decomposition.update_status(wp_id, REJECTED, approved_by=actor)
                if not updated:
                    return self._denial(
                        wp_id, "The proposal changed. Read the current decomposition.",
                        "decomposition_proposal_changed",
                    )
                if not approved:
                    reason = reason if actor == operator else ""
                    event = self._create_event(
                        EventTypes.PM_DECOMPOSE_COMPLETED,
                        {
                            "wp_id": wp_id,
                            "status": "rejected",
                            "reason": DecompositionRejectionReason.from_text(reason).to_event_payload(),
                            "user_story_count": 0,
                            "task_count": 0,
                        },
                        trace_id=legacy_delivery_trace(plan),
                    )
                    await self._stage_event(decomposition, event)
                    events = (StagedPJMEvent(event, wp_id=wp_id),)
                await decomposition.commit()
        except Exception as exc:
            logger.warning("decomposition_decision_commit_unconfirmed", error_type=type(exc).__name__)
            return self._denial(
                wp_id, "The decision could not be confirmed. Read the current decomposition.",
                "decomposition_decision_unconfirmed",
            )
        if approved:
            return await self._write_legacy(snapshot, actor, plan)
        return DecompositionApprovalWorkflowResult({"subject": plan.get("summary", "")}, events)

    def _has_proposal_binding(self, snapshot: DecompositionSnapshot) -> bool:
        plan = snapshot.decompose_result
        context = plan.get("delivery_context", {}) if isinstance(plan, dict) else None
        if (
            not isinstance(context, dict)
            or context.get("company_id") not in (None, self._company_id)
            or not isinstance(plan.get("proposal_id"), str)
            or not plan["proposal_id"].strip()
            or type(plan.get("proposal_requires_approval")) is not bool
            or not self._write_target
            or plan.get("proposal_scope") != legacy_proposal_scope(
                self._company_id, snapshot.project_id, snapshot.wp_id, snapshot.assignee_id,
                self._write_target,
            )
        ):
            return False
        try:
            return plan.get("proposal_resources") == legacy_proposal_resources(
                snapshot.project_id, snapshot.wp_id, plan,
            )
        except (TypeError, ValueError):
            return False

    async def _read_legacy_approval(self, snapshot: DecompositionSnapshot) -> ApprovalRequest | None:
        plan = snapshot.decompose_result
        try:
            approval = await self._approval_gate.get_sensitive_action_approval(
                plan["control_plane_approval_id"]
            )
        except Exception as exc:
            logger.warning("decomposition_approval_read_failed", error_type=type(exc).__name__)
            return None
        if not approval or not legacy_approval_matches(
            approval, snapshot, self._company_id, plan["proposal_resources"]
        ):
            return None
        if (
            not legacy_approval_trace_matches(approval.trace_id, plan.get("proposal_trace_id"))
            or plan.get("proposal_lineage") != {
                "run_id": approval.run_id,
                "goal_id": approval.goal_id,
                "work_item_id": approval.work_item_id,
            }
        ):
            return None
        if _approval_expired(approval.expires_at):
            return None
        return approval

    async def _decision_actor(
        self,
        snapshot: DecompositionSnapshot,
        verdict: ApprovalStatus,
        *,
        operator: str | None = None,
    ) -> str | None:
        approval_id = snapshot.decompose_result.get("control_plane_approval_id")
        if approval_id is None:
            if self._approval_gate.enforced or snapshot.decompose_result["proposal_requires_approval"]:
                return None
            return operator if operator is not None else snapshot.approved_by
        if not isinstance(approval_id, str) or not approval_id.strip():
            return None
        approval = await self._read_legacy_approval(snapshot)
        if approval and approval.status == ApprovalStatus.PENDING and operator is not None:
            if approval.resolved_by or approval.resolved_at:
                return None
            try:
                resolve = (
                    self._approval_gate.approve_for_sensitive_action
                    if verdict == ApprovalStatus.APPROVED
                    else self._approval_gate.reject_for_sensitive_action
                )
                await resolve(approval_id, resolved_by=operator)
            except Exception as exc:
                logger.warning("decomposition_approval_resolution_unconfirmed", error_type=type(exc).__name__)
            approval = await self._read_legacy_approval(snapshot)
        if (
            approval
            and approval.status == verdict
            and approval.resolved_by
            and approval.resolved_by.strip()
            and approval.resolved_at
        ):
            return approval.resolved_by
        return None

    async def resume_legacy_write(
        self, snapshot: DecompositionSnapshot
    ) -> DecompositionApprovalWorkflowResult:
        wp_id = snapshot.wp_id
        blocked = self._denial(
            wp_id, "Review the saved OpenProject write before retrying.",
            "openproject_reconciliation_required", status=snapshot.status,
        )
        plan = snapshot.decompose_result
        if (
            snapshot.status not in {WRITING, WRITE_FAILED}
            or not self._has_proposal_binding(snapshot)
            or plan.get("delivery_context", {}).get("native_intake")
            or not isinstance(plan.get("openproject_write"), dict)
            or not snapshot.approved_by
            or not snapshot.approved_by.strip()
        ):
            return blocked
        actor = await self._decision_actor(snapshot, ApprovalStatus.APPROVED)
        if actor != snapshot.approved_by:
            return self._denial(
                wp_id, "The recorded approval does not authorize resuming this write.",
                "control_plane_approval_required", status=snapshot.status,
            )
        async with self._decomposition_store.transaction() as decomposition:
            locked = await decomposition.get_by_wp_id(wp_id, for_update=True)
            if locked is None:
                return blocked
            current = DecompositionSnapshot.from_record(locked)
            if (
                current.status not in {WRITING, WRITE_FAILED}
                or current.id != snapshot.id
                or current.approved_by != actor
                or not isinstance(current.decompose_result.get("openproject_write"), dict)
                or current.decompose_result.get("control_plane_approval_id")
                != plan.get("control_plane_approval_id")
                or current.decompose_result.get("proposal_resources") != plan["proposal_resources"]
                or not self._has_proposal_binding(current)
            ):
                return blocked
        return await self._write_legacy(current, actor, current.decompose_result)

    async def _write_legacy(
        self, snapshot: DecompositionSnapshot, actor: str, plan: dict
    ) -> DecompositionApprovalWorkflowResult:
        response, events = await self._write_workflow.run(
            wp_id=snapshot.wp_id,
            project_id=snapshot.project_id,
            assignee_id=snapshot.assignee_id,
            record_id=snapshot.id,
            approved_by=actor,
            wbs_result=plan,
        )
        return DecompositionApprovalWorkflowResult(
            response, tuple(StagedPJMEvent(event, wp_id=snapshot.wp_id) for event in events)
        )

    @staticmethod
    def _denial(
        wp_id: WorkPackageId, message: str, code: str, **details: str
    ) -> DecompositionApprovalWorkflowResult:
        return DecompositionApprovalWorkflowResult(request_error(message, code, wp_id=wp_id, **details))

    async def _release_native_delivery(
        self, wp_id: WorkPackageId, release: NativeDeliveryRelease
    ) -> DecompositionApprovalWorkflowResult:
        record = await self._read_snapshot(wp_id)
        if record is None:
            return DecompositionApprovalWorkflowResult(None)
        wbs_result = record.decompose_result
        context = wbs_result.get("delivery_context", {})
        if not release.scope.matches(context):
            return DecompositionApprovalWorkflowResult(None)
        if wbs_result.get("control_plane_approval_id") != release.wbs_approval_id:
            raise NativeDeliveryConflict("wbs_approval_mismatch")
        claim = {
            "delivery_run_id": release.delivery_run_id,
            "wbs_approval_id": release.wbs_approval_id,
        }
        existing = wbs_result.get("native_delivery_claim")
        if existing and existing != claim:
            raise NativeDeliveryConflict("delivery_run_conflict")
        if existing or record.status != PENDING:
            return DecompositionApprovalWorkflowResult(await self._native_delivery_projection(record))

        approval = await self._native_wbs_approval(record)
        if (
            not approval
            or approval.status != ApprovalStatus.APPROVED
            or not approval.resolved_by
            or not approval.resolved_at
        ):
            raise NativeDeliveryConflict("wbs_approval_required")
        project_id = record.project_id
        assignee_id = record.assignee_id
        try:
            NativeDeliveryContext.model_validate({**context, "project_id": project_id, **claim})
        except ValidationError as exc:
            raise NativeDeliveryConflict("delivery_context_invalid") from exc
        wbs_result = {**wbs_result, "native_delivery_claim": claim}
        async with self._decomposition_store.transaction() as decomposition:
            locked = await decomposition.get_by_wp_id(wp_id, for_update=True)
            if locked is None:
                return DecompositionApprovalWorkflowResult(None)
            current = DecompositionSnapshot.from_record(locked)
            if current == record:
                if "native_wbs_review_version" in wbs_result:
                    # The digest distinguishes JSON types that Python equality equates.
                    try:
                        resources = wbs_approval_resources(
                            current.project_id, current.wp_id, current.decompose_result,
                        )
                    except (TypeError, ValueError):
                        raise NativeDeliveryConflict("wbs_approval_required") from None
                    if resources != approval.affected_resources:
                        raise NativeDeliveryConflict("wbs_approval_required")
                if not await decomposition.update_status(
                    wp_id, WRITING, approved_by=approval.resolved_by, decompose_result=wbs_result,
                ):
                    raise NativeDeliveryConflict("delivery_run_conflict")
                await decomposition.commit()
        if current != record:
            if current.decompose_result.get("native_delivery_claim") != claim:
                raise NativeDeliveryConflict("delivery_run_conflict")
            return DecompositionApprovalWorkflowResult(await self._native_delivery_projection(current))

        staged_events: list[StagedPJMEvent] = []
        native_write = {"requires_reconciliation": True}
        try:
            op_result = await self._op_writer.write_wbs(
                parent_wp_id=wp_id,
                project_id=project_id,
                assignee_id=assignee_id,
                wbs_result=wbs_result,
            )
            planned_stories = len(wbs_result.get("subtasks", []))
            planned_tasks = sum(
                len(story.get("children", [])) for story in wbs_result.get("subtasks", [])
            )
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
                    is_valid_work_package_id(value) and value != wp_id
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
            if dev_event is not None:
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
                await decomposition.update_status(
                    wp_id, final_status, decompose_result={**wbs_result, "native_write": native_write},
                )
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
            completion_event = self._create_event(
                EventTypes.PM_DECOMPOSE_COMPLETED,
                {
                    "wp_id": wp_id,
                    "status": "write_failed",
                    "user_story_count": 0,
                    "task_count": 0,
                },
            )
            try:
                current = None
                async with self._decomposition_store.transaction() as decomposition:
                    locked = await decomposition.get_by_wp_id(wp_id, for_update=True)
                    if locked and locked.status == APPROVED:
                        current = DecompositionSnapshot.from_record(locked)
                    else:
                        await decomposition.update_status(
                            wp_id,
                            WRITE_FAILED,
                            decompose_result={
                                **wbs_result,
                                "native_write": {**native_write, "requires_reconciliation": True},
                            },
                        )
                        await self._stage_event(decomposition, completion_event)
                        await decomposition.commit()
                        staged_events.append(StagedPJMEvent(completion_event, wp_id=wp_id))
                if current is not None:
                    return DecompositionApprovalWorkflowResult(
                        await self._native_delivery_projection(current)
                    )
            except Exception as inner_exc:
                logger.error(
                    "decompose_write_failed_status_update_error",
                    wp_id=wp_id,
                    error_type=type(inner_exc).__name__,
                )
            try:
                await self._push.send_decompose_failure(
                    wp_id=wp_id,
                    subject=wbs_result.get("summary", f"WP#{wp_id}"),
                    error_message="OpenProject writes require reconciliation.",
                )
            except Exception as notify_exc:
                logger.warning(
                    "write_failed_notify_error",
                    wp_id=wp_id,
                    error_type=type(notify_exc).__name__,
                )

        return DecompositionApprovalWorkflowResult(
            await self.get_native_delivery(wp_id, release.scope, release.delivery_run_id),
            tuple(staged_events),
        )

    def _build_dev_handoff_event(
        self,
        *,
        wp_id: WorkPackageId,
        wbs_result: dict,
        final_status: DecompositionStatus,
        written_tasks: list[dict],
        project_id: OpenProjectProjectId,
    ) -> Event | None:
        if final_status != APPROVED or not written_tasks:
            return None
        context = {
            **wbs_result["delivery_context"],
            "project_id": project_id,
            **wbs_result["native_delivery_claim"],
        }
        payload = PMTasksReadyForDevPayload.model_validate(
            {"wp_id": wp_id, "tasks": written_tasks, "delivery_context": context}
        )
        return Event.create(
            event_type=EventTypes.PM_TASKS_READY_FOR_DEV,
            source_agent="pjm-agent",
            trace_id=context.get("trace_id"),
            payload=payload.model_dump(mode="json"),
        )

    async def _stage_event(
        self,
        transaction: PJMDecompositionTransaction,
        event: Event,
    ) -> None:
        await transaction.stage_event(event)
