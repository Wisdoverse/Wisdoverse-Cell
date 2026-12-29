"""Tests for the dedicated control-plane company store."""

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from shared.control_plane.audit_event_store import SqlAlchemyControlPlaneAuditEventStore
from shared.control_plane.company_store import SqlAlchemyControlPlaneCompanyStore
from shared.control_plane.company_use_cases import create_company_with_audit, ensure_default_company
from shared.control_plane.models import AuditEvent, CompanyContext
from shared.control_plane.store_factory import ControlPlaneStores
from shared.schemas.event import EventTypes


@pytest.mark.asyncio
async def test_company_store_owns_company_queries(db_session: AsyncSession) -> None:
    store = SqlAlchemyControlPlaneCompanyStore(db_session)

    company = await store.create_company(
        CompanyContext(
            company_id="cmp_company_store",
            name="Wisdoverse Cell",
            mission="Operate with agents",
            metadata={"stage": "store"},
        )
    )
    rows = await store.list_companies(search="wisdoverse")
    updated = await store.update_company_context(
        company.company_id,
        name="Wisdoverse Cell Public",
        metadata={"stage": "store", "status": "public"},
    )

    assert rows[0].company_id == "cmp_company_store"
    assert updated is not None
    assert updated.name == "Wisdoverse Cell Public"
    assert updated.metadata == {"stage": "store", "status": "public"}
    assert not hasattr(updated, "metadata_json")


@pytest.mark.asyncio
async def test_company_store_records_audit_events(db_session: AsyncSession) -> None:
    store = SqlAlchemyControlPlaneCompanyStore(db_session)
    audits = SqlAlchemyControlPlaneAuditEventStore(db_session)

    await store.create_company(
        CompanyContext(company_id="cmp_company_store", name="Wisdoverse Cell")
    )
    event = await store.append_audit_event(
        AuditEvent(
            company_id="cmp_company_store",
            action=EventTypes.COMPANY_UPDATED,
            target_type="company",
            target_id="cmp_company_store",
            actor_type="user",
            actor_id="test",
            idempotency_key="cmp_company_store:updated",
            detail={"source": "company-store"},
        )
    )
    duplicate = await store.append_audit_event(
        AuditEvent(
            company_id="cmp_company_store",
            action=EventTypes.COMPANY_UPDATED,
            target_type="company",
            target_id="cmp_company_store",
            actor_type="user",
            actor_id="test",
            idempotency_key="cmp_company_store:updated",
            detail={"source": "duplicate"},
        )
    )
    rows = await audits.list_audit_events(company_id="cmp_company_store")

    assert event.company_id == "cmp_company_store"
    assert duplicate.audit_event_id == event.audit_event_id
    assert len(rows) == 1
    assert rows[0].detail["source"] == "company-store"


@pytest.mark.asyncio
async def test_default_company_setup_is_rolled_back_by_caller(
    db_session: AsyncSession,
) -> None:
    store = SqlAlchemyControlPlaneCompanyStore(db_session)

    await ensure_default_company(store, "cmp_default_rollback")
    assert await store.get_company("cmp_default_rollback") is not None

    await db_session.rollback()

    assert await store.get_company("cmp_default_rollback") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("audited", [False, True], ids=["default", "audited"])
async def test_company_setup_propagates_other_unique_constraint(
    db_session: AsyncSession, audited: bool,
) -> None:
    store = SqlAlchemyControlPlaneCompanyStore(db_session)
    await db_session.execute(
        text(
            "CREATE UNIQUE INDEX uq_test_control_plane_company_name "
            "ON control_plane_companies (name)"
        )
    )
    existing = await store.create_company(
        CompanyContext(company_id="cmp_default_name_collision", name="Wisdoverse Cell")
    )
    await db_session.commit()

    with pytest.raises(IntegrityError):
        if audited:
            await create_company_with_audit(
                store,
                company_id="cmp_default_name_collision_other",
                name=existing.name,
                mission="",
                metadata={},
                created_by="human:operator",
            )
        else:
            await ensure_default_company(store, "cmp_default_name_collision_other")

    await db_session.rollback()
    stored = await store.get_company(existing.company_id)
    assert stored is not None
    assert stored.name == "Wisdoverse Cell"


@pytest.mark.asyncio
async def test_default_company_padded_id_collision_keeps_existing_company(
    db_session: AsyncSession,
) -> None:
    store = SqlAlchemyControlPlaneCompanyStore(db_session)
    existing = await store.create_company(
        CompanyContext(
            company_id="cmp_default_padded_id",
            name="Existing company",
            mission="Keep this record",
        )
    )
    await db_session.commit()

    with pytest.raises(IntegrityError):
        await ensure_default_company(store, " cmp_default_padded_id ")

    await db_session.rollback()
    stored = await store.get_company(existing.company_id)
    assert stored is not None
    assert stored.name == existing.name
    assert stored.mission == existing.mission


@pytest.mark.parametrize(
    "store_name",
    (
        "agent_registry",
        "artifacts",
        "decisions",
        "evolution_proposals",
        "goals",
        "prompt_configs",
        "work_items",
    ),
)
@pytest.mark.asyncio
async def test_company_setup_adapters_preserve_identity_and_caller_rollback(
    db_session: AsyncSession, store_name: str
) -> None:
    stores = ControlPlaneStores(db_session)
    store = getattr(stores, store_name)
    default_id = f"cmp_{store_name}_default"
    explicit_id = f"cmp_{store_name}_explicit"

    await store.insert_default_company_if_absent(
        CompanyContext(company_id=default_id, name="Original default")
    )
    await store.insert_default_company_if_absent(
        CompanyContext(company_id=default_id, name="Replacement default")
    )
    assert (await store.get_company(default_id)).name == "Original default"

    explicit = await store.create_company(
        CompanyContext(company_id=explicit_id, name="Explicit company")
    )
    assert (await store.get_company(explicit_id)).name == explicit.name

    event = AuditEvent(
        company_id=explicit_id,
        action=EventTypes.COMPANY_UPDATED,
        target_type="company",
        target_id=explicit_id,
        actor_type="user",
        actor_id="test",
        idempotency_key=f"{explicit_id}:updated",
        detail={"source": "adapter"},
    )
    first = await store.append_audit_event(event)
    duplicate = await store.append_audit_event(
        event.model_copy(update={"audit_event_id": "audit_replay", "detail": {"source": "retry"}})
    )
    assert duplicate.audit_event_id == first.audit_event_id
    assert duplicate.detail == first.detail == {"source": "adapter"}
    assert await stores.audit_events.list_audit_events(company_id=explicit_id) == [duplicate]
    assert not hasattr(store, "list_companies")
    assert not hasattr(store, "update_company_context")

    await db_session.rollback()

    assert await store.get_company(default_id) is None
    assert await store.get_company(explicit_id) is None
    assert await stores.audit_events.list_audit_events(company_id=explicit_id) == []
