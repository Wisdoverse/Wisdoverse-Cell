"""Tests for control-plane budget application use cases."""

import asyncio

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from shared.control_plane.audit_event_store import SqlAlchemyControlPlaneAuditEventStore
from shared.control_plane.budget_store import SqlAlchemyControlPlaneBudgetStore
from shared.control_plane.budget_use_cases import (
    ActiveBudgetPolicyConflictError,
    create_budget_policy_with_audit,
    update_budget_policy_with_audit,
)
from shared.control_plane.domain.budget_policy import (
    BUDGET_POLICY_STATUS_ACTIVE,
    BUDGET_POLICY_STATUS_PAUSED,
)
from shared.control_plane.models import BudgetPeriod, BudgetPolicy, BudgetScope, CompanyContext
from shared.control_plane.tables import BudgetPolicyTable, CompanyContextTable
from shared.schemas.event import EventTypes
from tests.control_plane.test_execution_governance import _postgres_schema_factory


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["missing-company", "existing-company", "paused-siblings"])
@pytest.mark.parametrize("commit_first", [True, False], ids=["commit-first", "rollback-first"])
async def test_postgres_budget_policy_writes_allow_only_one_active_policy(
    scenario: str, commit_first: bool
) -> None:
    company_id = "cmp_budget_policy_race"
    actor = "human:finance"
    activate = scenario == "paused-siblings"
    first_policy, second_policy = [
        BudgetPolicy(
            company_id=company_id,
            scope=BudgetScope.AGENT if activate else BudgetScope.COMPANY,
            scope_id="dev-agent" if activate else None,
            period=BudgetPeriod.DAILY,
            limit_usd=20,
            status=BUDGET_POLICY_STATUS_PAUSED if activate else BUDGET_POLICY_STATUS_ACTIVE,
        )
        for _ in range(2)
    ]

    async def write_policy(store: SqlAlchemyControlPlaneBudgetStore, policy: BudgetPolicy) -> None:
        if activate:
            await update_budget_policy_with_audit(
                store,
                company_id=company_id,
                budget_id=policy.budget_id,
                status=BUDGET_POLICY_STATUS_ACTIVE,
                actor_id=actor,
                changed_fields=["status"],
            )
        else:
            await create_budget_policy_with_audit(store, policy, created_by=actor)

    async with _postgres_schema_factory("test_active_budget_policy") as factory:
        async with factory() as first, factory() as second:
            first_store = SqlAlchemyControlPlaneBudgetStore(first)
            if activate:
                for policy in (first_policy, second_policy):
                    await create_budget_policy_with_audit(first_store, policy, created_by=actor)
            elif scenario == "existing-company":
                await first_store.create_company(CompanyContext(company_id=company_id, name="Test"))
            await first.commit()
            if scenario == "missing-company":
                schema = first.get_bind().get_execution_options()["schema_translate_map"][None]
                await first.execute(
                    text(
                        f"ALTER TABLE {schema}.control_plane_companies "
                        "RENAME CONSTRAINT control_plane_companies_pkey TO pk_company_id"
                    )
                )
                await first.commit()

            for session in (first, second):
                await session.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
            first_pid = await first.scalar(text("SELECT pg_backend_pid()"))
            second_pid = await second.scalar(text("SELECT pg_backend_pid()"))
            await write_policy(first_store, first_policy)
            competing = asyncio.create_task(
                write_policy(SqlAlchemyControlPlaneBudgetStore(second), second_policy)
            )
            try:
                async with asyncio.timeout(10):
                    while not competing.done():
                        blockers = await first.scalar(
                            text("SELECT pg_blocking_pids(:pid)"), {"pid": second_pid}
                        )
                        if first_pid in blockers:
                            break
                    if commit_first:
                        await first.commit()
                    else:
                        await first.rollback()
                    try:
                        await competing
                    except ActiveBudgetPolicyConflictError as exc:
                        await second.rollback()
                        assert str(exc) == first_policy.budget_id
                        conflicted = True
                    else:
                        await second.commit()
                        conflicted = False
            finally:
                if not competing.done():
                    competing.cancel()
                await asyncio.gather(competing, return_exceptions=True)

        winner_id = (first_policy if commit_first else second_policy).budget_id
        expected_statuses = {winner_id: BUDGET_POLICY_STATUS_ACTIVE}
        expected_audits = [(EventTypes.BUDGET_POLICY_CREATED, winner_id)]
        if activate:
            loser_id = (second_policy if commit_first else first_policy).budget_id
            expected_statuses[loser_id] = BUDGET_POLICY_STATUS_PAUSED
            expected_audits.extend(
                [
                    (EventTypes.BUDGET_POLICY_CREATED, loser_id),
                    (EventTypes.BUDGET_POLICY_UPDATED, winner_id),
                ]
            )
        async with factory() as reader:
            policies = await SqlAlchemyControlPlaneBudgetStore(reader).list_budget_policies(
                company_id=company_id
            )
            audits = await SqlAlchemyControlPlaneAuditEventStore(reader).list_audit_events(
                company_id=company_id, target_type="budget_policy"
            )
        assert {policy.budget_id: policy.status for policy in policies} == expected_statuses
        actual_audits = [(audit.action, audit.target_id) for audit in audits]
        assert sorted(actual_audits) == sorted(expected_audits)
        assert conflicted is commit_first


@pytest.mark.asyncio
@pytest.mark.parametrize("pause_commits", [True, False], ids=["pause-commits", "pause-rolls-back"])
async def test_postgres_budget_policy_limit_update_uses_committed_status(
    pause_commits: bool,
) -> None:
    company_id = "cmp_budget_policy_stale_owner"
    actor = "human:finance"
    async with _postgres_schema_factory("test_budget_policy_stale_owner") as factory:
        async with factory() as first, factory() as second:
            store = SqlAlchemyControlPlaneBudgetStore(first)
            policy = await create_budget_policy_with_audit(
                store,
                BudgetPolicy(
                    company_id=company_id,
                    scope=BudgetScope.COMPANY,
                    period=BudgetPeriod.DAILY,
                    limit_usd=20,
                    status=BUDGET_POLICY_STATUS_ACTIVE,
                ),
                created_by=actor,
            )
            await first.commit()

            pinned = await second.scalar(
                select(BudgetPolicyTable).where(BudgetPolicyTable.budget_id == policy.budget_id)
            )
            assert pinned is not None
            assert pinned.status == BUDGET_POLICY_STATUS_ACTIVE

            await update_budget_policy_with_audit(
                SqlAlchemyControlPlaneBudgetStore(first),
                company_id=company_id,
                budget_id=policy.budget_id,
                status=BUDGET_POLICY_STATUS_PAUSED,
                actor_id=actor,
                changed_fields=["status"],
            )
            if pause_commits:
                await first.commit()
            else:
                await first.rollback()

            updated = await update_budget_policy_with_audit(
                SqlAlchemyControlPlaneBudgetStore(second),
                company_id=company_id,
                budget_id=policy.budget_id,
                limit_usd=35,
                actor_id=actor,
                changed_fields=["limit_usd"],
            )
            await second.commit()

        async with factory() as reader:
            durable = await SqlAlchemyControlPlaneBudgetStore(reader).get_budget_policy(
                policy.budget_id
            )

    expected_status = BUDGET_POLICY_STATUS_PAUSED if pause_commits else BUDGET_POLICY_STATUS_ACTIVE
    assert updated.status == expected_status
    assert updated.limit_usd == 35
    assert durable is not None
    assert durable.status == expected_status
    assert durable.limit_usd == 35


@pytest.mark.asyncio
async def test_budget_policy_use_cases_apply_active_conflict_vocabulary(
    db_session: AsyncSession,
) -> None:
    store = SqlAlchemyControlPlaneBudgetStore(db_session)
    active = await create_budget_policy_with_audit(
        store,
        BudgetPolicy(
            company_id="cmp_budget_policy_use_case",
            scope=BudgetScope.AGENT,
            scope_id="dev-agent",
            period=BudgetPeriod.DAILY,
            limit_usd=20,
            status=BUDGET_POLICY_STATUS_ACTIVE,
        ),
        created_by="human:finance",
    )
    paused = await create_budget_policy_with_audit(
        store,
        BudgetPolicy(
            company_id="cmp_budget_policy_use_case",
            scope=BudgetScope.AGENT,
            scope_id="dev-agent",
            period=BudgetPeriod.DAILY,
            limit_usd=30,
            status=BUDGET_POLICY_STATUS_PAUSED,
        ),
        created_by="human:finance",
    )

    with pytest.raises(ActiveBudgetPolicyConflictError) as exc:
        await update_budget_policy_with_audit(
            store,
            company_id="cmp_budget_policy_use_case",
            budget_id=paused.budget_id,
            status=BUDGET_POLICY_STATUS_ACTIVE,
            actor_id="human:finance",
            changed_fields=["status"],
        )

    assert str(exc.value) == active.budget_id

    audits = await SqlAlchemyControlPlaneAuditEventStore(db_session).list_audit_events(
        company_id="cmp_budget_policy_use_case",
        target_type="budget_policy",
    )
    created_details = [
        audit.detail
        for audit in audits
        if audit.action == EventTypes.BUDGET_POLICY_CREATED
    ]
    assert len(created_details) == 2
    assert {detail["domain_event"] for detail in created_details} == {
        "BudgetPolicyCreated"
    }
    assert {detail["status"] for detail in created_details} == {
        BUDGET_POLICY_STATUS_ACTIVE,
        BUDGET_POLICY_STATUS_PAUSED,
    }


@pytest.mark.asyncio
async def test_budget_policy_update_uses_budget_value_objects(
    db_session: AsyncSession,
) -> None:
    store = SqlAlchemyControlPlaneBudgetStore(db_session)
    policy = await create_budget_policy_with_audit(
        store,
        BudgetPolicy(
            company_id="cmp_budget_amount_use_case",
            scope=BudgetScope.COMPANY,
            period=BudgetPeriod.DAILY,
            limit_usd=20,
        ),
        created_by="human:finance",
    )

    with pytest.raises(ValueError, match="positive"):
        await update_budget_policy_with_audit(
            store,
            company_id="cmp_budget_amount_use_case",
            budget_id=policy.budget_id,
            limit_usd=0,
            actor_id="human:finance",
            changed_fields=["limit_usd"],
        )

    with pytest.raises(ValueError, match="within"):
        await update_budget_policy_with_audit(
            store,
            company_id="cmp_budget_amount_use_case",
            budget_id=policy.budget_id,
            warning_threshold=1.01,
            actor_id="human:finance",
            changed_fields=["warning_threshold"],
        )


@pytest.mark.asyncio
async def test_budget_policy_update_uses_aggregate_domain_event_audit(
    db_session: AsyncSession,
) -> None:
    store = SqlAlchemyControlPlaneBudgetStore(db_session)
    policy = await create_budget_policy_with_audit(
        store,
        BudgetPolicy(
            company_id="cmp_budget_event_use_case",
            scope=BudgetScope.COMPANY,
            period=BudgetPeriod.DAILY,
            limit_usd=20,
        ),
        created_by="human:finance",
    )

    await update_budget_policy_with_audit(
        store,
        company_id="cmp_budget_event_use_case",
        budget_id=policy.budget_id,
        limit_usd=30,
        status=BUDGET_POLICY_STATUS_PAUSED,
        actor_id="human:finance",
        changed_fields=["limit_usd", "status"],
    )

    audits = await SqlAlchemyControlPlaneAuditEventStore(db_session).list_audit_events(
        company_id="cmp_budget_event_use_case",
        target_type="budget_policy",
    )

    update_audit = next(
        audit for audit in audits if audit.action == EventTypes.BUDGET_POLICY_UPDATED
    )
    assert update_audit.detail["domain_event"] == "BudgetPolicyUpdated"
    assert update_audit.detail["from_status"] == BUDGET_POLICY_STATUS_ACTIVE
    assert update_audit.detail["to_status"] == BUDGET_POLICY_STATUS_PAUSED
    assert update_audit.detail["changed_fields"] == ["limit_usd", "status"]


@pytest.mark.asyncio
async def test_budget_policy_implicit_company_creation_rolls_back(db_session: AsyncSession) -> None:
    company_id = "cmp_budget_policy_rollback"
    policy = await create_budget_policy_with_audit(
        SqlAlchemyControlPlaneBudgetStore(db_session),
        BudgetPolicy(
            company_id=company_id,
            scope=BudgetScope.COMPANY,
            period=BudgetPeriod.DAILY,
            limit_usd=20,
        ),
        created_by="human:finance",
    )
    await db_session.rollback()

    assert await db_session.get(CompanyContextTable, company_id) is None
    assert await db_session.get(BudgetPolicyTable, policy.budget_id) is None
