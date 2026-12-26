"""SQLAlchemy adapter for budget guard persistence."""

from __future__ import annotations

from dataclasses import asdict
from decimal import Decimal
from typing import Literal, cast

from sqlalchemy import select, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from shared.core.identifiers import AgentRunId, CompanyId

from .agent_run_store import SqlAlchemyControlPlaneAgentRunStore
from .budget_guard_ports import BudgetHoldCursorError, ControlPlaneBudgetGuardStore
from .budget_store import (
    SqlAlchemyControlPlaneBudgetStore,
    accumulate_outstanding_budget_amounts,
)
from .domain.budget_amount import BudgetAmount
from .domain.budget_hold import BudgetHold, BudgetHoldConflict, BudgetHoldReconciliation
from .domain_records import agent_run_record, budget_usage_record
from .execution_models import ExecutionLeaseTable
from .models import AgentRun, AuditEvent, BudgetPeriod, BudgetPolicy, BudgetScope, BudgetUsage
from .store_utils import now_utc
from .tables import AgentRunTable, BudgetHoldTable, BudgetUsageTable, GoalTable, WorkItemTable


class SqlAlchemyControlPlaneBudgetGuardStore(ControlPlaneBudgetGuardStore):
    """Session-scoped budget guard store."""

    def __init__(self, session: AsyncSession):
        self._session = session
        self._runs = SqlAlchemyControlPlaneAgentRunStore(session)
        self._budgets = SqlAlchemyControlPlaneBudgetStore(session)

    async def get_active_budget_policy(
        self,
        *,
        company_id: CompanyId,
        scope: BudgetScope | str,
        period: BudgetPeriod | str,
        scope_id: str | None = None,
    ) -> BudgetPolicy | None:
        return await self._budgets.get_active_budget_policy(
            company_id=company_id,
            scope=scope,
            period=period,
            scope_id=scope_id,
        )

    async def get_budget_usage_amount(self, budget_id: str) -> BudgetAmount:
        return await self._budgets.get_budget_usage_amount(budget_id)

    async def get_budget_usage_total(self, budget_id: str) -> float:
        return (await self.get_budget_usage_amount(budget_id)).as_float()

    async def get_outstanding_budget_amount(self, budget_id: str) -> BudgetAmount:
        totals: dict[str, Decimal | None] = {budget_id: Decimal(0)}
        await accumulate_outstanding_budget_amounts(self._session, totals)
        total = totals[budget_id]
        if total is None:
            raise ValueError("outstanding budget amounts must be finite and non-negative")
        return BudgetAmount.non_negative_usd(total)

    async def lock_company(self, company_id: CompanyId) -> bool:
        return await self._budgets.lock_company(company_id)

    async def find_active_budget_policies(
        self,
        *,
        company_id: CompanyId,
        scope: BudgetScope,
        period: BudgetPeriod,
        scope_id: str | None,
    ) -> list[BudgetPolicy]:
        return await self._budgets.find_active_budget_policies(
            company_id=company_id, scope=scope, scope_id=scope_id, period=period, limit=2
        )

    async def budget_scope_exists(
        self, company_id: CompanyId, scope: BudgetScope, scope_id: str
    ) -> bool:
        if scope == BudgetScope.GOAL:
            query = select(GoalTable.goal_id).where(
                GoalTable.goal_id == scope_id, GoalTable.company_id == company_id
            )
        else:
            query = select(WorkItemTable.work_item_id).where(
                WorkItemTable.work_item_id == scope_id, WorkItemTable.company_id == company_id
            )
        return await self._session.scalar(query) is not None

    async def get_budget_hold_run(
        self, company_id: CompanyId, source_agent_id: str, run_id: str
    ) -> AgentRun | None:
        if not self._session.autoflush:
            # Refreshing the run can discard pending caller edits.
            key = self._session.identity_key(AgentRunTable, run_id)
            run = self._session.identity_map.get(key)
            if run is not None and (run in self._session.deleted or self._session.is_modified(run)):
                return None
        executor_owned = (
            select(ExecutionLeaseTable.run_id).where(ExecutionLeaseTable.run_id == run_id).exists()
        )
        row = await self._session.scalar(
            select(AgentRunTable)
            .where(
                AgentRunTable.company_id == company_id,
                AgentRunTable.agent_id == source_agent_id,
                AgentRunTable.run_id == run_id,
                ~executor_owned,
            )
            .execution_options(populate_existing=True)
        )
        return agent_run_record(row) if row is not None else None

    async def budget_hold_exists(self, attempt_id: str) -> bool:
        return (
            await self._session.scalar(
                select(BudgetHoldTable.attempt_id).where(BudgetHoldTable.attempt_id == attempt_id)
            )
            is not None
        )

    async def insert_budget_hold(self, hold: BudgetHold) -> bool:
        insert_hold = sqlite_insert if self._session.get_bind().dialect.name == "sqlite" else insert
        inserted = await self._session.scalar(
            insert_hold(BudgetHoldTable)
            .values(**asdict(hold))
            .on_conflict_do_nothing(index_elements=[BudgetHoldTable.attempt_id])
            .returning(BudgetHoldTable.attempt_id)
        )
        return inserted is not None

    async def get_budget_hold_for_update(
        self, company_id: CompanyId, attempt_id: str
    ) -> tuple[BudgetHold, BudgetHoldReconciliation | None] | None:
        row = await self._session.scalar(
            select(BudgetHoldTable)
            .where(
                BudgetHoldTable.company_id == company_id,
                BudgetHoldTable.attempt_id == attempt_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if row is None:
            return None
        reconciliation = None
        if row.operator_id is not None:
            assert row.reason is not None and row.evidence_ref is not None
            reconciliation = BudgetHoldReconciliation(row.operator_id, row.reason, row.evidence_ref)
        return _hold_record(row), reconciliation

    async def finish_budget_hold(
        self,
        hold: BudgetHold,
        *,
        usage_id: str | None,
        reconciliation: BudgetHoldReconciliation | None,
    ) -> BudgetHold:
        row = await self._session.scalar(
            update(BudgetHoldTable)
            .where(
                BudgetHoldTable.attempt_id == hold.attempt_id,
                BudgetHoldTable.company_id == hold.company_id,
                BudgetHoldTable.state == "open",
            )
            .values(
                state="charged" if usage_id is not None else "released",
                usage_id=usage_id,
                terminal_at=now_utc(),
                **(asdict(reconciliation) if reconciliation is not None else {}),
            )
            .returning(BudgetHoldTable)
            .execution_options(populate_existing=True)
        )
        if row is None:
            raise BudgetHoldConflict("budget_hold_closed")
        return _hold_record(row)

    async def get_budget_hold_usage(self, usage_id: str) -> BudgetUsage:
        row = await self._session.get(BudgetUsageTable, usage_id, populate_existing=True)
        if row is None:
            raise RuntimeError("Charged hold has no linked usage")
        return budget_usage_record(row)

    async def list_open_holds(
        self, company_id: CompanyId, limit: int, *, cursor: str | None = None
    ) -> list[BudgetHold]:
        query = select(BudgetHoldTable).where(
            BudgetHoldTable.company_id == company_id,
            BudgetHoldTable.state == "open",
        )
        if cursor is not None:
            created_at = await self._session.scalar(
                select(BudgetHoldTable.created_at).where(
                    BudgetHoldTable.company_id == company_id,
                    BudgetHoldTable.attempt_id == cursor,
                )
            )
            if created_at is None:
                raise BudgetHoldCursorError("budget_hold_cursor_invalid")
            query = query.where(
                tuple_(BudgetHoldTable.created_at, BudgetHoldTable.attempt_id) > (created_at, cursor)
            )
        rows = await self._session.scalars(
            query.order_by(BudgetHoldTable.created_at, BudgetHoldTable.attempt_id).limit(limit)
        )
        return [_hold_record(row) for row in rows]

    async def record_budget_usage(self, usage: BudgetUsage) -> BudgetUsage:
        return await self._budgets.record_budget_usage(usage)

    async def append_audit_event(self, event: AuditEvent) -> AuditEvent:
        return await self._budgets.append_audit_event(event)

    async def add_agent_run_usage(
        self,
        run_id: str,
        *,
        cost_usd: float,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
    ) -> AgentRun | None:
        return await self._runs.add_agent_run_usage(
            AgentRunId(run_id),
            cost_usd=cost_usd,
            input_tokens=input_tokens or 0,
            output_tokens=output_tokens or 0,
        )


def _hold_record(row: BudgetHoldTable) -> BudgetHold:
    return BudgetHold(
        attempt_id=row.attempt_id,
        company_id=row.company_id,
        budget_id=row.budget_id,
        estimated_cost_usd=row.estimated_cost_usd,
        model=row.model,
        source_agent_id=row.source_agent_id,
        run_id=row.run_id,
        trace_id=row.trace_id,
        created_at=row.created_at,
        state=cast("Literal['open', 'charged', 'released']", row.state),
        usage_id=row.usage_id,
    )
