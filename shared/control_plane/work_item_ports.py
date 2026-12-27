"""Ports for control-plane work-item persistence."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from shared.core.identifiers import CompanyId, GoalId, WorkItemId

from .domain.work_item import WorkItem as WorkItemAggregate
from .models import AuditEvent, CompanyContext, Goal, WorkItem, WorkItemStatus


class ControlPlaneWorkItemStore(Protocol):
    """Persistence operations required by work-item use cases.

    `work_item_id` parameters use the `WorkItemId` `NewType` from
    `shared.core.identifiers` (DDD-007 first adoption). At runtime
    `WorkItemId` is a plain `str`; static type checkers treat it as a
    distinct type so a `GoalId` or raw `str` cannot be passed where a
    `WorkItemId` is expected.
    """

    async def create_company(self, company: CompanyContext) -> CompanyContext:
        """Create a control-plane company context."""

    async def get_company(self, company_id: CompanyId) -> CompanyContext | None:
        """Return a company context if it exists."""

    async def get_goal(self, goal_id: GoalId) -> Goal | None:
        """Return one goal for linkage validation."""

    async def create_work_item(self, work_item: WorkItem) -> WorkItem:
        """Create a work item."""

    async def get_work_item(self, work_item_id: WorkItemId) -> WorkItem | None:
        """Return one work item by typed identifier."""

    async def get_work_item_statuses(
        self, company_id: CompanyId, work_item_ids: Sequence[WorkItemId]
    ) -> dict[WorkItemId, str]:
        """Return current statuses for the requested work items in one company."""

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
        """Apply a scoped change under lock and return the record and undrained aggregate.

        A supplied acceptance ID must match the locked record.
        A missing status retains the current status. The use case drains the aggregate
        before staging audit and outbox records in the same transaction.
        """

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
        """Return work items for one company."""

    async def update_work_item_status(
        self,
        work_item_id: WorkItemId,
        *,
        status: str,
        owner_agent_id: str | None = None,
        owner_user_id: str | None = None,
    ) -> WorkItem | None:
        """Update one work-item status by typed identifier."""

    async def append_audit_event(self, event: AuditEvent) -> AuditEvent:
        """Append a control-plane audit event."""
