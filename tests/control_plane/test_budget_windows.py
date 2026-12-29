"""Compare persisted budget admission with exact UTC-window arithmetic."""

from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from fractions import Fraction
from itertools import product

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shared.control_plane.budget_store import build_budget_usage_row
from shared.control_plane.domain.execution_policy import ExecutionDenied
from shared.control_plane.execution_models import ExecutionLeaseTable, ExecutionReservationTable
from shared.control_plane.execution_store import SqlAlchemyExecutionGovernanceStore
from shared.control_plane.models import BudgetUsage
from shared.control_plane.tables import BudgetHoldTable, BudgetPolicyTable, CompanyContextTable
from tests.control_plane.test_execution_governance import _postgres_schema_factory
from tests.control_plane.test_execution_governance import (
    execution_session_factory as execution_session_factory,
)

NOW = datetime(2040, 5, 17, 12, 34, 56, tzinfo=UTC)
STARTS = {
    "daily": datetime(2040, 5, 17, tzinfo=UTC),
    "monthly": datetime(2040, 5, 1, tzinfo=UTC),
    "quarterly": datetime(2040, 4, 1, tzinfo=UTC),
    "total": datetime(1970, 1, 1, tzinfo=UTC),
}
EDGES = {
    "before": (-timedelta(microseconds=1), timezone(timedelta(hours=2))),
    "on": (timedelta(), timezone(-timedelta(hours=4))),
}
MODEL = "budget-windows"
CEILING = Decimal("0.15")
LIMIT_STEP = Fraction("0.000001")
HOLD_AMOUNTS = (0.1, 0.1)
RESERVATION_AMOUNT = Decimal("0.3")


async def _assert_budget_windows_match_rational_model(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    cases = product(
        STARTS,
        EDGES,
        ("open", "charged", "released"),
        ("reserved", "settled"),
        ("forward", "reverse"),
    )
    company_id = "cmp_budget_windows"
    expected_limits: dict[str, tuple[str, Fraction]] = {}
    async with factory.begin() as session:
        session.add(CompanyContextTable(company_id=company_id, name="Budget windows"))
        await session.flush()
        for index, (period, edge, hold_state, reservation_state, insert_order) in enumerate(cases):
            budget_id = f"bud_windows_{index:03d}"
            execution_id = f"lease_{budget_id}"
            start = STARTS[period]
            delta, zone = EDGES[edge]
            edge_at = (start + delta).astimezone(zone)
            before = start - timedelta(microseconds=1)
            charge_inputs = ((0.1, NOW), (0.1, NOW), (0.2, NOW), (0.1, edge_at))
            required = Fraction(CEILING) + sum(
                Fraction(str(amount))
                for amount, created_at in charge_inputs
                if created_at.astimezone(UTC) >= start
            )
            if hold_state == "open":
                required += sum(Fraction(str(amount)) for amount in HOLD_AMOUNTS)
            if reservation_state == "reserved":
                required += Fraction(RESERVATION_AMOUNT)
            case = f"{period=} {edge=} {hold_state=} {reservation_state=} {insert_order=}"
            expected_limits[budget_id] = (case, required)

            policy = BudgetPolicyTable(
                budget_id=budget_id,
                company_id=company_id,
                scope="company",
                period=period,
                limit_usd=float(required),
            )
            lease = ExecutionLeaseTable(
                execution_id=execution_id,
                company_id=company_id,
                resource_id=f"agent:{MODEL}",
                intent_hash=MODEL,
                run_id=f"run_{budget_id}",
                owner_id=MODEL,
                state="running" if reservation_state == "reserved" else "succeeded",
                created_at=before,
                expires_at=NOW,
            )
            session.add_all((policy, lease))
            await session.flush()

            charges = [
                BudgetUsage(
                    usage_id=f"usage_{budget_id}_{charge_index}",
                    company_id=company_id,
                    budget_id=budget_id,
                    cost_usd=amount,
                    model=MODEL,
                    created_at=created_at,
                )
                for charge_index, (amount, created_at) in enumerate(charge_inputs)
            ]
            ordered_charges = charges if insert_order == "forward" else reversed(charges)
            for charge in ordered_charges:
                session.add(build_budget_usage_row(charge))
                await session.flush()

            released = hold_state == "released"
            for hold_index, amount in enumerate(HOLD_AMOUNTS):
                usage_id = charges[hold_index].usage_id
                session.add(
                    BudgetHoldTable(
                        attempt_id=f"hold_{usage_id}",
                        company_id=company_id,
                        budget_id=budget_id,
                        estimated_cost_usd=amount,
                        model=MODEL,
                        source_agent_id=MODEL,
                        state=hold_state,
                        created_at=before,
                        terminal_at=None if hold_state == "open" else NOW,
                        usage_id=usage_id if hold_state == "charged" else None,
                        operator_id=MODEL if released else None,
                        reason="Test release" if released else None,
                        evidence_ref="test" if released else None,
                    )
                )
            session.add(
                ExecutionReservationTable(
                    execution_id=execution_id,
                    budget_id=budget_id,
                    amount_usd=RESERVATION_AMOUNT,
                    state=reservation_state,
                    created_at=before,
                )
            )

    assert len(expected_limits) == 96
    async with factory(autoflush=False) as reader:
        store = SqlAlchemyExecutionGovernanceStore(reader)
        for budget_id, (case, required) in expected_limits.items():
            policy = await reader.get(BudgetPolicyTable, budget_id)
            assert policy is not None, case
            for limit in (required, required - LIMIT_STEP):
                if limit < required:
                    policy.limit_usd = float(limit)
                context = f"{case} limit={policy.limit_usd} required={float(required)}"
                assert Fraction(str(policy.limit_usd)) == limit, context
                expected = ("execution_budget_exceeded", 403) if limit < required else None
                try:
                    await store._check_budget_amounts([policy], MODEL, NOW, CEILING)
                except ExecutionDenied as denial:
                    actual = (denial.reason, denial.status_code)
                else:
                    actual = None
                assert actual == expected, context


@pytest.mark.asyncio
async def test_sqlite_budget_windows_match_rational_model(
    execution_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _assert_budget_windows_match_rational_model(execution_session_factory)


@pytest.mark.asyncio
async def test_postgres_budget_windows_match_rational_model() -> None:
    async with _postgres_schema_factory("budget_windows") as factory:
        await _assert_budget_windows_match_rational_model(factory)
