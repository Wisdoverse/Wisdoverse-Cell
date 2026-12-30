"""ApprovalRequest aggregate root and lifecycle policy."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError

from shared.schemas.native_delivery import NativeWbsReview

from ..models import ApprovalCategory, ApprovalStatus
from ..models import ApprovalRequest as ApprovalRequestRecord
from .agent_wakeup_adapter import is_scheduled_heartbeat_approval
from .audit_retention import audit_detail_for_storage
from .events import ControlPlaneDomainEvent
from .execution_policy import MANUAL_WAKEUP
from .state_machine import ControlPlaneStateMachine


class ApprovalRequiredError(PermissionError):
    """A sensitive action requires approval."""


HEARTBEAT_REVIEW_MISMATCH = "heartbeat_review_mismatch"
NATIVE_WBS_REVIEW = "native_wbs_review"
NATIVE_WBS_REVIEW_MISMATCH = "native_wbs_review_mismatch"
WORK_ITEM_EXECUTION_REVIEW = "work_item_run"
WORK_OWNER_REVIEW_NAMESPACES = (WORK_ITEM_EXECUTION_REVIEW, MANUAL_WAKEUP)


class ApprovalReviewMismatchError(ApprovalRequiredError):
    """An approval requires confirmation of its reviewed intent."""


class HeartbeatReviewMismatchError(ApprovalReviewMismatchError):
    """A scheduled wakeup review requires a valid confirmation."""


def reviewed_execution_work_owner(metadata: Mapping[str, Any]) -> tuple[str | None, str | None] | None:
    namespace = metadata.get("execution_namespace")
    if namespace not in WORK_OWNER_REVIEW_NAMESPACES:
        return None
    owner = metadata.get("execution_work_owner")
    if not isinstance(owner, dict) or set(owner) != {"owner_agent_id", "owner_user_id"}:
        return None
    agent_id, user_id = owner["owner_agent_id"], owner["owner_user_id"]
    if any(value is not None and not isinstance(value, str) for value in (agent_id, user_id)):
        return None
    if namespace == MANUAL_WAKEUP and audit_detail_for_storage(owner) != owner:
        return None
    return agent_id, user_id


def is_scoped_approval(metadata: Mapping[str, Any]) -> bool:
    """Identify approvals reserved for their owning workflow."""
    return (
        NATIVE_WBS_REVIEW in metadata
        or is_scheduled_heartbeat_approval(metadata)
        or metadata.get("execution_namespace") == MANUAL_WAKEUP
    )


def native_wbs_review_hash(
    metadata: Mapping[str, Any],
    *,
    requested_by: str,
    source_agent_id: str,
    category: str,
    proposed_action: str,
    affected_resources: list[str],
    expires_at: datetime | None,
    now: datetime,
) -> str | None:
    """Return the digest for a valid native WBS review scope."""
    if (
        is_scheduled_heartbeat_approval(metadata)
        or "execution_intent_hash" in metadata
        or "consumed_execution_id" in metadata
        or "reviewed_intent_hash" in metadata
        or requested_by != "agent:pjm-agent"
        or source_agent_id != "pjm-agent"
        or category != ApprovalCategory.CUSTOMER
        or (expires_at is not None and expires_at.replace(tzinfo=expires_at.tzinfo or UTC) <= now)
    ):
        return None
    try:
        review = NativeWbsReview.model_validate(metadata.get(NATIVE_WBS_REVIEW))
    except ValidationError:
        return None
    if (
        proposed_action != f"Write approved decomposition for OP WP#{review.parent_wp_id}"
        or affected_resources != [
            f"openproject:project:{review.project_id}",
            f"openproject:wp:{review.parent_wp_id}",
            f"pjm:wbs:sha256:{review.intent_hash}",
        ]
    ):
        return None
    return review.intent_hash


class InvalidApprovalTransitionError(ValueError):
    """Raised when an ApprovalRequest lifecycle transition is not allowed."""


def approval_status(value: ApprovalStatus | str | None) -> ApprovalStatus | None:
    """Return a typed ApprovalStatus from enum/string input."""
    if value is None:
        return None
    if isinstance(value, ApprovalStatus):
        return value
    return ApprovalStatus(str(value))


VALID_TRANSITIONS: dict[ApprovalStatus, frozenset[ApprovalStatus]] = {
    ApprovalStatus.PENDING: frozenset(
        {
            ApprovalStatus.APPROVED,
            ApprovalStatus.REJECTED,
            ApprovalStatus.EXPIRED,
            ApprovalStatus.CANCELLED,
        }
    ),
    ApprovalStatus.APPROVED: frozenset(),
    ApprovalStatus.REJECTED: frozenset(),
    ApprovalStatus.EXPIRED: frozenset(),
    ApprovalStatus.CANCELLED: frozenset(),
}

STATE_MACHINE = ControlPlaneStateMachine.from_transitions(VALID_TRANSITIONS)

TERMINAL_STATUSES: frozenset[ApprovalStatus] = STATE_MACHINE.terminal_states


def approval_status_is_approved(status: ApprovalStatus | str | None) -> bool:
    """True when the approval status grants permission for sensitive work."""
    return approval_status(status) == ApprovalStatus.APPROVED


@dataclass(frozen=True, slots=True)
class ApprovalStatusChanged(ControlPlaneDomainEvent):
    """In-memory domain event raised by ApprovalRequest.transition_to()."""

    approval_id: str
    company_id: str
    from_status: ApprovalStatus
    to_status: ApprovalStatus


@dataclass
class ApprovalRequest:
    """ApprovalRequest aggregate root for human-in-the-loop decisions."""

    record: ApprovalRequestRecord
    _events: list[ApprovalStatusChanged] = field(default_factory=list)

    @classmethod
    def from_record(cls, record: ApprovalRequestRecord) -> ApprovalRequest:
        return cls(record=record)

    @property
    def approval_id(self) -> str:
        return self.record.approval_id

    @property
    def status(self) -> ApprovalStatus:
        status = approval_status(self.record.status)
        if status is None:
            raise InvalidApprovalTransitionError(
                f"ApprovalRequest {self.approval_id}: missing status"
            )
        return status

    @property
    def is_approved(self) -> bool:
        """True when the approval grants permission for sensitive work."""
        return approval_status_is_approved(self.status)

    @property
    def is_terminal(self) -> bool:
        """True when no further approval lifecycle transition is allowed."""
        return STATE_MACHINE.is_terminal(self.status)

    def transition_to(self, target: ApprovalStatus | str) -> None:
        """Move the approval request to `target` if permitted by policy."""
        target_status = approval_status(target)
        if target_status is None:
            raise InvalidApprovalTransitionError(
                f"ApprovalRequest {self.approval_id}: missing transition target"
            )
        if target_status == self.status:
            return
        STATE_MACHINE.ensure_can_transition(
            self.status,
            target_status,
            subject=f"ApprovalRequest {self.approval_id}",
            error_type=InvalidApprovalTransitionError,
        )
        previous = self.status
        self.record = self.record.model_copy(update={"status": target_status})
        self._events.append(
            ApprovalStatusChanged(
                approval_id=self.approval_id,
                company_id=self.record.company_id,
                from_status=previous,
                to_status=target_status,
            )
        )

    def pull_events(self) -> list[ApprovalStatusChanged]:
        """Drain raised domain events for future outbox/audit use."""
        drained = list(self._events)
        self._events.clear()
        return drained


__all__ = [
    "HEARTBEAT_REVIEW_MISMATCH",
    "NATIVE_WBS_REVIEW",
    "NATIVE_WBS_REVIEW_MISMATCH",
    "ApprovalRequest",
    "ApprovalRequiredError",
    "ApprovalReviewMismatchError",
    "ApprovalStatusChanged",
    "HeartbeatReviewMismatchError",
    "InvalidApprovalTransitionError",
    "STATE_MACHINE",
    "TERMINAL_STATUSES",
    "VALID_TRANSITIONS",
    "WORK_ITEM_EXECUTION_REVIEW",
    "WORK_OWNER_REVIEW_NAMESPACES",
    "approval_status",
    "approval_status_is_approved",
    "is_scoped_approval",
    "native_wbs_review_hash",
    "reviewed_execution_work_owner",
]
