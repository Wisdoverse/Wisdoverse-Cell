"""SQLAlchemy adapter for control-plane budget persistence."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any

from sqlalchemy import ColumnElement, Select, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import ExecutableReturnsRows

from shared.core.identifiers import BudgetPolicyId, CompanyId

from .budget_ports import ControlPlaneBudgetStore
from .company_store import SqlAlchemyControlPlaneCompanyStore
from .domain.budget_amount import BUDGET_AMOUNT_CONTEXT, BudgetAmount
from .domain.budget_policy import BUDGET_POLICY_STATUS_ACTIVE
from .domain.budget_usage import BudgetUsage as BudgetUsageAggregate
from .domain_records import budget_policy_record, budget_usage_record
from .execution_models import ExecutionReservationTable
from .models import (
    AuditEvent,
    BudgetPeriod,
    BudgetPolicy,
    BudgetScope,
    BudgetUsage,
    CompanyContext,
)
from .store_utils import model_values, now_utc, to_db_value
from .tables import BudgetHoldTable, BudgetPolicyTable, BudgetUsageTable, CompanyContextTable


def build_budget_usage_row(usage: BudgetUsage) -> BudgetUsageTable:
    aggregate = BudgetUsageAggregate.for_recording(usage)
    values = model_values(aggregate.record)
    created_at = aggregate.record.created_at
    # SQLite stores the wall time without its UTC offset.
    if created_at.utcoffset() is not None:
        values["created_at"] = created_at.astimezone(UTC)
    return BudgetUsageTable(**values)


def budget_charge_groups(predicate: ColumnElement[bool]) -> Select:
    usage = BudgetUsageTable
    return (
        select(usage.budget_id, usage.cost_usd, func.count())
        .where(predicate)
        .group_by(usage.budget_id, usage.cost_usd)
    )


def open_call_hold_groups(budget_ids: Iterable[str]) -> Select:
    hold = BudgetHoldTable
    return (
        select(hold.budget_id, hold.estimated_cost_usd, func.count())
        .where(hold.budget_id.in_(budget_ids), hold.state == "open")
        .group_by(hold.budget_id, hold.estimated_cost_usd)
    )


async def accumulate_budget_groups(
    session: AsyncSession,
    statement: ExecutableReturnsRows,
    totals: dict[str, Decimal | None],
) -> None:
    result = await session.stream(statement.execution_options(yield_per=512))
    try:
        with localcontext(BUDGET_AMOUNT_CONTEXT):
            async for batch in result.partitions():
                for budget_id, amount, count in batch:
                    total = totals[budget_id]
                    if total is None:
                        continue
                    try:
                        value = Decimal(str(amount))
                    except InvalidOperation:
                        totals[budget_id] = None
                        continue
                    totals[budget_id] = (
                        total + value * count if value.is_finite() and value >= 0 else None
                    )
    finally:
        await result.close()


async def accumulate_execution_reservations(
    session: AsyncSession, totals: dict[str, Decimal | None]
) -> None:
    reservation = ExecutionReservationTable
    held = (
        select(reservation.budget_id, reservation.amount_usd, func.count())
        .where(reservation.budget_id.in_(totals), reservation.state == "reserved")
        .group_by(reservation.budget_id, reservation.amount_usd)
    )
    await accumulate_budget_groups(session, held, totals)


async def accumulate_outstanding_budget_amounts(
    session: AsyncSession, totals: dict[str, Decimal | None]
) -> None:
    await accumulate_execution_reservations(session, totals)
    await accumulate_budget_groups(session, open_call_hold_groups(totals), totals)


class SqlAlchemyControlPlaneBudgetStore(ControlPlaneBudgetStore):
    """Session-scoped control-plane budget store."""

    def __init__(self, session: AsyncSession):
        self._session = session
        self._companies = SqlAlchemyControlPlaneCompanyStore(session)

    async def create_company(self, company: CompanyContext) -> CompanyContext:
        return await self._companies.create_company(company)

    async def get_company(self, company_id: CompanyId) -> CompanyContext | None:
        return await self._companies.get_company(company_id)

    async def lock_company(self, company_id: CompanyId) -> bool:
        # FOR NO KEY UPDATE serializes writers and allows foreign-key checks.
        locked_id = await self._session.scalar(
            select(CompanyContextTable.company_id)
            .where(CompanyContextTable.company_id == company_id)
            .with_for_update(key_share=True)
        )
        return locked_id is not None

    async def lock_or_create_company(self, company: CompanyContext) -> None:
        """Lock the company or insert its default context for a budget policy."""
        company_id = CompanyId(company.company_id)
        if await self.lock_company(company_id):
            return
        if self._session.get_bind().dialect.name != "postgresql":
            # SQLite can commit the transaction when releasing a first-write savepoint.
            await self.create_company(company)
            return
        async with self._session.begin_nested():
            inserted_id = await self._session.scalar(
                insert(CompanyContextTable)
                .values(**model_values(company))
                .on_conflict_do_nothing(index_elements=[CompanyContextTable.company_id])
                .returning(CompanyContextTable.company_id)
            )
        # A concurrent insert can win outside the INSERT statement's snapshot.
        if inserted_id is None and not await self.lock_company(company_id):
            raise RuntimeError("Company disappeared during budget policy bootstrap")

    async def create_budget_policy(self, budget: BudgetPolicy) -> BudgetPolicy:
        row = BudgetPolicyTable(**model_values(budget))
        self._session.add(row)
        await self._session.flush()
        return budget_policy_record(row)

    async def get_budget_policy(self, budget_id: BudgetPolicyId) -> BudgetPolicy | None:
        row = await self._get_budget_policy_row(budget_id)
        return budget_policy_record(row) if row is not None else None

    async def get_budget_policy_for_update(
        self, budget_id: BudgetPolicyId, *, company_id: CompanyId
    ) -> BudgetPolicy | None:
        row = await self._session.scalar(
            select(BudgetPolicyTable)
            .where(
                BudgetPolicyTable.budget_id == budget_id,
                BudgetPolicyTable.company_id == company_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return budget_policy_record(row) if row is not None else None

    async def _get_budget_policy_row(self, budget_id: BudgetPolicyId) -> BudgetPolicyTable | None:
        result = await self._session.execute(
            select(BudgetPolicyTable).where(BudgetPolicyTable.budget_id == budget_id)
        )
        return result.scalar_one_or_none()

    async def list_budget_policies(
        self,
        *,
        company_id: CompanyId,
        scope: BudgetScope | str | None = None,
        exclude_scope: BudgetScope | None = None,
        scope_id: str | None = None,
        period: BudgetPeriod | str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[BudgetPolicy]:
        query = select(BudgetPolicyTable).where(BudgetPolicyTable.company_id == company_id)
        if scope:
            query = query.where(BudgetPolicyTable.scope == to_db_value(scope))
        if exclude_scope is not None:
            query = query.where(BudgetPolicyTable.scope != exclude_scope.value)
        if scope_id:
            query = query.where(BudgetPolicyTable.scope_id == scope_id)
        if period:
            query = query.where(BudgetPolicyTable.period == to_db_value(period))
        if status:
            query = query.where(BudgetPolicyTable.status == status)
        result = await self._session.execute(
            query.order_by(BudgetPolicyTable.created_at.desc()).limit(limit)
        )
        return [budget_policy_record(row) for row in result.scalars().all()]

    async def update_budget_policy(
        self,
        budget_id: BudgetPolicyId,
        *,
        limit_usd: float | None = None,
        warning_threshold: float | None = None,
        status: str | None = None,
        model_allowlist: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> BudgetPolicy | None:
        row = await self._get_budget_policy_row(budget_id)
        if row is None:
            return None
        if limit_usd is not None:
            row.limit_usd = limit_usd
        if warning_threshold is not None:
            row.warning_threshold = warning_threshold
        if status is not None:
            row.status = status
        if model_allowlist is not None:
            row.model_allowlist = to_db_value(model_allowlist)
        if metadata is not None:
            row.metadata_json = to_db_value(metadata)
        row.updated_at = now_utc()
        await self._session.flush()
        return budget_policy_record(row)

    async def get_active_budget_policy(
        self,
        *,
        company_id: CompanyId,
        scope: BudgetScope | str,
        period: BudgetPeriod | str,
        scope_id: str | None = None,
    ) -> BudgetPolicy | None:
        policies = await self.find_active_budget_policies(
            company_id=company_id, scope=scope, scope_id=scope_id, period=period, limit=1
        )
        return policies[0] if policies else None

    async def find_active_budget_policies(
        self,
        *,
        company_id: CompanyId,
        scope: BudgetScope | str,
        period: BudgetPeriod | str,
        scope_id: str | None,
        limit: int,
    ) -> list[BudgetPolicy]:
        query = select(BudgetPolicyTable).where(
            BudgetPolicyTable.company_id == company_id,
            BudgetPolicyTable.scope == to_db_value(scope),
            BudgetPolicyTable.period == to_db_value(period),
            BudgetPolicyTable.status == BUDGET_POLICY_STATUS_ACTIVE,
        )
        if scope_id is None:
            query = query.where(BudgetPolicyTable.scope_id.is_(None))
        else:
            query = query.where(BudgetPolicyTable.scope_id == scope_id)

        result = await self._session.execute(
            query.order_by(BudgetPolicyTable.created_at.desc())
            .limit(limit)
            .execution_options(populate_existing=True)
        )
        return [budget_policy_record(row) for row in result.scalars().all()]

    async def record_budget_usage(self, usage: BudgetUsage) -> BudgetUsage:
        row = build_budget_usage_row(usage)
        self._session.add(row)
        await self._session.flush()
        return budget_usage_record(row)

    async def list_budget_usage(
        self,
        *,
        company_id: CompanyId,
        budget_id: BudgetPolicyId | None = None,
        run_id: str | None = None,
        trace_id: str | None = None,
        limit: int = 50,
    ) -> list[BudgetUsage]:
        query = select(BudgetUsageTable).where(BudgetUsageTable.company_id == company_id)
        if budget_id:
            query = query.where(BudgetUsageTable.budget_id == budget_id)
        query = query.order_by(BudgetUsageTable.created_at.desc())
        if run_id:
            query = query.where(BudgetUsageTable.run_id == run_id).order_by(
                BudgetUsageTable.usage_id.desc()
            )
        if trace_id:
            query = query.where(BudgetUsageTable.trace_id == trace_id)
        result = await self._session.execute(query.limit(limit))
        return [budget_usage_record(row) for row in result.scalars().all()]

    async def get_budget_usage_amount(self, budget_id: str) -> BudgetAmount:
        charges = budget_charge_groups(BudgetUsageTable.budget_id == budget_id)
        totals: dict[str, Decimal | None] = {budget_id: Decimal(0)}
        await accumulate_budget_groups(self._session, charges, totals)
        total = totals[budget_id]
        if total is None:
            raise ValueError("budget usage must be finite and non-negative")
        return BudgetAmount.non_negative_usd(total)

    async def get_budget_usage_total(self, budget_id: BudgetPolicyId) -> float:
        return (await self.get_budget_usage_amount(budget_id)).as_float()

    async def append_audit_event(self, event: AuditEvent) -> AuditEvent:
        return await self._companies.append_audit_event(event)
