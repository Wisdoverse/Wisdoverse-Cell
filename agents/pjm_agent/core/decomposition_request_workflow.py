"""Request-time decomposition workflow for PJM work packages."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Protocol

from shared.control_plane import ApprovalCategory, ApprovalGateService, ApprovalRequiredError
from shared.control_plane.context import get_current_run_context
from shared.control_plane.models import ApprovalRequest, ApprovalStatus
from shared.core import FeishuMessengerPort, request_error
from shared.core.identifiers import OpenProjectProjectId, WorkPackageId
from shared.observability.privacy import hash_identifier
from shared.schemas.agent import RetryableEventError
from shared.schemas.event import Event, EventTypes
from shared.utils.logger import get_logger

from ..models.schemas import DecomposePayload, TaskCheckResult, WBSResult
from .card_ports import PJMCardRendererPort
from .config import PJMCoreConfig
from .decompose import DecomposeError
from .decomposition_ports import (
    DecompositionSnapshot,
    PJMDecompositionStore,
    PJMDecompositionTransaction,
)
from .domain.decomposition_policy import (
    PRIVATE_RETRY_KEYS,
    RETRY_CLOSED_APPROVAL_ID,
    RETRY_EVENT_ID,
    RETRY_PROPOSAL,
    RETRY_SCOPE,
    DecompositionWorkflowPolicy,
)
from .domain.decomposition_proposal import (
    bind_legacy_proposal,
    has_native_decomposition_evidence,
    legacy_delivery_scope_valid,
    legacy_proposal_resources,
    legacy_proposal_scope,
    legacy_retry_scope_matches,
)
from .domain.lifecycle.decomposition_lifecycle import FAILED, PENDING
from .domain.native_delivery import native_wbs_review, wbs_approval_resources
from .domain.openproject_write import OpenProjectWritePlan
from .legacy_decomposition_approval import legacy_approval_matches, legacy_approval_trace_matches

logger = get_logger("pjm_agent.decomposition_request_workflow")


class PJMDecompositionEnginePort(Protocol):
    async def decompose(
        self,
        *,
        wp_id: WorkPackageId,
        subject: str,
        description: str,
        wp_type: str,
        project_name: str = "",
        assignee: str = "",
    ) -> WBSResult:
        """Generate a work-breakdown structure from a work package."""

    async def check_task_detail(
        self,
        *,
        wp_id: WorkPackageId,
        subject: str,
        description: str,
        project_name: str = "",
        assignee: str = "",
    ) -> TaskCheckResult:
        """Check whether a task needs refinement subtasks."""


class PJMDecompositionFailurePushPort(Protocol):
    async def send_decompose_failure(
        self,
        wp_id: WorkPackageId,
        subject: str,
        error_message: str,
    ) -> bool:
        """Notify operators that decomposition failed before approval."""


class DecompositionRequestWorkflow:
    """Owns decomposition request intake, persistence, approval, and cards."""

    def __init__(
        self,
        *,
        decomposition_store: PJMDecompositionStore,
        decompose_service: PJMDecompositionEnginePort,
        push_service: PJMDecompositionFailurePushPort,
        approval_gate: ApprovalGateService,
        create_event_fn: Callable[..., Event],
        config: PJMCoreConfig,
        write_target: str,
        messenger: FeishuMessengerPort | None = None,
        card_renderer: PJMCardRendererPort | None = None,
    ) -> None:
        self._decomposition_store = decomposition_store
        self._decompose = decompose_service
        self._push = push_service
        self._approval_gate = approval_gate
        self._create_event = create_event_fn
        self._config = config
        self._write_target = write_target
        self._messenger = messenger
        self._card_renderer = card_renderer
        self._workflow_policy = DecompositionWorkflowPolicy()

    def validate_decompose_event(self, event: Event) -> DecomposePayload:
        """Validate the event payload and its delivery context."""
        payload = DecomposePayload.model_validate(event.payload)
        if payload.company_id is not None and payload.company_id != self._config.company_id:
            raise ValueError("delivery_handoff_company_mismatch")
        if payload.native_intake is None and not legacy_delivery_scope_valid(
            self._config.company_id, payload.goal_id, payload.work_item_id, event.metadata.trace_id,
        ):
            raise ValueError("delivery_handoff_scope_invalid")
        if payload.native_intake is not None and (
            event.source_agent != "requirement-manager"
            or payload.wp_type != "Feature"
            or not all(
                (
                    payload.company_id,
                    payload.requirement_id,
                    payload.requirement_hash,
                    payload.goal_id,
                    payload.work_item_id,
                )
            )
        ):
            raise ValueError("native_intake_handoff_context_invalid")
        return payload

    async def handle_decompose(self, event: Event) -> list[Event]:
        """Handle a SYNC_TASK_NEEDS_DECOMPOSE event."""
        is_retry = event.source_agent == "pjm-agent"
        try:
            payload = self.validate_decompose_event(event)
            return await self._process_decompose(event, payload, is_retry=is_retry)
        except Exception as exc:
            if not is_retry or isinstance(exc, RetryableEventError):
                raise
            raise RetryableEventError("PJM could not complete its decomposition retry.") from exc

    async def _process_decompose(
        self, event: Event, payload: DecomposePayload, *, is_retry: bool
    ) -> list[Event]:
        wp_id = WorkPackageId(payload.wp_id)
        project_id = OpenProjectProjectId(payload.project_id)
        subject = payload.subject
        description = payload.description
        wp_type = payload.wp_type
        project_name = payload.project_name
        assignee = payload.assignee
        assignee_id = payload.assignee_id
        trace_id = event.metadata.trace_id

        logger.info(
            "decompose_start",
            wp_id=wp_id,
            trace_id=trace_id,
        )

        retry_snapshot = None
        async with self._decomposition_store.transaction() as decomposition:
            # A locking read can miss a row that a concurrent retry replaces.
            existing = await decomposition.get_by_wp_id(wp_id, for_update=is_retry)
            intake_decision = self._workflow_policy.intake_decision(
                existing.status if existing else None
            )
            existing_result = (
                existing.decompose_result
                if existing is not None and existing.decompose_result is not None
                else {}
            )
            existing_context = (
                existing_result.get("delivery_context", {}) if isinstance(existing_result, dict) else None
            )
            blocked = (
                not isinstance(existing_context, dict)
                or has_native_decomposition_evidence(existing_result, existing_context)
                or "openproject_write" in existing_result
            )
            if (
                is_retry
                and not blocked
                and existing is not None
                and existing_result.get(RETRY_EVENT_ID) == event.event_id
                and self._workflow_policy.retry_decision(existing.status).allowed
            ):
                retry_snapshot = DecompositionSnapshot.from_record(existing)
            elif (
                blocked
                or is_retry
                or RETRY_EVENT_ID in existing_result
                or not PRIVATE_RETRY_KEYS.isdisjoint(existing_result)
                or intake_decision.should_skip
            ):
                logger.info(
                    "decompose_skip_duplicate",
                    wp_id=wp_id,
                    status=intake_decision.existing_status,
                )
                return []
            elif existing and intake_decision.should_replace_existing:
                failed_snapshot = DecompositionSnapshot.from_record(existing)
                locked = await decomposition.get_by_wp_id(wp_id, for_update=True)
                if locked is None or DecompositionSnapshot.from_record(locked) != failed_snapshot:
                    return []
                await decomposition.delete_by_wp_id(wp_id)
                await decomposition.commit()

        requires_approval = bool(self._approval_gate.enabled)
        if retry_snapshot is not None and not legacy_retry_scope_matches(
            retry_snapshot.decompose_result, company_id=self._config.company_id,
            write_target=self._write_target, requires_approval=requires_approval,
            project_id=retry_snapshot.project_id, wp_id=retry_snapshot.wp_id,
            assignee_id=retry_snapshot.assignee_id, event_id=event.event_id,
            payload=event.payload, trace_id=trace_id,
        ):
            raise RetryableEventError("The decomposition retry scope does not match the saved record.")

        delivery_context: dict = {}
        if payload.requirement_id is not None:
            delivery_context = {
                "company_id": payload.company_id,
                "requirement_id": payload.requirement_id,
                "requirement_hash": payload.requirement_hash,
                "goal_id": payload.goal_id,
                "work_item_id": payload.work_item_id,
                "trace_id": trace_id,
                "handoff_event_id": event.event_id,
            }
        if payload.native_intake is not None:
            delivery_context["native_intake"] = payload.native_intake.model_dump()

        if retry_snapshot is not None and RETRY_PROPOSAL in retry_snapshot.decompose_result:
            return await self._submit_retry_proposal(retry_snapshot, payload, delivery_context, trace_id)
        durable_retry = retry_snapshot is not None and requires_approval

        approval_id = None
        try:
            if wp_type == "Task":
                result_dict = await self._handle_task_check(
                    wp_id=wp_id,
                    project_id=project_id,
                    subject=subject,
                    description=description,
                    project_name=project_name,
                    assignee=assignee,
                    assignee_id=assignee_id,
                    trace_id=trace_id,
                    delivery_context=delivery_context,
                    retry_snapshot=retry_snapshot,
                )
                if result_dict is None:
                    return []
            else:
                result = await self._decompose.decompose(
                    wp_id=wp_id,
                    subject=subject,
                    description=description,
                    wp_type=wp_type,
                    project_name=project_name,
                    assignee=assignee,
                )
                result_dict = result.model_dump()
            if delivery_context:
                result_dict["delivery_context"] = delivery_context
            if not durable_retry:
                approval_id = await self.request_decomposition_approval(
                    wp_id=wp_id,
                    project_id=project_id,
                    subject=subject,
                    result_dict=result_dict,
                    trace_id=trace_id,
                    assignee_id=assignee_id,
                    retrying=retry_snapshot is not None,
                )
        except DecomposeError as exc:
            if wp_type == "Task":
                raise
            return await self._handle_decompose_failure(
                wp_id=wp_id,
                project_id=project_id,
                assignee_id=assignee_id,
                trace_id=trace_id,
                error=exc,
                delivery_context=delivery_context,
                retry_snapshot=retry_snapshot,
            )
        if durable_retry:
            assert retry_snapshot is not None
            saved = await self._save_retry_proposal(retry_snapshot, result_dict, subject, trace_id)
            if saved is None:
                return []
            return await self._submit_retry_proposal(saved, payload, delivery_context, trace_id)
        if payload.native_intake is not None and not approval_id:
            raise ApprovalRequiredError("native_intake_requires_control_plane_approval")
        if approval_id:
            result_dict["control_plane_approval_id"] = approval_id
        try:
            if not await self._save_proposal(
                wp_id=wp_id,
                project_id=project_id,
                result_dict=result_dict,
                assignee_id=assignee_id,
                retry_snapshot=retry_snapshot,
            ):
                return []
        except Exception as exc:
            logger.error(
                "task_check_save_failed" if wp_type == "Task" else "decompose_save_failed",
                wp_id=wp_id,
                error_type=type(exc).__name__,
            )
            raise
        return await self._complete_proposal(wp_id, subject, result_dict, trace_id)

    async def _complete_proposal(
        self, wp_id: WorkPackageId, subject: str, result: dict, trace_id: str | None,
    ) -> list[Event]:
        subtasks = result["subtasks"]
        if result.get("type") == "task_refinement":
            story_count, task_count = 0, len(subtasks)
            logger.info("task_check_needs_refinement", wp_id=wp_id, subtasks=task_count, trace_id=trace_id)
            await self._send_task_refinement_approval_card(
                wp_id=wp_id,
                subject=subject,
                reason=result["reason"],
                subtasks=subtasks,
                proposal_id=result["proposal_id"],
            )
        else:
            story_count = len(subtasks)
            task_count = sum(len(story["children"]) for story in subtasks)
            logger.info("decompose_done", wp_id=wp_id, stories=story_count, tasks=task_count, trace_id=trace_id)
            if not result.get("delivery_context", {}).get("native_intake"):
                await self._send_decomposition_approval_card(wp_id=wp_id, subject=subject, result_dict=result)
        return [
            self._create_event(
                EventTypes.PM_DECOMPOSE_COMPLETED,
                {
                    "wp_id": wp_id,
                    "status": "pending",
                    "user_story_count": story_count,
                    "task_count": task_count,
                },
                trace_id=trace_id,
            )
        ]

    async def request_decomposition_approval(
        self,
        *,
        wp_id: WorkPackageId,
        project_id: OpenProjectProjectId,
        subject: str,
        result_dict: dict,
        trace_id: str | None,
        assignee_id: int | None = None,
        previous_approval: ApprovalRequest | None = None,
        retrying: bool = False,
    ) -> str | None:
        approval_kwargs = self._native_approval_scope(result_dict)
        requires_approval = self._approval_gate.enforced
        if approval_kwargs:
            result_dict["native_write_target"] = self._write_target
            result_dict["native_wbs_review_version"] = 1
            try:
                resources = wbs_approval_resources(project_id, wp_id, result_dict)
                review = native_wbs_review(
                    project_id, wp_id, result_dict["native_wbs_review_version"], resources[2],
                    OpenProjectWritePlan.from_result(result_dict),
                )
            except (TypeError, ValueError):
                raise DecomposeError("native_wbs_review_invalid") from None
            approval_kwargs["metadata"] = {"native_wbs_review": review.model_dump(mode="json")}
        else:
            requires_approval = bool(self._approval_gate.enabled or requires_approval)
            trace_id = self._bind_legacy_proposal(
                wp_id, project_id, assignee_id, result_dict, trace_id, requires_approval, previous_approval,
            )
            resources = result_dict["proposal_resources"]
            approval_kwargs = {"company_id": self._config.company_id, **result_dict["proposal_lineage"]}
        try:
            approval = await self._approval_gate.request_approval(
                **self._approval_intent(wp_id, subject),
                affected_resources=resources,
                trace_id=trace_id,
                **approval_kwargs,
            )
        except Exception as exc:
            logger.error(
                "decompose_approval_request_failed",
                wp_id=wp_id,
                error_type=type(exc).__name__,
                trace_id=trace_id,
            )
            if requires_approval or retrying:
                raise
            return None

        if approval is None:
            if requires_approval:
                raise ApprovalRequiredError("control_plane_approval_required")
            return None
        result_dict["approval_requested_at"] = approval.created_at.isoformat()
        return approval.approval_id

    @staticmethod
    def _approval_intent(wp_id: WorkPackageId, subject: str) -> dict:
        return {
            "category": ApprovalCategory.CUSTOMER,
            "proposed_action": f"Write approved decomposition for OP WP#{wp_id}",
            "reason": subject.strip() or f"Review the decomposition for OP WP#{wp_id}.",
            "risk": "Creates or refines OpenProject work packages from an AI-generated decomposition.",
            "rollback_note": (
                "Reject the decomposition before OP write; after write, revert created "
                "OpenProject work packages manually."
            ),
        }

    def _bind_legacy_proposal(
        self,
        wp_id: WorkPackageId,
        project_id: OpenProjectProjectId,
        assignee_id: int | None,
        result: dict,
        trace_id: str | None,
        requires_approval: bool,
        previous_approval: ApprovalRequest | None = None,
    ) -> str | None:
        context = result.get("delivery_context", {})
        run_context = get_current_run_context()
        if run_context and run_context.company_id != self._config.company_id:
            raise ApprovalRequiredError("decomposition_approval_company_mismatch")
        trace_id = trace_id or (run_context.trace_id if run_context else None)
        lineage = previous_approval or run_context
        goal_id = context.get("goal_id")
        work_item_id = context.get("work_item_id")
        if lineage:
            if goal_id is None:
                goal_id = lineage.goal_id
            if work_item_id is None:
                work_item_id = lineage.work_item_id
        run_id = lineage.run_id if lineage else None
        if not legacy_delivery_scope_valid(self._config.company_id, goal_id, work_item_id, trace_id, run_id=run_id):
            raise ApprovalRequiredError("decomposition_approval_scope_invalid")
        bind_legacy_proposal(
            result,
            company_id=self._config.company_id,
            project_id=project_id,
            wp_id=wp_id,
            assignee_id=assignee_id,
            trace_id=trace_id,
            requires_approval=requires_approval,
            write_target=self._write_target,
            run_id=run_id,
            goal_id=goal_id,
            work_item_id=work_item_id,
        )
        return trace_id

    async def _save_retry_proposal(
        self, snapshot: DecompositionSnapshot, result: dict, subject: str, trace_id: str | None,
    ) -> DecompositionSnapshot | None:
        trace_id = self._bind_legacy_proposal(
            snapshot.wp_id, snapshot.project_id, snapshot.assignee_id, result, trace_id, True,
        )
        approval = ApprovalRequest(
            **self._approval_intent(snapshot.wp_id, subject),
            company_id=self._config.company_id,
            requested_by="agent:pjm-agent",
            source_agent_id="pjm-agent",
            affected_resources=result["proposal_resources"],
            trace_id=trace_id,
            **result["proposal_lineage"],
        )
        draft = {
            "plan": result,
            "approval": approval.model_dump(mode="json"),
            "handoff_event_id": snapshot.decompose_result[RETRY_EVENT_ID],
        }
        async with self._decomposition_store.transaction() as decomposition:
            if not await self._lock_retry_reservation(decomposition, snapshot):
                return None
            if not await decomposition.update_status(
                snapshot.wp_id, snapshot.status,
                decompose_result={**snapshot.decompose_result, RETRY_PROPOSAL: draft},
            ):
                raise RetryableEventError("PJM could not save the decomposition retry draft.")
            saved = await decomposition.get_by_wp_id(snapshot.wp_id)
            if saved is None:
                raise RetryableEventError("PJM could not read the decomposition retry draft.")
            updated = DecompositionSnapshot.from_record(saved)
            await decomposition.commit()
            return updated

    def _read_retry_proposal(
        self, snapshot: DecompositionSnapshot, payload: DecomposePayload, delivery_context: dict,
        trace_id: str | None,
    ) -> tuple[dict, ApprovalRequest]:
        draft = snapshot.decompose_result[RETRY_PROPOSAL]
        if not isinstance(draft, dict) or set(draft) != {"plan", "approval", "handoff_event_id"}:
            raise ValueError("retry_proposal_invalid")
        plan = draft["plan"]
        handoff_id = draft["handoff_event_id"]
        if not isinstance(plan, dict) or not isinstance(handoff_id, str) or not handoff_id.strip():
            raise ValueError("retry_proposal_invalid")
        approval = ApprovalRequest.model_validate(draft["approval"])
        intent = self._approval_intent(snapshot.wp_id, payload.subject)
        expected_context = {**delivery_context, "handoff_event_id": handoff_id} if delivery_context else {}
        expected_type = "task_refinement" if payload.wp_type == "Task" else None
        if (
            approval.model_dump(mode="json") != draft["approval"]
            or approval.model_dump(include=set(intent)) != intent
            or approval.status != ApprovalStatus.PENDING
            or approval.resolved_by is not None
            or approval.resolved_at is not None
            or approval.company_id != self._config.company_id
            or approval.requested_by != "agent:pjm-agent"
            or approval.source_agent_id != "pjm-agent"
            or not approval.approval_id.strip()
            or approval.approval_id == snapshot.decompose_result.get("control_plane_approval_id")
            or approval.approval_id == snapshot.decompose_result.get(RETRY_CLOSED_APPROVAL_ID)
            or approval.metadata
            or approval.artifact_links
            or plan.get("delivery_context", {}) != expected_context
            or plan.get("type") != expected_type
            or not isinstance(plan.get("proposal_id"), str)
            or not plan["proposal_id"].strip()
            or plan["proposal_id"] == snapshot.decompose_result.get("proposal_id")
            or plan.get("proposal_requires_approval") is not True
            or not self._write_target
            or plan.get("proposal_scope") != legacy_proposal_scope(
                self._config.company_id, snapshot.project_id, snapshot.wp_id, snapshot.assignee_id,
                self._write_target,
            )
            or not legacy_approval_trace_matches(approval.trace_id, plan.get("proposal_trace_id"))
            or (trace_id and trace_id != plan.get("proposal_trace_id"))
            or plan.get("proposal_lineage") != {
                "run_id": approval.run_id, "goal_id": approval.goal_id, "work_item_id": approval.work_item_id,
            }
            or any(
                expected_context.get(key) and expected_context[key] != getattr(approval, key)
                for key in ("goal_id", "work_item_id")
            )
            or not {"openproject_write", "control_plane_approval_id", "approval_requested_at",
                    RETRY_EVENT_ID, *PRIVATE_RETRY_KEYS}.isdisjoint(plan)
            or plan.get("proposal_resources") != approval.affected_resources
            or approval.affected_resources != legacy_proposal_resources(snapshot.project_id, snapshot.wp_id, plan)
        ):
            raise ValueError("retry_proposal_invalid")
        OpenProjectWritePlan.from_result(plan)
        if not isinstance(plan.get("summary"), str) or (
            expected_type == "task_refinement" and not isinstance(plan.get("reason"), str)
        ):
            raise ValueError("retry_proposal_invalid")
        return plan, approval

    async def _submit_retry_proposal(
        self, snapshot: DecompositionSnapshot, payload: DecomposePayload, delivery_context: dict,
        trace_id: str | None,
    ) -> list[Event]:
        plan, request = self._read_retry_proposal(snapshot, payload, delivery_context, trace_id)
        approval = await self._approval_gate.request_approval_once(request)
        expiry = approval.expires_at
        if approval.status != ApprovalStatus.PENDING or (
            expiry is not None and expiry.replace(tzinfo=expiry.tzinfo or UTC) <= datetime.now(UTC)
        ):
            await self._clear_retry_reservation(snapshot, closed_approval_id=approval.approval_id)
            return []
        if approval.resolved_at is not None or approval.resolved_by is not None:
            raise RetryableEventError("The decomposition retry approval has an inconsistent status.")
        result = {
            **plan,
            "control_plane_approval_id": approval.approval_id,
            "approval_requested_at": approval.created_at.isoformat(),
        }
        if not await self._save_proposal(
            wp_id=snapshot.wp_id,
            project_id=snapshot.project_id,
            result_dict=result,
            assignee_id=snapshot.assignee_id,
            retry_snapshot=snapshot,
        ):
            return []
        return await self._complete_proposal(snapshot.wp_id, payload.subject, result, trace_id)

    async def refresh_legacy_proposal(self, snapshot: DecompositionSnapshot) -> dict:
        """Issue a fresh review for an old pending plan with its original lineage."""
        result = snapshot.decompose_result
        approval_id = result.get("control_plane_approval_id")
        context = result.get("delivery_context", {})
        unavailable = request_error(
            "Review the previous approval before refreshing this proposal.",
            "historical_approval_unavailable",
            wp_id=snapshot.wp_id,
        )
        if not isinstance(context, dict) or context.get("company_id") not in (
            None, self._config.company_id,
        ):
            return unavailable
        if approval_id is not None:
            if not isinstance(approval_id, str) or not approval_id.strip():
                return unavailable
            old_approval = await self._read_historical_approval(snapshot, approval_id)
            if old_approval is None:
                return unavailable
        elif context.get("company_id") == self._config.company_id:
            old_approval = None
        else:
            return unavailable

        trace_id = context.get("trace_id") or (old_approval.trace_id if old_approval else None)
        refreshed = {
            key: value
            for key, value in result.items()
            if key not in {"control_plane_approval_id", "approval_requested_at", *PRIVATE_RETRY_KEYS}
        }
        if old_approval:
            refreshed["previous_approval_id"] = old_approval.approval_id
        subject = refreshed.get("summary") or f"WP#{snapshot.wp_id}"
        try:
            new_approval_id = await self.request_decomposition_approval(
                wp_id=snapshot.wp_id,
                project_id=snapshot.project_id,
                subject=subject,
                result_dict=refreshed,
                trace_id=trace_id,
                assignee_id=snapshot.assignee_id,
                previous_approval=old_approval,
            )
        except Exception:
            return request_error(
                "A new approval could not be requested. Retry the proposal refresh.",
                "control_plane_approval_unavailable",
                wp_id=snapshot.wp_id,
            )
        if new_approval_id:
            refreshed["control_plane_approval_id"] = new_approval_id

        changed = request_error(
            "The proposal changed. Read the current decomposition before retrying.",
            "decomposition_proposal_changed",
            wp_id=snapshot.wp_id,
        )
        if old_approval and (
            await self._read_historical_approval(snapshot, old_approval.approval_id) != old_approval
        ):
            return changed
        try:
            async with self._decomposition_store.transaction() as decomposition:
                current = await decomposition.get_by_wp_id(snapshot.wp_id, for_update=True)
                if current is None or DecompositionSnapshot.from_record(current) != snapshot:
                    return changed
                if not await decomposition.update_status(
                    snapshot.wp_id, PENDING, decompose_result=refreshed
                ):
                    return changed
                await decomposition.commit()
        except Exception as exc:
            logger.warning("decomposition_refresh_commit_unconfirmed", error_type=type(exc).__name__)
            return request_error(
                "The refreshed proposal could not be confirmed. Read the current decomposition.",
                "decomposition_decision_unconfirmed",
                wp_id=snapshot.wp_id,
            )

        if refreshed.get("type") == "task_refinement":
            await self._send_task_refinement_approval_card(
                wp_id=snapshot.wp_id,
                subject=subject,
                reason=refreshed.get("reason", ""),
                subtasks=refreshed.get("subtasks", []),
                proposal_id=refreshed["proposal_id"],
            )
        else:
            await self._send_decomposition_approval_card(
                wp_id=snapshot.wp_id,
                subject=subject,
                result_dict=refreshed,
            )
        return {"status": "pending", "wp_id": snapshot.wp_id, "proposal_id": refreshed["proposal_id"]}

    async def _read_historical_approval(
        self, snapshot: DecompositionSnapshot, approval_id: str
    ) -> ApprovalRequest | None:
        try:
            approval = await self._approval_gate.get_sensitive_action_approval(approval_id)
        except Exception as exc:
            logger.warning("historical_approval_read_failed", error_type=type(exc).__name__)
            return None
        if not approval or not legacy_approval_matches(
            approval,
            snapshot,
            self._config.company_id,
            [f"openproject:project:{snapshot.project_id}", f"openproject:wp:{snapshot.wp_id}"],
        ):
            return None
        context = snapshot.decompose_result.get("delivery_context", {})
        context_trace = context.get("trace_id")
        if (
            approval.trace_id is not None
            and context_trace is not None
            and not legacy_approval_trace_matches(approval.trace_id, context_trace)
        ):
            return None
        if any(
            actual is not None and expected is not None and actual != expected
            for actual, expected in (
                (approval.goal_id, context.get("goal_id")),
                (approval.work_item_id, context.get("work_item_id")),
            )
        ):
            return None
        if approval.status in {ApprovalStatus.APPROVED, ApprovalStatus.REJECTED} and (
            not approval.resolved_by or not approval.resolved_by.strip() or not approval.resolved_at
        ):
            return None
        if approval.status == ApprovalStatus.PENDING and (
            approval.resolved_by or approval.resolved_at
        ):
            return None
        return approval

    @staticmethod
    def _native_approval_scope(result_dict: dict) -> dict:
        context = result_dict.get("delivery_context", {})
        intake = context.get("native_intake")
        if not intake:
            return {}
        return {
            "company_id": context["company_id"],
            "goal_id": context["goal_id"],
            "work_item_id": context["work_item_id"],
            "run_id": intake["control_plane_run_id"],
        }

    async def _handle_task_check(
        self,
        wp_id: WorkPackageId,
        project_id: OpenProjectProjectId,
        subject: str,
        description: str,
        project_name: str,
        assignee: str,
        assignee_id: int | None,
        trace_id: str | None,
        delivery_context: dict,
        retry_snapshot: DecompositionSnapshot | None = None,
    ) -> dict | None:
        try:
            check_result = await self._decompose.check_task_detail(
                wp_id=wp_id,
                subject=subject,
                description=description,
                project_name=project_name,
                assignee=assignee,
            )
        except DecomposeError as exc:
            logger.error(
                "task_check_failed", wp_id=wp_id, error_type=type(exc).__name__, trace_id=trace_id
            )
            if retry_snapshot is not None:
                await self._clear_retry_reservation(retry_snapshot)
                return None
            await self._save_decomposition_failure(
                wp_id=wp_id,
                project_id=project_id,
                assignee_id=assignee_id,
                trace_id=trace_id,
                result=request_error(
                    "Task detail could not be checked. Check the decomposition service.",
                    "pm.task_detail_check_failed",
                ),
                delivery_context=delivery_context,
            )
            return None

        if check_result.detailed:
            logger.info(
                "task_check_detailed",
                wp_id=wp_id,
                reason_hash=hash_identifier(check_result.reason),
                reason_length=len(check_result.reason),
            )
        if check_result.detailed or (retry_snapshot is not None and not check_result.subtasks):
            if retry_snapshot is not None:
                await self._clear_retry_reservation(retry_snapshot)
            return None

        return {
            "type": "task_refinement",
            "summary": subject,
            "reason": check_result.reason,
            "subtasks": [task.model_dump() for task in check_result.subtasks],
        }

    async def _save_proposal(
        self,
        *,
        wp_id: WorkPackageId,
        project_id: OpenProjectProjectId,
        result_dict: dict,
        assignee_id: int | None,
        retry_snapshot: DecompositionSnapshot | None,
    ) -> bool:
        async with self._decomposition_store.transaction() as decomposition:
            if retry_snapshot is not None:
                if not await self._lock_retry_reservation(decomposition, retry_snapshot):
                    return False
                if not await decomposition.delete_by_wp_id(wp_id):
                    raise RetryableEventError("PJM could not replace the reserved decomposition.")
            await decomposition.create(
                wp_id=wp_id,
                project_id=project_id,
                decompose_result=result_dict,
                assignee_id=assignee_id,
            )
            await decomposition.commit()
        return True

    async def _clear_retry_reservation(
        self, snapshot: DecompositionSnapshot, *, closed_approval_id: str | None = None,
    ) -> bool:
        async with self._decomposition_store.transaction() as decomposition:
            if not await self._lock_retry_reservation(decomposition, snapshot):
                return False
            result = dict(snapshot.decompose_result)
            del result[RETRY_EVENT_ID]
            result.pop(RETRY_PROPOSAL, None)
            if closed_approval_id is not None and snapshot.status == FAILED:
                result[RETRY_CLOSED_APPROVAL_ID] = closed_approval_id
            if RETRY_CLOSED_APPROVAL_ID not in result:
                result.pop(RETRY_SCOPE, None)
            if not await decomposition.update_status(
                snapshot.wp_id, snapshot.status, decompose_result=result,
            ):
                raise RetryableEventError("PJM could not clear the decomposition retry reservation.")
            await decomposition.commit()
        return True

    async def _lock_retry_reservation(
        self, decomposition: PJMDecompositionTransaction, snapshot: DecompositionSnapshot
    ) -> bool:
        record = await decomposition.get_by_wp_id(snapshot.wp_id, for_update=True)
        if record is None or not isinstance(record.decompose_result, dict):
            return False
        if record.decompose_result.get(RETRY_EVENT_ID) != snapshot.decompose_result[RETRY_EVENT_ID]:
            return False
        if DecompositionSnapshot.from_record(record) != snapshot or not legacy_retry_scope_matches(
            record.decompose_result, company_id=self._config.company_id,
            write_target=self._write_target, requires_approval=bool(self._approval_gate.enabled),
            project_id=record.project_id, wp_id=record.wp_id, assignee_id=record.assignee_id,
            event_id=snapshot.decompose_result[RETRY_EVENT_ID],
        ):
            raise RetryableEventError("The decomposition changed during its retry.")
        return True

    async def _handle_decompose_failure(
        self,
        *,
        wp_id: WorkPackageId,
        project_id: OpenProjectProjectId,
        assignee_id: int | None,
        trace_id: str | None,
        error: DecomposeError,
        delivery_context: dict,
        retry_snapshot: DecompositionSnapshot | None,
    ) -> list[Event]:
        logger.error(
            "decompose_failed", wp_id=wp_id, error_type=type(error).__name__, trace_id=trace_id
        )
        message = "Decomposition could not generate a plan. Check the decomposition service."
        if retry_snapshot is not None:
            if not await self._clear_retry_reservation(retry_snapshot):
                return []
            saved = False
        else:
            saved = await self._save_decomposition_failure(
                wp_id=wp_id,
                project_id=project_id,
                assignee_id=assignee_id,
                trace_id=trace_id,
                result=request_error(message, "pm.decomposition_failed"),
                delivery_context=delivery_context,
            )
        try:
            await self._push.send_decompose_failure(
                wp_id=wp_id,
                subject="",
                error_message=message,
            )
        except Exception as push_exc:
            logger.warning(
                "decompose_failure_notify_failed",
                wp_id=wp_id,
                error_type=type(push_exc).__name__,
                trace_id=trace_id,
            )
        if not saved:
            return []
        return [
            self._create_event(
                EventTypes.PM_DECOMPOSE_COMPLETED,
                {"wp_id": wp_id, "status": FAILED, "user_story_count": 0, "task_count": 0},
                trace_id=trace_id,
            )
        ]

    async def _save_decomposition_failure(
        self,
        *,
        wp_id: WorkPackageId,
        project_id: OpenProjectProjectId,
        assignee_id: int | None,
        trace_id: str | None,
        result: dict,
        delivery_context: dict,
    ) -> bool:
        if delivery_context:
            result["delivery_context"] = delivery_context
        try:
            async with self._decomposition_store.transaction() as decomposition:
                await decomposition.create(
                    wp_id=wp_id,
                    project_id=project_id,
                    decompose_result=result,
                    assignee_id=assignee_id,
                )
                if not await decomposition.update_status(wp_id, FAILED):
                    raise RuntimeError("decomposition_failure_status_not_saved")
                await decomposition.commit()
        except Exception as exc:
            logger.error(
                "decompose_failed_save_error",
                wp_id=wp_id,
                error_type=type(exc).__name__,
                trace_id=trace_id,
            )
            return False
        return True

    async def _send_decomposition_approval_card(
        self,
        *,
        wp_id: WorkPackageId,
        subject: str,
        result_dict: dict,
    ) -> None:
        try:
            decompose_notify_id = self._config.decompose_notification_chat_id
            if decompose_notify_id and self._messenger:
                if self._card_renderer is None:
                    logger.warning("decompose_card_renderer_missing", wp_id=wp_id)
                else:
                    card = self._card_renderer.build_decomposition_approval_card(
                        wp_id=wp_id,
                        subject=subject,
                        wbs_result=result_dict,
                    )
                    await self._messenger.send_card(
                        receive_id=decompose_notify_id,
                        receive_id_type=self._receive_id_type(decompose_notify_id),
                        card=card,
                    )
                    logger.info("decompose_card_sent", wp_id=wp_id)
        except Exception as exc:
            logger.error("decompose_card_send_failed", wp_id=wp_id, error_type=type(exc).__name__)

    async def _send_task_refinement_approval_card(
        self,
        *,
        wp_id: WorkPackageId,
        subject: str,
        reason: str,
        subtasks: list[dict],
        proposal_id: str,
    ) -> None:
        try:
            decompose_notify_id = self._config.decompose_notification_chat_id
            if decompose_notify_id and self._messenger:
                if self._card_renderer is None:
                    logger.warning("task_refinement_card_renderer_missing", wp_id=wp_id)
                else:
                    card = self._card_renderer.build_task_refinement_approval_card(
                        wp_id=wp_id,
                        subject=subject,
                        reason=reason,
                        subtasks=subtasks,
                        proposal_id=proposal_id,
                    )
                    await self._messenger.send_card(
                        receive_id=decompose_notify_id,
                        receive_id_type=self._receive_id_type(decompose_notify_id),
                        card=card,
                    )
                    logger.info("task_refinement_card_sent", wp_id=wp_id)
        except Exception as exc:
            logger.error("task_refinement_card_send_failed", wp_id=wp_id, error_type=type(exc).__name__)

    def _receive_id_type(self, receive_id: str) -> str:
        return "open_id" if receive_id.startswith("ou_") else "chat_id"
