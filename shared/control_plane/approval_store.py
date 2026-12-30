"""SQLAlchemy adapter for control-plane approval persistence."""
from __future__ import annotations

from datetime import UTC, datetime

from pydantic import ValidationError
from sqlalchemy import select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from shared.core.identifiers import ApprovalRequestId, CompanyId

from .approval_ports import ApprovalCursorError, ControlPlaneApprovalStore
from .company_store import SqlAlchemyControlPlaneCompanyStore
from .domain.agent_wakeup_adapter import (
    SCHEDULED_HEARTBEAT,
    canonical_heartbeat_slot,
    requires_heartbeat_review_confirmation,
    scheduled_http_wakeup_review_hash,
)
from .domain.approval_request import (
    HEARTBEAT_REVIEW_MISMATCH,
    NATIVE_WBS_REVIEW,
    NATIVE_WBS_REVIEW_MISMATCH,
    WORK_OWNER_REVIEW_NAMESPACES,
    ApprovalRequiredError,
    ApprovalReviewMismatchError,
    HeartbeatReviewMismatchError,
    InvalidApprovalTransitionError,
    native_wbs_review_hash,
    reviewed_execution_work_owner,
)
from .domain.approval_request import ApprovalRequest as ApprovalRequestAggregate
from .domain.execution_policy import MANUAL_WAKEUP, ExecutionDenied
from .domain.parent_delivery import verify_intake
from .domain_event_audit import DomainEventAuditContext, append_control_plane_domain_event_audits
from .domain_records import agent_run_record, approval_request_record
from .models import ApprovalCategory, ApprovalRequest, ApprovalStatus, AuditEvent
from .operator_auth import current_operator
from .store_utils import model_values, now_utc
from .tables import (
    AgentRoleTable,
    AgentRunTable,
    ApprovalRequestTable,
    CompanyContextTable,
    GoalTable,
    WorkItemTable,
)


class SqlAlchemyControlPlaneApprovalStore(ControlPlaneApprovalStore):
    """Session-scoped control-plane approval store."""

    def __init__(self, session: AsyncSession):
        self._session = session
        self._companies = SqlAlchemyControlPlaneCompanyStore(session)

    async def request_approval(
        self,
        approval: ApprovalRequest,
    ) -> ApprovalRequest:
        row = ApprovalRequestTable(**model_values(approval))
        self._session.add(row)
        await self._session.flush()
        return approval_request_record(row)

    async def request_approval_once(self, approval: ApprovalRequest) -> ApprovalRequest | None:
        insert_approval = sqlite_insert if self._session.get_bind().dialect.name == "sqlite" else insert
        row = await self._session.scalar(
            insert_approval(ApprovalRequestTable)
            .values(**model_values(approval))
            .on_conflict_do_nothing(index_elements=[ApprovalRequestTable.approval_id])
            .returning(ApprovalRequestTable)
            .execution_options(populate_existing=True)
        )
        if row is None:
            row = await self._session.get(
                ApprovalRequestTable, approval.approval_id, populate_existing=True
            )
        return approval_request_record(row) if row is not None else None

    async def get_approval(self, approval_id: ApprovalRequestId) -> ApprovalRequest | None:
        row = await self._get_approval_row(approval_id)
        return approval_request_record(row) if row is not None else None

    async def _get_approval_row(self, approval_id: ApprovalRequestId, *, lock: bool = False) -> ApprovalRequestTable | None:
        query = select(ApprovalRequestTable).where(ApprovalRequestTable.approval_id == approval_id)
        if lock:
            query = query.with_for_update().execution_options(populate_existing=True)
        result = await self._session.execute(
            query
        )
        return result.scalar_one_or_none()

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
        approval = ApprovalRequestTable
        filters = [approval.company_id == company_id]
        if run_id:
            filters.append(approval.run_id == run_id)
        if trace_id:
            filters.append(approval.trace_id == trace_id)
        if work_item_id:
            filters.append(approval.work_item_id == work_item_id)
        if cursor is not None:
            # A resolved approval can still anchor a pending page.
            created_at = await self._session.scalar(
                select(approval.created_at).where(approval.approval_id == cursor, *filters)
            )
            if created_at is None:
                raise ApprovalCursorError("approval_cursor_invalid")
            filters.append(tuple_(approval.created_at, approval.approval_id) < (created_at, cursor))
        if status:
            filters.append(approval.status == status)
        rows = await self._session.scalars(
            select(approval)
            .where(*filters)
            .order_by(approval.created_at.desc(), approval.approval_id.desc())
            .limit(limit)
        )
        return [approval_request_record(row) for row in rows]

    async def resolve_approval(
        self,
        approval_id: ApprovalRequestId,
        *,
        status: ApprovalStatus | str,
        resolved_by: str,
        reviewed_intent_hash: str | None = None,
    ) -> ApprovalRequest | None:
        status_value = status.value if isinstance(status, ApprovalStatus) else status
        if status_value == ApprovalStatus.APPROVED.value:
            await self._lock_work_review_company(approval_id)
        row = await self._get_approval_row(approval_id, lock=True)
        if row is None:
            return None
        if row.status != "pending":
            raise InvalidApprovalTransitionError("approval_already_resolved")
        now = now_utc()
        if status_value == ApprovalStatus.APPROVED.value:
            try:
                digest = await self._confirmed_review_hash(
                    row, resolved_by=resolved_by, reviewed_intent_hash=reviewed_intent_hash, now=now,
                )
            except ApprovalReviewMismatchError as exc:
                await self.append_audit_event(AuditEvent(
                    company_id=row.company_id,
                    action="approval.review_denied",
                    target_type="approval",
                    target_id=approval_id,
                    actor_type="user",
                    actor_id=resolved_by,
                    detail={"reason": str(exc)},
                ))
                raise
            if digest is not None:
                row.metadata_json = {**(row.metadata_json or {}), "reviewed_intent_hash": digest}
        self._resolve_row(row, status_value, resolved_by=resolved_by, now=now)
        await self._session.flush()
        return approval_request_record(row)

    async def _lock_work_review_company(self, approval_id: ApprovalRequestId) -> None:
        # Match reassignment's company lock before taking the approval lock.
        await self._session.scalar(
            select(CompanyContextTable.company_id)
            .join(ApprovalRequestTable, ApprovalRequestTable.company_id == CompanyContextTable.company_id)
            .where(
                ApprovalRequestTable.approval_id == approval_id,
                ApprovalRequestTable.work_item_id.is_not(None),
                ApprovalRequestTable.metadata_json["execution_namespace"]
                .as_string()
                .in_(WORK_OWNER_REVIEW_NAMESPACES),
            )
            .with_for_update(of=CompanyContextTable, key_share=True)
        )

    async def _confirmed_review_hash(
        self,
        row: ApprovalRequestTable,
        *,
        resolved_by: str,
        reviewed_intent_hash: str | None,
        now: datetime,
    ) -> str | None:
        metadata = row.metadata_json or {}
        if NATIVE_WBS_REVIEW in metadata:
            digest = native_wbs_review_hash(
                metadata,
                requested_by=row.requested_by,
                source_agent_id=row.source_agent_id,
                category=row.category,
                proposed_action=row.proposed_action,
                affected_resources=row.affected_resources,
                expires_at=row.expires_at,
                now=now,
            )
            operator = current_operator()
            if (
                digest is None
                or reviewed_intent_hash != digest
                or operator is None
                or operator.is_development_fallback
                or operator.actor_id != resolved_by
                or not resolved_by.strip()
                or resolved_by.startswith("agent:")
                or not await self._matches_wbs_lineage(row)
            ):
                raise ApprovalReviewMismatchError(NATIVE_WBS_REVIEW_MISMATCH)
            operator.require("approval:resolve", row.company_id)
            return digest

        expiry = row.expires_at
        if expiry is not None and expiry.replace(tzinfo=expiry.tzinfo or UTC) <= now:
            raise ApprovalRequiredError("approval_expired")
        if not requires_heartbeat_review_confirmation(metadata):
            reviewed_owner = reviewed_execution_work_owner(metadata)
            if row.work_item_id is not None and (
                reviewed_owner is not None or metadata.get("execution_namespace") == MANUAL_WAKEUP
            ):
                current_owner = (await self._session.execute(
                    select(WorkItemTable.owner_agent_id, WorkItemTable.owner_user_id).where(
                        WorkItemTable.work_item_id == row.work_item_id,
                        WorkItemTable.company_id == row.company_id,
                    )
                )).one_or_none()
                if current_owner is None or tuple(current_owner) != reviewed_owner:
                    raise ApprovalReviewMismatchError("work_item_owner_changed")
            return None
        digest = scheduled_http_wakeup_review_hash(row.source_agent_id, metadata)
        if (
            digest is None
            or reviewed_intent_hash != digest
            or expiry is None
            or row.category != ApprovalCategory.TECHNICAL.value
            or row.run_id is not None
            or row.work_item_id is not None
            or row.goal_id is not None
            or "consumed_execution_id" in metadata
        ):
            raise HeartbeatReviewMismatchError(HEARTBEAT_REVIEW_MISMATCH)
        return digest

    async def _matches_wbs_lineage(self, row: ApprovalRequestTable) -> bool:
        goal_id = row.goal_id or ""
        work_item_id = row.work_item_id or ""
        if not all(value and value.strip() for value in (
            row.company_id, goal_id, work_item_id, row.run_id, row.trace_id,
        )):
            return False
        run = await self._session.scalar(
            select(AgentRunTable)
            .join(WorkItemTable, AgentRunTable.work_item_id == WorkItemTable.work_item_id)
            .join(GoalTable, WorkItemTable.goal_id == GoalTable.goal_id)
            .where(
                AgentRunTable.run_id == row.run_id,
                AgentRunTable.company_id == row.company_id,
                AgentRunTable.goal_id == row.goal_id,
                WorkItemTable.work_item_id == row.work_item_id,
                WorkItemTable.company_id == row.company_id,
                GoalTable.goal_id == row.goal_id,
                GoalTable.company_id == row.company_id,
            )
            .execution_options(populate_existing=True)
        )
        if (
            run is None
            or run.trace_id != row.trace_id
            or not isinstance(run.input_event, dict)
            or not isinstance(run.output_events, list)
            or (run.metadata_json is not None and not isinstance(run.metadata_json, dict))
        ):
            return False
        try:
            verify_intake(
                agent_run_record(run),
                company_id=row.company_id,
                goal_id=goal_id,
                work_item_id=work_item_id,
            )
        except (ValidationError, ExecutionDenied):
            return False
        return True

    @staticmethod
    def _resolve_row(
        row: ApprovalRequestTable, status: str, *, resolved_by: str, now: datetime
    ) -> None:
        row.status = status
        row.resolved_by = resolved_by
        row.resolved_at = now
        row.updated_at = now

    async def lock_heartbeat_review(
        self, role: AgentRoleTable
    ) -> tuple[ApprovalRequestTable, str, dict] | None:
        if role.heartbeat_approval_id is None:
            return None
        row = await self._get_approval_row(ApprovalRequestId(role.heartbeat_approval_id), lock=True)
        if (
            row is None
            or row.company_id != role.company_id
            or row.source_agent_id != role.agent_id
            or row.category != ApprovalCategory.TECHNICAL.value
            or row.run_id is not None
            or row.work_item_id is not None
            or row.goal_id is not None
        ):
            return None
        metadata = row.metadata_json or {}
        if NATIVE_WBS_REVIEW in metadata:
            return None
        slot = canonical_heartbeat_slot(role.agent_id, metadata.get("reviewed_parameters"))
        if (
            slot is None
            or slot[0] != metadata.get("execution_key")
            or metadata.get("execution_namespace") != SCHEDULED_HEARTBEAT
            or metadata.get("consumed_execution_id")
        ):
            return None
        return row, *slot

    async def heartbeat_review_closed(
        self, row: ApprovalRequestTable, *, now: datetime
    ) -> bool:
        """Expire a pending review when due and report whether its slot is closed."""
        if row.status in {"rejected", "expired"}:
            return True
        if row.status not in {"pending", "approved"} or row.expires_at is None:
            return False
        expiry = row.expires_at
        if (expiry.replace(tzinfo=UTC) if expiry.tzinfo is None else expiry) > now:
            return False
        await self.close_pending_heartbeat_review(row, ApprovalStatus.EXPIRED, now=now)
        return True

    async def close_pending_heartbeat_review(
        self, row: ApprovalRequestTable, status: ApprovalStatus, *, now: datetime
    ) -> None:
        if row.status != "pending":
            return
        aggregate = ApprovalRequestAggregate.from_record(approval_request_record(row))
        aggregate.transition_to(status)
        self._resolve_row(row, status.value, resolved_by="control-plane:scheduler", now=now)
        await append_control_plane_domain_event_audits(
            self,
            aggregate.pull_events(),
            DomainEventAuditContext(actor_id="control-plane:scheduler"),
        )

    async def append_audit_event(self, event: AuditEvent) -> AuditEvent:
        return await self._companies.append_audit_event(event)
