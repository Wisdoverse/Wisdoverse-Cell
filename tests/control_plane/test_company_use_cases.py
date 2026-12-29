"""Tests for control-plane company application use cases."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from shared.control_plane.agent_prompt_config import ensure_prompt_config_company
from shared.control_plane.company_ports import ControlPlaneCompanyStore
from shared.control_plane.company_use_cases import (
    CompanyAlreadyExistsError,
    create_company_with_audit,
    update_company_with_audit,
)
from shared.control_plane.domain.company_context import InvalidCompanyContextError
from shared.control_plane.evolution_proposal_use_cases import ensure_evolution_proposal_company
from shared.control_plane.goal_use_cases import create_goal_with_audit
from shared.control_plane.models import CompanyContext, Goal, WorkItem
from shared.control_plane.store_factory import ControlPlaneStores
from shared.control_plane.work_item_use_cases import create_work_item_with_audit
from shared.schemas.event import EventTypes
from tests.control_plane.test_execution_governance import (
    _postgres_schema_factory,
    _wait_for_transaction_lock,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("setup", [ensure_prompt_config_company, ensure_evolution_proposal_company])
@pytest.mark.parametrize("existing", [False, True])
async def test_default_company_setup_preserves_existing_company(setup, existing: bool) -> None:
    store = AsyncMock(spec=ControlPlaneCompanyStore)
    company_id = "cmp_default_test"
    company = CompanyContext(company_id=company_id, name="Existing", mission="Custom")
    store.get_company.return_value = company if existing else None

    await setup(store, company_id=company_id)

    store.get_company.assert_awaited_once_with(company_id)
    store.create_company.assert_not_awaited()
    if existing:
        store.insert_default_company_if_absent.assert_not_awaited()
        assert (company.name, company.mission) == ("Existing", "Custom")
    else:
        store.insert_default_company_if_absent.assert_awaited_once()
        created = store.insert_default_company_if_absent.await_args.args[0]
        assert created.company_id == company_id
        assert created.name == "Wisdoverse Cell"
        assert created.mission == "AI-native company operations"


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["get_company", "insert_default_company_if_absent"])
async def test_default_company_setup_propagates_failures_once(operation: str) -> None:
    store = AsyncMock(spec=ControlPlaneCompanyStore)
    store.get_company.return_value = None
    error = RuntimeError(operation)
    getattr(store, operation).side_effect = error

    with pytest.raises(RuntimeError) as raised:
        await ensure_prompt_config_company(store, "cmp_default_test")

    assert raised.value is error
    store.get_company.assert_awaited_once_with("cmp_default_test")
    store.create_company.assert_not_awaited()
    if operation == "insert_default_company_if_absent":
        store.insert_default_company_if_absent.assert_awaited_once()
    else:
        store.insert_default_company_if_absent.assert_not_awaited()


@pytest.mark.asyncio
async def test_company_create_uses_aggregate_policy_and_audit(
    db_session: AsyncSession,
) -> None:
    stores = ControlPlaneStores(db_session)

    company = await create_company_with_audit(
        stores.companies,
        company_id="cmp_company_domain",
        name="  Wisdoverse Cell  ",
        mission="  Operate with agents  ",
        metadata={"stage": "domain"},
        created_by="human:operator",
    )
    audits = await stores.audit_events.list_audit_events(
        company_id=company.company_id,
        target_type="company",
    )

    assert company.name == "Wisdoverse Cell"
    assert company.mission == "Operate with agents"
    assert company.metadata == {"stage": "domain"}
    assert len(audits) == 1
    assert audits[0].action == EventTypes.COMPANY_CREATED
    assert audits[0].actor_id == "human:operator"
    assert audits[0].detail["domain_event"] == "CompanyContextCreated"
    assert audits[0].detail["metadata_keys"] == ["stage"]
    assert "Wisdoverse Cell" not in str(audits[0].detail)


@pytest.mark.asyncio
async def test_company_update_uses_aggregate_policy_and_audit(
    db_session: AsyncSession,
) -> None:
    stores = ControlPlaneStores(db_session)
    company = await create_company_with_audit(
        stores.companies,
        company_id="cmp_company_update_domain",
        name="Wisdoverse Cell",
        mission="Operate with agents",
        metadata={},
        created_by="human:operator",
    )

    updated = await update_company_with_audit(
        stores.companies,
        company_id=company.company_id,
        name="  Wisdoverse Cell Public  ",
        mission=None,
        metadata={"stage": "public"},
        actor_id="human:operator",
    )
    audits = await stores.audit_events.list_audit_events(
        company_id=company.company_id,
        target_type="company",
    )

    assert updated.name == "Wisdoverse Cell Public"
    assert updated.mission == "Operate with agents"
    assert updated.metadata == {"stage": "public"}
    assert audits[0].action == EventTypes.COMPANY_UPDATED
    assert audits[0].detail["domain_event"] == "CompanyContextUpdated"
    assert audits[0].detail["name_changed"] is True
    assert audits[0].detail["mission_changed"] is False
    assert audits[0].detail["metadata_changed"] is True
    assert "Wisdoverse Cell Public" not in str(audits[0].detail)


@pytest.mark.asyncio
async def test_company_create_rejects_missing_name(db_session: AsyncSession) -> None:
    stores = ControlPlaneStores(db_session)

    with pytest.raises(InvalidCompanyContextError, match="name_required"):
        await create_company_with_audit(
            stores.companies,
            company_id="cmp_company_missing_name",
            name=" ",
            mission="",
            metadata={},
            created_by="human:operator",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first_explicit", "second_explicit"),
    [
        pytest.param(False, False, id="implicit"),
        pytest.param(True, False, id="explicit"),
        pytest.param(False, True, id="implicit-explicit"),
        pytest.param(True, True, id="explicit-explicit"),
    ],
)
@pytest.mark.parametrize("first_commits", [True, False], ids=["commit", "rollback"])
async def test_postgres_concurrent_default_company_first_use(
    first_explicit: bool, second_explicit: bool, first_commits: bool,
) -> None:
    company_id = "cmp_concurrent_first_use"
    goal = Goal(company_id=company_id, title="First goal")
    work = WorkItem(company_id=company_id, title="Independent work item")
    first_actor = "human:first"
    second_actor = "human:second"
    first_details = ("Custom Company", "Custom mission", {"stage": "pilot"})
    second_details = ("Second Company", "Second company mission", {"region": "test"})
    default_details = ("Wisdoverse Cell", "AI-native company operations", {})
    second_conflicts = second_explicit and first_commits
    expected_audits = {}

    async with _postgres_schema_factory("test_company_first_use") as factory:
        async with factory() as first, factory() as second:
            first_stores = ControlPlaneStores(first)
            second_stores = ControlPlaneStores(second)
            first_pid = await first.scalar(text("SELECT pg_backend_pid()"))
            second_pid = await second.scalar(text("SELECT pg_backend_pid()"))
            assert first_pid != second_pid
            if first_explicit:
                name, mission, metadata = first_details
                await create_company_with_audit(
                    first_stores.companies,
                    company_id=company_id,
                    name=name,
                    mission=mission,
                    metadata=metadata,
                    created_by=first_actor,
                )
                first_target = (EventTypes.COMPANY_CREATED, "company", company_id)
            else:
                await create_goal_with_audit(first_stores.goals, goal, created_by=first_actor)
                first_target = (EventTypes.GOAL_CREATED, "goal", goal.goal_id)
            (first_audit,) = await first_stores.audit_events.list_audit_events(company_id=company_id)
            if first_commits:
                expected_audits[first_audit.audit_event_id] = (*first_target, "user", first_actor, None)

            if second_explicit:
                name, mission, metadata = second_details
                second_create = create_company_with_audit(
                    second_stores.companies,
                    company_id=company_id,
                    name=name,
                    mission=mission,
                    metadata=metadata,
                    created_by=second_actor,
                )
                second_target = (EventTypes.COMPANY_CREATED, "company", company_id)
            else:
                second_create = create_work_item_with_audit(
                    second_stores.work_items, work, created_by=second_actor,
                )
                second_target = (EventTypes.WORK_ITEM_CREATED, "work_item", work.work_item_id)
            pending = asyncio.create_task(second_create)
            try:
                await _wait_for_transaction_lock(first, first_pid, second_pid)
                if first_commits:
                    await first.commit()
                else:
                    await first.rollback()
                if second_conflicts:
                    with pytest.raises(CompanyAlreadyExistsError) as raised:
                        await asyncio.wait_for(pending, timeout=10)
                    assert type(raised.value) is CompanyAlreadyExistsError
                    assert raised.value.args == (company_id,)
                    await second.rollback()
                else:
                    await asyncio.wait_for(pending, timeout=10)
                    (second_audit,) = await second_stores.audit_events.list_audit_events(
                        company_id=company_id, target_id=second_target[2],
                    )
                    expected_audits[second_audit.audit_event_id] = (
                        *second_target, "user", second_actor, None if second_explicit else work.work_item_id,
                    )
                    await second.commit()
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)

        async with factory() as fresh:
            stores = ControlPlaneStores(fresh)
            (company,) = await stores.companies.list_companies()
            assert company.company_id == company_id
            expected_details = default_details
            if first_explicit and first_commits:
                expected_details = first_details
            elif second_explicit and not first_commits:
                expected_details = second_details
            assert (company.name, company.mission, company.metadata) == expected_details
            expected_goals = [goal] if first_commits and not first_explicit else []
            assert await stores.goals.list_goals(company_id=company_id) == expected_goals
            expected_work = [] if second_explicit else [work]
            assert await stores.work_items.list_work_items(company_id=company_id) == expected_work

            audits = await stores.audit_events.list_audit_events(company_id=company_id)
            assert {
                audit.audit_event_id: (
                    audit.action, audit.target_type, audit.target_id,
                    audit.actor_type, audit.actor_id, audit.work_item_id,
                )
                for audit in audits
            } == expected_audits
            for audit in audits:
                if audit.action == EventTypes.COMPANY_CREATED:
                    name, mission, metadata = expected_details
                    assert audit.detail["name_length"] == len(name)
                    assert audit.detail["mission_length"] == len(mission)
                    assert audit.detail["metadata_keys"] == sorted(metadata)
