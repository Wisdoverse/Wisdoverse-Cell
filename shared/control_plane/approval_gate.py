"""Shared human-in-the-loop approval gate."""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from json import dumps
from sqlite3 import SQLITE_CONSTRAINT_PRIMARYKEY
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from shared.config import settings
from shared.core.identifiers import ApprovalRequestId

from .approval_ports import ControlPlaneApprovalStore
from .approval_store import SqlAlchemyControlPlaneApprovalStore
from .context import get_current_run_context
from .domain.agent_wakeup_adapter import is_scheduled_heartbeat_approval
from .domain.approval_request import NATIVE_WBS_REVIEW
from .domain.approval_request import ApprovalRequest as ApprovalRequestAggregate
from .domain.approval_request import ApprovalRequiredError as ApprovalRequiredError
from .domain_event_audit import (
    DomainEventAuditContext,
    append_control_plane_domain_event_audits,
)
from .models import ApprovalCategory, ApprovalRequest, ApprovalStatus


@dataclass(frozen=True)
class ApprovalDecision:
    approval_id: str
    status: str
    approved: bool


class ApprovalGate:
    """Creates and enforces SPEC approval requests."""

    def __init__(self, store: ControlPlaneApprovalStore):
        self._store = store

    async def request_approval(
        self,
        *,
        company_id: str,
        category: ApprovalCategory,
        requested_by: str,
        source_agent_id: str,
        proposed_action: str,
        reason: str,
        risk: str,
        rollback_note: str,
        affected_resources: list[str] | None = None,
        artifact_links: list[str] | None = None,
        run_id: str | None = None,
        work_item_id: str | None = None,
        goal_id: str | None = None,
        trace_id: str | None = None,
        expires_at: datetime | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> ApprovalRequest:
        return await self._store.request_approval(
            ApprovalRequest(
                company_id=company_id,
                category=category,
                requested_by=requested_by,
                source_agent_id=source_agent_id,
                proposed_action=proposed_action,
                reason=reason,
                risk=risk,
                rollback_note=rollback_note,
                affected_resources=affected_resources or [f"agent:{source_agent_id}"],
                artifact_links=artifact_links or [],
                run_id=run_id,
                work_item_id=work_item_id,
                goal_id=goal_id,
                trace_id=trace_id,
                expires_at=expires_at,
                metadata=metadata or {},
            )
        )

    async def approve(
        self,
        approval_id: str,
        *,
        resolved_by: str,
        reviewed_intent_hash: str | None = None,
    ) -> ApprovalDecision:
        approval_identifier = ApprovalRequestId(approval_id)
        existing = await self._store.get_approval(approval_identifier)
        if existing is None:
            raise ApprovalRequiredError(f"approval_not_found: {approval_id}")
        expiry = existing.expires_at
        if (
            NATIVE_WBS_REVIEW not in existing.metadata
            and expiry is not None
            and expiry.replace(tzinfo=expiry.tzinfo or UTC) <= datetime.now(UTC)
        ):
            raise ApprovalRequiredError("approval_expired")
        aggregate = ApprovalRequestAggregate.from_record(existing)
        aggregate.transition_to(ApprovalStatus.APPROVED)
        domain_events = aggregate.pull_events()
        row = await self._store.resolve_approval(
            approval_identifier,
            status=ApprovalStatus.APPROVED,
            resolved_by=resolved_by,
            reviewed_intent_hash=reviewed_intent_hash,
        )
        if row is None:
            raise ApprovalRequiredError(f"approval_not_found: {approval_id}")
        await append_control_plane_domain_event_audits(
            self._store,
            domain_events,
            DomainEventAuditContext(
                actor_type="user",
                actor_id=resolved_by,
                trace_id=row.trace_id,
                run_id=row.run_id,
                work_item_id=row.work_item_id,
                detail={
                    "status": row.status,
                    "resolved_by": row.resolved_by,
                    "category": row.category,
                    "source_agent_id": row.source_agent_id,
                    "goal_id": row.goal_id,
                    **(
                        {"reviewed_intent_hash": row.metadata["reviewed_intent_hash"]}
                        if NATIVE_WBS_REVIEW in row.metadata or "heartbeat_review_version" in row.metadata
                        else {}
                    ),
                },
            ),
        )
        return ApprovalDecision(
            approval_id=row.approval_id,
            status=row.status,
            approved=True,
        )

    async def reject(self, approval_id: str, *, resolved_by: str) -> ApprovalDecision:
        approval_identifier = ApprovalRequestId(approval_id)
        existing = await self._store.get_approval(approval_identifier)
        if existing is None:
            raise ApprovalRequiredError(f"approval_not_found: {approval_id}")
        aggregate = ApprovalRequestAggregate.from_record(existing)
        aggregate.transition_to(ApprovalStatus.REJECTED)
        domain_events = aggregate.pull_events()
        row = await self._store.resolve_approval(
            approval_identifier,
            status=ApprovalStatus.REJECTED,
            resolved_by=resolved_by,
        )
        if row is None:
            raise ApprovalRequiredError(f"approval_not_found: {approval_id}")
        await append_control_plane_domain_event_audits(
            self._store,
            domain_events,
            DomainEventAuditContext(
                actor_type="user",
                actor_id=resolved_by,
                trace_id=row.trace_id,
                run_id=row.run_id,
                work_item_id=row.work_item_id,
                detail={
                    "status": row.status,
                    "resolved_by": row.resolved_by,
                    "category": row.category,
                    "source_agent_id": row.source_agent_id,
                    "goal_id": row.goal_id,
                },
            ),
        )
        return ApprovalDecision(
            approval_id=row.approval_id,
            status=row.status,
            approved=False,
        )

    async def ensure_approved(self, approval_id: str) -> ApprovalDecision:
        row = await self._store.get_approval(ApprovalRequestId(approval_id))
        if row is None:
            raise ApprovalRequiredError(f"approval_not_found: {approval_id}")
        if NATIVE_WBS_REVIEW in row.metadata:
            raise ApprovalRequiredError("native_wbs_approval_is_scoped")
        if is_scheduled_heartbeat_approval(row.metadata):
            raise ApprovalRequiredError("scheduled_heartbeat_approval_is_scoped")
        aggregate = ApprovalRequestAggregate.from_record(row)
        if not aggregate.is_approved:
            raise ApprovalRequiredError(f"approval_required: {approval_id} status={row.status}")
        return ApprovalDecision(
            approval_id=row.approval_id,
            status=row.status,
            approved=True,
        )


SessionProvider = Callable[[], AbstractAsyncContextManager[AsyncSession]]


def _approval_id_collision(error: IntegrityError) -> bool:
    original = error.orig
    if original is None:
        return False
    return (
        getattr(original, "sqlstate", None) == "23505"
        and getattr(original.__cause__, "constraint_name", None)
        == "control_plane_approval_requests_pkey"
    ) or (
        getattr(original, "sqlite_errorcode", None) == SQLITE_CONSTRAINT_PRIMARYKEY
        and str(original) == "UNIQUE constraint failed: control_plane_approval_requests.approval_id"
    )


def _utc_expiry(expiry: datetime | None) -> datetime | None:
    if expiry is None:
        return None
    return expiry.replace(tzinfo=expiry.tzinfo or UTC).astimezone(UTC)


def _approval_intent(approval: ApprovalRequest) -> dict[str, Any]:
    intent = approval.model_dump(
        exclude={"created_at", "updated_at", "status", "resolved_by", "resolved_at"}
    )
    intent["expires_at"] = _utc_expiry(approval.expires_at)
    intent["metadata"] = dumps(intent["metadata"], sort_keys=True)
    return intent


class ApprovalGateService:
    """Session-owning approval gate for runtime-sensitive actions."""

    def __init__(
        self,
        *,
        source_agent_id: str,
        session_provider: SessionProvider | None = None,
        default_company_id: str | None = None,
        enabled: bool | None = None,
        enforced: bool | None = None,
    ) -> None:
        self._source_agent_id = source_agent_id
        self._session_provider = session_provider
        self._default_company_id = default_company_id
        self._enabled = enabled
        self._enforced = enforced

    @property
    def enabled(self) -> bool:
        if self._enabled is not None:
            return self._enabled
        return settings.control_plane_enabled or settings.control_plane_approval_enforced

    @property
    def enforced(self) -> bool:
        if self._enforced is not None:
            return self._enforced
        return settings.control_plane_approval_enforced

    async def request_approval(
        self,
        *,
        category: ApprovalCategory,
        requested_by: str | None = None,
        proposed_action: str,
        reason: str,
        risk: str,
        rollback_note: str,
        affected_resources: list[str] | None = None,
        artifact_links: list[str] | None = None,
        company_id: str | None = None,
        run_id: str | None = None,
        work_item_id: str | None = None,
        goal_id: str | None = None,
        trace_id: str | None = None,
        expires_at: datetime | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> ApprovalRequest | None:
        if not self.enabled:
            return None

        context = get_current_run_context()
        resolved_company_id = (
            company_id
            or (context.company_id if context is not None else None)
            or self._default_company_id
            or settings.control_plane_company_id
        )
        resolved_run_id = run_id or (context.run_id if context is not None else None)
        resolved_work_item_id = work_item_id or (
            context.work_item_id if context is not None else None
        )
        resolved_goal_id = goal_id or (context.goal_id if context is not None else None)
        resolved_trace_id = trace_id or (context.trace_id if context is not None else None)

        async with self._resolve_session_provider()() as session:
            gate = ApprovalGate(SqlAlchemyControlPlaneApprovalStore(session))
            return await gate.request_approval(
                company_id=resolved_company_id,
                category=category,
                requested_by=requested_by or f"agent:{self._source_agent_id}",
                source_agent_id=self._source_agent_id,
                proposed_action=proposed_action,
                reason=reason,
                risk=risk,
                rollback_note=rollback_note,
                affected_resources=affected_resources,
                artifact_links=artifact_links,
                run_id=resolved_run_id,
                work_item_id=resolved_work_item_id,
                goal_id=resolved_goal_id,
                trace_id=resolved_trace_id,
                expires_at=expires_at,
                metadata=metadata,
            )

    async def request_approval_once(self, approval: ApprovalRequest) -> ApprovalRequest:
        """Create a bound approval or return the existing receipt for the same intent."""
        if not self.enabled:
            raise ApprovalRequiredError("control_plane_approval_disabled")
        if (
            not approval.approval_id
            or not approval.company_id
            or approval.source_agent_id != self._source_agent_id
            or approval.requested_by != f"agent:{self._source_agent_id}"
            or approval.status != ApprovalStatus.PENDING
            or approval.resolved_by is not None
            or approval.resolved_at is not None
        ):
            raise ApprovalRequiredError("approval_request_invalid")

        approval_id = ApprovalRequestId(approval.approval_id)
        approval = approval.model_copy(update={"expires_at": _utc_expiry(approval.expires_at)})
        session_provider = self._resolve_session_provider()
        try:
            async with session_provider() as session:
                store = SqlAlchemyControlPlaneApprovalStore(session)
                existing = await store.get_approval(approval_id)
                if existing is None:
                    return await store.request_approval(approval)
        except IntegrityError as exc:
            if not _approval_id_collision(exc):
                raise
            async with session_provider() as session:
                existing = await SqlAlchemyControlPlaneApprovalStore(session).get_approval(approval_id)
            if existing is None:
                raise

        if _approval_intent(existing) != _approval_intent(approval):
            raise ApprovalRequiredError("approval_request_conflict")
        return existing

    async def approve_for_sensitive_action(
        self,
        approval_id: str | None,
        *,
        resolved_by: str,
    ) -> ApprovalDecision | None:
        if not self.enabled:
            return None
        if not approval_id:
            if self.enforced:
                raise ApprovalRequiredError("control_plane_approval_required")
            return None
        async with self._resolve_session_provider()() as session:
            gate = ApprovalGate(SqlAlchemyControlPlaneApprovalStore(session))
            return await gate.approve(approval_id, resolved_by=resolved_by)

    async def reject_for_sensitive_action(
        self,
        approval_id: str | None,
        *,
        resolved_by: str,
    ) -> ApprovalDecision | None:
        if not self.enabled:
            return None
        if not approval_id:
            if self.enforced:
                raise ApprovalRequiredError("control_plane_approval_required")
            return None
        async with self._resolve_session_provider()() as session:
            gate = ApprovalGate(SqlAlchemyControlPlaneApprovalStore(session))
            return await gate.reject(approval_id, resolved_by=resolved_by)

    async def ensure_approved_for_sensitive_action(
        self,
        approval_id: str | None,
    ) -> ApprovalDecision | None:
        if not self.enabled:
            return None
        if not approval_id:
            if self.enforced:
                raise ApprovalRequiredError("control_plane_approval_required")
            return None
        async with self._resolve_session_provider()() as session:
            gate = ApprovalGate(SqlAlchemyControlPlaneApprovalStore(session))
            return await gate.ensure_approved(approval_id)

    async def get_sensitive_action_approval(self, approval_id: str) -> ApprovalRequest | None:
        """Read the recorded decision and action scope without resolving it."""
        if not self.enabled:
            return None
        async with self._resolve_session_provider()() as session:
            store = SqlAlchemyControlPlaneApprovalStore(session)
            return await store.get_approval(ApprovalRequestId(approval_id))

    def _resolve_session_provider(self) -> SessionProvider:
        if self._session_provider is not None:
            return self._session_provider

        from shared.control_plane.database import control_plane_db_manager

        return control_plane_db_manager.session
