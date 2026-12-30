"""Ports for control-plane approval persistence."""
from __future__ import annotations

from typing import Protocol

from shared.core.identifiers import ApprovalRequestId, CompanyId

from .models import ApprovalRequest, ApprovalStatus, AuditEvent


class ApprovalCursorError(ValueError):
    """The cursor does not identify an approval in the requested scope."""


class ControlPlaneApprovalStore(Protocol):
    """Persistence operations required by approval-gate use cases.

    `approval_id` and `company_id` parameters use the
    `ApprovalRequestId` and `CompanyId` `NewType`s from
    `shared.core.identifiers` (DDD-007 adoption).
    """

    async def request_approval(
        self,
        approval: ApprovalRequest,
    ) -> ApprovalRequest:
        """Persist a new approval request."""

    async def get_approval(self, approval_id: ApprovalRequestId) -> ApprovalRequest | None:
        """Return one approval request by typed identifier."""

    async def list_approvals(
        self,
        *,
        company_id: CompanyId,
        status: str | None = None,
        run_id: str | None = None,
        trace_id: str | None = None,
        work_item_id: str | None = None,
        cursor: ApprovalRequestId | None = None,
        limit: int = 50,
    ) -> list[ApprovalRequest]:
        """Return scoped approvals in descending creation and identifier order."""

    async def resolve_approval(
        self,
        approval_id: ApprovalRequestId,
        *,
        status: ApprovalStatus | str,
        resolved_by: str,
        reviewed_intent_hash: str | None = None,
    ) -> ApprovalRequest | None:
        """Resolve an approval request by typed identifier."""

    async def append_audit_event(self, event: AuditEvent) -> AuditEvent:
        """Append a control-plane audit event."""
