"""SQLAlchemy adapter for control-plane work-item persistence."""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.core.identifiers import CompanyId, GoalId, WorkItemId

from .company_store import SqlAlchemyControlPlaneCompanyStore
from .domain.execution_policy import ExecutionDenied
from .domain.work_item import WorkItem as WorkItemAggregate
from .domain_records import work_item_record
from .execution_models import ExecutionLeaseTable
from .goal_store import SqlAlchemyControlPlaneGoalStore
from .models import AuditEvent, CompanyContext, Goal, WorkItem, WorkItemStatus
from .store_utils import model_values, now_utc
from .tables import CompanyContextTable, WorkItemTable
from .work_item_ports import ControlPlaneWorkItemStore


class SqlAlchemyControlPlaneWorkItemStore(ControlPlaneWorkItemStore):
    """Session-scoped control-plane work-item store."""

    def __init__(self, session: AsyncSession):
        self._session = session
        self._companies = SqlAlchemyControlPlaneCompanyStore(session)
        self._goals = SqlAlchemyControlPlaneGoalStore(session)

    async def create_company(self, company: CompanyContext) -> CompanyContext:
        return await self._companies.create_company(company)

    async def get_company(self, company_id: CompanyId) -> CompanyContext | None:
        return await self._companies.get_company(company_id)

    async def get_goal(self, goal_id: GoalId) -> Goal | None:
        return await self._goals.get_goal(goal_id)

    async def create_work_item(self, work_item: WorkItem) -> WorkItem:
        row = WorkItemTable(**model_values(work_item))
        self._session.add(row)
        await self._session.flush()
        return work_item_record(row)

    async def get_work_item(self, work_item_id: WorkItemId) -> WorkItem | None:
        row = await self._get_work_item_row(work_item_id)
        return work_item_record(row) if row is not None else None

    async def get_work_item_statuses(
        self, company_id: CompanyId, work_item_ids: Sequence[WorkItemId]
    ) -> dict[WorkItemId, str]:
        if not work_item_ids:
            return {}
        result = await self._session.execute(
            select(WorkItemTable.work_item_id, WorkItemTable.status).where(
                WorkItemTable.company_id == company_id,
                WorkItemTable.work_item_id.in_(tuple(dict.fromkeys(work_item_ids))),
            )
        )
        return {WorkItemId(work_item_id): status for work_item_id, status in result}

    async def change_work_item_status(
        self,
        company_id: str,
        work_item_id: WorkItemId,
        *,
        status: WorkItemStatus | str | None,
        owner_agent_id: str | None,
        owner_user_id: str | None,
        expected_acceptance_id: str | None = None,
    ) -> tuple[WorkItem, WorkItemAggregate] | None:
        locked = await self._lock_work_item(company_id, work_item_id)
        if locked is None:
            return None
        row, has_active_lease = locked
        if (
            expected_acceptance_id is not None
            and expected_acceptance_id != (row.metadata_json or {}).get("acceptance_id")
        ):
            raise ExecutionDenied("acceptance_changed", 409)
        aggregate = WorkItemAggregate.from_record(work_item_record(row))
        if status is not None:
            aggregate.transition_to(status)
        if has_active_lease:
            raise ExecutionDenied("execution_control_or_recovery_required", 409)
        updated = await self._apply_status(
            row, aggregate.status.value, owner_agent_id, owner_user_id
        )
        return updated, aggregate

    async def _get_work_item_row(self, work_item_id: WorkItemId) -> WorkItemTable | None:
        result = await self._session.execute(
            select(WorkItemTable)
            .where(WorkItemTable.work_item_id == work_item_id)
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def _lock_work_item(
        self, company_id: str, work_item_id: WorkItemId
    ) -> tuple[WorkItemTable, bool] | None:
        # FOR NO KEY UPDATE preserves company-first ordering and permits FK key-share locks
        # already held by concurrent execution settlement.
        await self._session.scalar(
            select(CompanyContextTable)
            .where(CompanyContextTable.company_id == company_id)
            .with_for_update(key_share=True)
        )
        # Read leases in a new statement snapshot after acquiring the company lock.
        has_active_lease = (
            select(ExecutionLeaseTable.execution_id)
            .where(
                ExecutionLeaseTable.company_id == company_id,
                ExecutionLeaseTable.resource_id == f"work:{work_item_id}",
                ExecutionLeaseTable.state.in_(["running", "recovery_required"]),
            )
            .exists()
        )
        result = await self._session.execute(
            select(WorkItemTable, has_active_lease)
            .where(
                WorkItemTable.company_id == company_id, WorkItemTable.work_item_id == work_item_id
            )
            .with_for_update(of=WorkItemTable)
            .execution_options(populate_existing=True)
        )
        return result.tuples().one_or_none()

    async def list_work_items(
        self,
        *,
        company_id: CompanyId,
        status: str | None = None,
        priority: str | None = None,
        goal_id: str | None = None,
        owner_agent_id: str | None = None,
        owner_user_id: str | None = None,
        search: str | None = None,
        limit: int = 100,
    ) -> list[WorkItem]:
        query = select(WorkItemTable).where(WorkItemTable.company_id == company_id)
        if status:
            query = query.where(WorkItemTable.status == status)
        if priority:
            query = query.where(WorkItemTable.priority == priority)
        if goal_id:
            query = query.where(WorkItemTable.goal_id == goal_id)
        if owner_agent_id:
            query = query.where(WorkItemTable.owner_agent_id == owner_agent_id)
        if owner_user_id:
            query = query.where(WorkItemTable.owner_user_id == owner_user_id)
        if search:
            pattern = f"%{search}%"
            query = query.where(
                or_(
                    WorkItemTable.title.ilike(pattern),
                    WorkItemTable.description.ilike(pattern),
                    WorkItemTable.external_ref.ilike(pattern),
                )
            )
        result = await self._session.execute(
            query.order_by(WorkItemTable.created_at.desc()).limit(limit)
        )
        return [work_item_record(row) for row in result.scalars().all()]

    async def update_work_item_status(
        self,
        work_item_id: WorkItemId,
        *,
        status: str,
        owner_agent_id: str | None = None,
        owner_user_id: str | None = None,
    ) -> WorkItem | None:
        row = await self._get_work_item_row(work_item_id)
        if row is None:
            return None
        locked = await self._lock_work_item(row.company_id, work_item_id)
        if locked is None:
            return None
        row, has_active_lease = locked
        if has_active_lease:
            raise ExecutionDenied("execution_control_or_recovery_required", 409)
        aggregate = WorkItemAggregate.from_record(work_item_record(row))
        aggregate.transition_to(status)
        return await self._apply_status(row, status, owner_agent_id, owner_user_id)

    async def _apply_status(
        self, row: WorkItemTable, status: str, owner_agent_id: str | None, owner_user_id: str | None
    ) -> WorkItem:
        if status == "completed":
            from .outcome_store import SqlAlchemyOutcomeStore

            await SqlAlchemyOutcomeStore(self._session).require_accepted(row)
        if (
            row.status == status
            and owner_agent_id in (None, row.owner_agent_id)
            and owner_user_id in (None, row.owner_user_id)
        ):
            return work_item_record(row)
        row.status = status
        if owner_agent_id is not None:
            row.owner_agent_id = owner_agent_id
        if owner_user_id is not None:
            row.owner_user_id = owner_user_id
        row.updated_at = now_utc()
        await self._session.flush()
        return work_item_record(row)

    async def append_audit_event(self, event: AuditEvent) -> AuditEvent:
        return await self._companies.append_audit_event(event)
