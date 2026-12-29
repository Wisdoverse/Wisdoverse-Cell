"""Tests for the control-plane audit event store."""

import pytest
from sqlalchemy import event as sql_event
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from shared.control_plane.audit_event_store import SqlAlchemyControlPlaneAuditEventStore
from shared.control_plane.company_store import SqlAlchemyControlPlaneCompanyStore
from shared.control_plane.domain.budget_usage import BudgetUsageRecorded
from shared.control_plane.domain_event_audit import (
    DomainEventAuditContext,
    audit_event_from_domain_event,
)
from shared.control_plane.event_outbox_store import SqlAlchemyControlPlaneEventOutboxStore
from shared.control_plane.models import AgentRunStatus, AuditEvent, CompanyContext
from shared.control_plane.tables import AuditEventTable, ControlPlaneEventOutboxTable
from tests.control_plane.test_execution_governance import _postgres_schema_factory


@pytest.mark.asyncio
async def test_audit_events_are_idempotent_and_queryable(
    db_session: AsyncSession,
):
    companies = SqlAlchemyControlPlaneCompanyStore(db_session)
    store = SqlAlchemyControlPlaneAuditEventStore(db_session)
    company = await companies.create_company(CompanyContext(name="Wisdoverse Cell"))
    event = AuditEvent(
        company_id=company.company_id,
        action="agent_role.created",
        target_type="agent_role",
        target_id="cto",
        trace_id="trace_audit_store",
        run_id="run_audit_store",
        idempotency_key="audit-store:cto",
        detail={"source": "test"},
    )

    first = await store.append_audit_event(event)
    second = await store.append_audit_event(event)
    rows = await store.list_audit_events(
        company_id=company.company_id,
        trace_id="trace_audit_store",
        run_id="run_audit_store",
        target_type="agent_role",
        target_id="cto",
    )

    assert first.audit_event_id == second.audit_event_id
    assert [row.audit_event_id for row in rows] == [first.audit_event_id]


@pytest.mark.asyncio
async def test_audit_event_store_normalizes_through_domain_aggregate(
    db_session: AsyncSession,
):
    companies = SqlAlchemyControlPlaneCompanyStore(db_session)
    store = SqlAlchemyControlPlaneAuditEventStore(db_session)
    company = await companies.create_company(CompanyContext(name="Wisdoverse Cell"))

    created = await store.append_audit_event(
        AuditEvent(
            company_id=f" {company.company_id} ",
            action=" budget_usage.recorded ",
            target_type=" budget_usage ",
            target_id=" usage_test ",
            actor_type=" ",
            actor_id=" system:budget ",
            idempotency_key=" ",
            detail={
                "status": AgentRunStatus.SUCCEEDED,
                "metadata_keys": ("model", "cost"),
                "nested": {"from_status": AgentRunStatus.RUNNING},
            },
        )
    )

    assert created.company_id == company.company_id
    assert created.action == "budget_usage.recorded"
    assert created.target_type == "budget_usage"
    assert created.target_id == "usage_test"
    assert created.actor_type == "system"
    assert created.actor_id == "system:budget"
    assert created.idempotency_key is None
    assert created.detail == {
        "status": "succeeded",
        "metadata_keys": ["model", "cost"],
        "nested": {"from_status": "running"},
    }


def _usage_audit(company_id: str) -> AuditEvent:
    usage = BudgetUsageRecorded(
        company_id=company_id, usage_id="usage", budget_id="budget", model="model",
        cost_usd=0.25, input_tokens=3, output_tokens=5, run_id=None, trace_id=None, metadata_keys=(),
    )
    return audit_event_from_domain_event(usage, DomainEventAuditContext()).model_copy(
        update={"idempotency_key": "usage-recorded"}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["target_id", "target_type", "action"])
async def test_invalid_budget_receipt_leaves_the_audit_retryable(
    db_session: AsyncSession, field: str
) -> None:
    company = await SqlAlchemyControlPlaneCompanyStore(db_session).create_company(
        CompanyContext(name="Usage")
    )
    store = SqlAlchemyControlPlaneAuditEventStore(db_session)
    outbox = SqlAlchemyControlPlaneEventOutboxStore(db_session)
    audit = _usage_audit(company.company_id)
    with pytest.raises(ValueError, match="budget domain event does not match"):
        await store.append_audit_event(audit.model_copy(update={field: "unrelated"}))

    # A caller may catch the validation error and commit unrelated changes.
    await db_session.commit()
    assert await store.list_audit_events(company_id=company.company_id) == []
    assert await outbox.list_pending() == []
    for _ in range(2):
        receipt = await store.append_audit_event(audit)
        assert receipt.target_id == audit.target_id
    await db_session.commit()
    pending, = await outbox.list_pending()
    assert pending.correlation_id == audit.audit_event_id
    assert pending.payload["usage_id"] == audit.target_id


@pytest.mark.asyncio
async def test_domain_audit_and_receipt_flush_together_then_roll_back(
    db_session: AsyncSession,
) -> None:
    company = await SqlAlchemyControlPlaneCompanyStore(db_session).create_company(
        CompanyContext(name="Rollback")
    )
    await db_session.commit()
    store = SqlAlchemyControlPlaneAuditEventStore(db_session)
    flushes = []

    @sql_event.listens_for(db_session.sync_session, "before_flush")
    def record(session, context, instances):
        flushes.append({type(row) for row in session.new})

    with db_session.no_autoflush:
        await store.append_audit_event(_usage_audit(company.company_id))
    assert flushes == [{AuditEventTable, ControlPlaneEventOutboxTable}]
    await db_session.rollback()
    assert await store.list_audit_events(company_id=company.company_id) == []
    assert await SqlAlchemyControlPlaneEventOutboxStore(db_session).list_pending() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "table_name",
    [
        pytest.param(AuditEventTable.__tablename__, id="audit-insert"),
        pytest.param(ControlPlaneEventOutboxTable.__tablename__, id="outbox-insert"),
    ],
)
async def test_postgres_audit_and_receipt_retry_after_insert_failure(table_name: str) -> None:
    async with _postgres_schema_factory("audit_insert_failure") as factory, factory() as caller:
        company = await SqlAlchemyControlPlaneCompanyStore(caller).create_company(
            CompanyContext(name="Usage rollback")
        )
        await caller.commit()
        audit = _usage_audit(company.company_id)
        store = SqlAlchemyControlPlaneAuditEventStore(caller)
        schema = caller.get_bind().get_execution_options()["schema_translate_map"][None]
        await caller.execute(
            text(
                f'ALTER TABLE "{schema}"."{table_name}" '
                "ADD CONSTRAINT reject_audit_pair_insert CHECK (false)"
            )
        )
        with pytest.raises(IntegrityError, match="reject_audit_pair_insert") as failure:
            await store.append_audit_event(audit)
        assert failure.value.orig.sqlstate == "23514"
        assert caller.in_transaction()
        await caller.rollback()

        async with factory() as reader:
            audits = SqlAlchemyControlPlaneAuditEventStore(reader)
            assert await audits.list_audit_events(company_id=company.company_id) == []
            assert await SqlAlchemyControlPlaneEventOutboxStore(reader).list_pending() == []

        first = await store.append_audit_event(audit)
        await caller.commit()
        assert first == AuditEvent.model_validate(audit.model_dump())
        receipts = select(ControlPlaneEventOutboxTable.__table__)
        async with factory() as reader:
            before_replay = (await reader.execute(receipts)).mappings().one()

        async with factory.begin() as replay:
            replayed = await SqlAlchemyControlPlaneAuditEventStore(replay).append_audit_event(audit)
            assert replayed == first

        async with factory() as reader:
            audits = SqlAlchemyControlPlaneAuditEventStore(reader)
            assert await audits.list_audit_events(company_id=company.company_id) == [first]
            receipt = (await reader.execute(receipts)).mappings().one()

        usage = {
            "company_id": company.company_id,
            "budget_id": "budget",
            "domain_event": "BudgetUsageRecorded",
            "usage_id": "usage",
            "model": "model",
            "cost_usd": 0.25,
            "input_tokens": 3,
            "output_tokens": 5,
            "trace_id": None,
        }
        assert receipt == before_replay
        assert receipt.correlation_id == first.audit_event_id
        assert receipt.event_type == "budget.usage-recorded"
        assert receipt.status == "pending"
        assert receipt.payload == {
            **usage,
            "audit_event_id": first.audit_event_id,
            "target_type": "budget_usage",
            "target_id": "usage",
            "actor_type": "system",
            "actor_id": "",
            "detail": {**usage, "run_id": None},
        }
