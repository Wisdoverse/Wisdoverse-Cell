"""Domain policies for decomposition workflow coordination."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from .lifecycle.decomposition_lifecycle import (
    FAILED,
    REJECTED,
    DecompositionStatus,
)

DecompositionIntakeAction = Literal["start", "skip", "replace"]
RETRY_EVENT_ID = "retry_event_id"
RETRY_PROPOSAL = "retry_proposal"
RETRY_SCOPE = "retry_scope"
RETRY_CLOSED_APPROVAL_ID = "retry_closed_approval_id"
PRIVATE_RETRY_KEYS = frozenset({RETRY_PROPOSAL, RETRY_SCOPE, RETRY_CLOSED_APPROVAL_ID})

_RECOVERABLE_STATUSES: frozenset[str] = frozenset({FAILED, REJECTED})
_RECOVERABLE_STATUS_LABEL = "failed/rejected"


@dataclass(frozen=True, slots=True)
class DecompositionIntakeDecision:
    """Decision for a new decomposition request against an existing record."""

    action: DecompositionIntakeAction
    existing_status: DecompositionStatus | str | None = None

    @property
    def should_skip(self) -> bool:
        return self.action == "skip"

    @property
    def should_replace_existing(self) -> bool:
        return self.action == "replace"


@dataclass(frozen=True, slots=True)
class DecompositionRetryDecision:
    """Decision for retrying a previously persisted decomposition."""

    allowed: bool
    error_message: str | None = None
    error_code: str | None = None
    status: DecompositionStatus | str | None = None


class DecompositionWorkflowPolicy:
    """Owns cross-record decomposition workflow rules.

    PJM keeps one meaningful decomposition per OpenProject work package.
    New intake replaces failed records and skips all other existing records.
    Explicit retry can requeue failed or rejected records only before an OpenProject write.
    """

    def intake_decision(
        self,
        existing_status: DecompositionStatus | str | None,
    ) -> DecompositionIntakeDecision:
        if existing_status is None:
            return DecompositionIntakeDecision("start")
        if existing_status != FAILED:
            return DecompositionIntakeDecision("skip", existing_status=existing_status)
        return DecompositionIntakeDecision("replace", existing_status=existing_status)

    def retry_decision(
        self,
        existing_status: DecompositionStatus | str | None,
    ) -> DecompositionRetryDecision:
        if existing_status is None:
            return DecompositionRetryDecision(
                allowed=False,
                error_message="record not found",
                error_code="pm.decomposition_not_found",
            )
        if existing_status not in _RECOVERABLE_STATUSES:
            return DecompositionRetryDecision(
                allowed=False,
                error_message=(
                    f"cannot retry status '{existing_status}', only {_RECOVERABLE_STATUS_LABEL}"
                ),
                error_code="pm.decomposition_retry_not_allowed",
                status=existing_status,
            )
        return DecompositionRetryDecision(allowed=True, status=existing_status)


__all__ = [
    "PRIVATE_RETRY_KEYS",
    "RETRY_CLOSED_APPROVAL_ID",
    "RETRY_EVENT_ID",
    "RETRY_PROPOSAL",
    "RETRY_SCOPE",
    "DecompositionIntakeDecision",
    "DecompositionRetryDecision",
    "DecompositionWorkflowPolicy",
]
