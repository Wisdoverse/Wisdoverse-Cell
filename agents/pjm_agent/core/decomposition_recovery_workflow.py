"""Recovery and query workflow for PJM decomposition records."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from shared.core import request_error
from shared.core.identifiers import OpenProjectProjectId, WorkPackageId
from shared.schemas.event import Event, EventTypes

from .decomposition_approval_workflow import DecompositionApprovalWorkflow
from .decomposition_ports import DecompositionSnapshot, PJMDecompositionStore
from .decomposition_request_workflow import DecompositionRequestWorkflow
from .domain.decomposition_policy import (
    RETRY_EVENT_ID,
    DecompositionRetryDecision,
    DecompositionWorkflowPolicy,
)
from .domain.lifecycle.decomposition_lifecycle import PENDING, WRITE_FAILED, WRITING


class PJMOpenProjectReadPort(Protocol):
    async def get_work_package(self, wp_id: WorkPackageId) -> dict:
        """Fetch one OpenProject work package."""


@dataclass(frozen=True)
class StagedRecoveryEvent:
    """Event staged in the local PJM transaction and ready to publish."""

    event: Event
    wp_id: WorkPackageId | None = None


@dataclass(frozen=True)
class DecompositionRecoveryResult:
    """Recovery workflow response plus post-commit events ready for publish."""

    response: dict
    staged_events: tuple[StagedRecoveryEvent, ...] = ()


class DecompositionRecoveryWorkflow:
    """Owns retry and query behavior for persisted decompositions."""

    def __init__(
        self,
        *,
        decomposition_store: PJMDecompositionStore | None,
        op_client: PJMOpenProjectReadPort | None,
        approval_workflow: DecompositionApprovalWorkflow,
        request_workflow: DecompositionRequestWorkflow,
    ) -> None:
        self._decomposition_store = decomposition_store
        self._op = op_client
        self._approval_workflow = approval_workflow
        self._request_workflow = request_workflow
        self._workflow_policy = DecompositionWorkflowPolicy()

    def _require_decomposition_store(self) -> PJMDecompositionStore:
        if self._decomposition_store is None:
            raise RuntimeError("pjm_decomposition_store_not_configured")
        return self._decomposition_store

    async def retry_decompose(self, wp_id: WorkPackageId | None) -> DecompositionRecoveryResult:
        """Retry a pre-write failure, renew a review, or continue an attempted write."""
        if not wp_id:
            return DecompositionRecoveryResult(request_error("wp_id is required", "wp_id_required"))
        async with self._require_decomposition_store().transaction() as decomposition:
            record = await decomposition.get_by_wp_id(wp_id)
            snapshot = DecompositionSnapshot.from_record(record) if record is not None else None
        if snapshot is None:
            return self._retry_blocked_result(self._workflow_policy.retry_decision(None))
        result = snapshot.decompose_result
        context = result.get("delivery_context", {}) if isinstance(result, dict) else None
        if not isinstance(context, dict) or context.get("native_intake") or RETRY_EVENT_ID in result:
            return self._retry_blocked_result(self._retry_decision(snapshot))
        if snapshot.status in {WRITING, WRITE_FAILED}:
            resumed = await self._approval_workflow.resume_legacy_write(snapshot)
            assert resumed.response is not None
            return DecompositionRecoveryResult(
                resumed.response,
                tuple(StagedRecoveryEvent(event.event, event.wp_id) for event in resumed.staged_events),
            )
        if snapshot.status == PENDING and "proposal_id" not in result and "openproject_write" not in result:
            return DecompositionRecoveryResult(
                await self._request_workflow.refresh_legacy_proposal(snapshot)
            )
        retry_decision = self._retry_decision(snapshot)
        if not retry_decision.allowed:
            return self._retry_blocked_result(retry_decision)
        project_id: OpenProjectProjectId = snapshot.project_id
        assignee_id = snapshot.assignee_id

        try:
            if self._op is None:
                return DecompositionRecoveryResult(
                    request_error(
                        "openproject port not configured",
                        "openproject_port_not_configured",
                    )
                )
            wp = await self._op.get_work_package(wp_id)
            subject = wp.get("subject", "")
            description_data = wp.get("description")
            description = description_data.get("raw") if description_data is not None else None
            wp_type = wp.get("_links", {}).get("type", {}).get("title", "Feature")
            project_name = wp.get("_links", {}).get("project", {}).get("title", "")
            assignee_name = wp.get("_links", {}).get("assignee", {}).get("title", "")
        except Exception:
            return DecompositionRecoveryResult(
                request_error(
                    "OpenProject work package could not be read.",
                    "openproject_work_package_fetch_failed",
                    wp_id=wp_id,
                )
            )

        try:
            event = Event.create(
                event_type=EventTypes.SYNC_TASK_NEEDS_DECOMPOSE,
                source_agent="pjm-agent",
                payload={
                    "wp_id": wp_id,
                    "subject": subject,
                    "description": "" if description is None else description,
                    "wp_type": wp_type,
                    "project_id": project_id,
                    "project_name": project_name,
                    "assignee": assignee_name,
                    "assignee_id": assignee_id,
                    **{
                        key: context[key]
                        for key in ("company_id", "requirement_id", "requirement_hash", "goal_id", "work_item_id")
                        if key in context
                    },
                },
                trace_id=result.get("proposal_trace_id") or context.get("trace_id"),
            )
            self._request_workflow.validate_decompose_event(event)
        except ValueError:
            return DecompositionRecoveryResult(
                request_error(
                    "Decomposition retry data is invalid.",
                    "decomposition_retry_payload_invalid",
                    wp_id=wp_id,
                )
            )
        async with self._require_decomposition_store().transaction() as decomposition:
            # Commit the reservation and requeue together.
            record = await decomposition.get_by_wp_id(wp_id, for_update=True)
            current = DecompositionSnapshot.from_record(record) if record is not None else None
            retry_decision = self._retry_decision(current)
            if not retry_decision.allowed:
                return self._retry_blocked_result(retry_decision)
            if current != snapshot or not await decomposition.update_status(
                wp_id, snapshot.status, decompose_result={**result, RETRY_EVENT_ID: event.event_id},
            ):
                return DecompositionRecoveryResult(
                    request_error(
                        "The decomposition changed. Read the current record before retrying.",
                        "decomposition_proposal_changed",
                        wp_id=wp_id,
                    )
                )
            await decomposition.stage_event(event)
            await decomposition.commit()

        return DecompositionRecoveryResult(
            {"status": "retrying", "wp_id": wp_id},
            (StagedRecoveryEvent(event, wp_id=wp_id),),
        )

    async def get_decompose(self, wp_id: WorkPackageId | None) -> dict:
        """Retrieve decomposition record for a given work package."""
        if not wp_id:
            return {}
        async with self._require_decomposition_store().transaction() as decomposition:
            record = await decomposition.get_by_wp_id(wp_id)
            if not record:
                return {}
            result = record.decompose_result
            context = result.get("delivery_context", {}) if isinstance(result, dict) else None
            if isinstance(result, dict) and isinstance(context, dict) and context.get("native_intake"):
                result = {
                    key: value
                    for key, value in result.items()
                    if key not in {"native_delivery_claim", "native_delivery_release"}
                }
            return {
                "wp_id": record.wp_id,
                "project_id": record.project_id,
                "status": record.status,
                "assignee_id": record.assignee_id,
                "decompose_result": result,
                "created_at": record.created_at.isoformat() if record.created_at else None,
                "updated_at": record.updated_at.isoformat() if record.updated_at else None,
                "approved_by": record.approved_by,
            }

    def _retry_decision(self, record: DecompositionSnapshot | None) -> DecompositionRetryDecision:
        if record is None:
            return self._workflow_policy.retry_decision(None)
        result = record.decompose_result
        context = result.get("delivery_context", {}) if isinstance(result, dict) else None
        if not isinstance(context, dict):
            return DecompositionRetryDecision(
                allowed=False,
                error_message="Review the saved decomposition before retrying.",
                error_code="decomposition_proposal_invalid",
                status=record.status,
            )
        if context.get("native_intake"):
            return DecompositionRetryDecision(
                allowed=False,
                error_message="Review the native handoff and reconcile OpenProject before changing its WBS.",
                error_code="native_intake_reconciliation_required",
                status=record.status,
            )
        if "openproject_write" in result:
            return DecompositionRetryDecision(
                allowed=False,
                error_message="Review the saved OpenProject write before retrying.",
                error_code="openproject_reconciliation_required",
                status=record.status,
            )
        if RETRY_EVENT_ID in result:
            return DecompositionRetryDecision(
                allowed=False,
                error_message="A decomposition retry is pending.",
                error_code="decomposition_retry_pending",
                status=record.status,
            )
        return self._workflow_policy.retry_decision(record.status)

    def _retry_blocked_result(
        self, retry_decision: DecompositionRetryDecision
    ) -> DecompositionRecoveryResult:
        extra = {"status": retry_decision.status} if retry_decision.status else {}
        return DecompositionRecoveryResult(
            request_error(
                retry_decision.error_message or "retry not allowed",
                retry_decision.error_code or "pm.decomposition_retry_not_allowed",
                **extra,
            )
        )
