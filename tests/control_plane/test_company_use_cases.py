"""Tests for control-plane company application use cases."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from shared.control_plane.agent_prompt_config import ensure_prompt_config_company
from shared.control_plane.company_ports import ControlPlaneCompanyStore
from shared.control_plane.company_use_cases import (
    create_company_with_audit,
    update_company_with_audit,
)
from shared.control_plane.domain.company_context import InvalidCompanyContextError
from shared.control_plane.evolution_proposal_use_cases import ensure_evolution_proposal_company
from shared.control_plane.models import CompanyContext
from shared.control_plane.store_factory import ControlPlaneStores
from shared.schemas.event import EventTypes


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
    if existing:
        store.create_company.assert_not_awaited()
        assert (company.name, company.mission) == ("Existing", "Custom")
    else:
        store.create_company.assert_awaited_once()
        created = store.create_company.await_args.args[0]
        assert created.company_id == company_id
        assert created.name == "Wisdoverse Cell"
        assert created.mission == "AI-native company operations"


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["get_company", "create_company"])
async def test_default_company_setup_propagates_failures_once(operation: str) -> None:
    store = AsyncMock(spec=ControlPlaneCompanyStore)
    store.get_company.return_value = None
    error = RuntimeError(operation)
    getattr(store, operation).side_effect = error

    with pytest.raises(RuntimeError) as raised:
        await ensure_prompt_config_company(store, "cmp_default_test")

    assert raised.value is error
    store.get_company.assert_awaited_once_with("cmp_default_test")
    if operation == "create_company":
        store.create_company.assert_awaited_once()
    else:
        store.create_company.assert_not_awaited()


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
