"""Approval ports for user-interaction tool mutations."""

from __future__ import annotations

from typing import Protocol

from .domain.pending_bitable_operation import PendingBitableOperation


class SensitiveActionApprovalPort(Protocol):
    """Port for checking control-plane approval before sensitive actions."""

    async def ensure_approved_for_sensitive_action(
        self,
        approval_id: str | None,
    ) -> object | None:
        """Raise when the approval is missing, rejected, or still pending."""


class PendingBitableOperationStore(Protocol):
    """Persist delivered Bitable proposals and claim reviewed values."""

    async def save(self, action_id: str, operation: PendingBitableOperation) -> bool:
        """Activate a delivered approval."""

    async def claim(
        self, action_id: str, user_id: str, operation: str
    ) -> PendingBitableOperation | None:
        """Consume a matching pending proposal once."""
