"""Tests for the Control Plane event outbox store."""

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from shared.control_plane.agent_run_store import SqlAlchemyControlPlaneAgentRunStore
from shared.control_plane.audit_event_store import SqlAlchemyControlPlaneAuditEventStore
from shared.control_plane.budget_guard import BudgetGuard
from shared.control_plane.budget_guard_store import SqlAlchemyControlPlaneBudgetGuardStore
from shared.control_plane.budget_store import SqlAlchemyControlPlaneBudgetStore
from shared.control_plane.budget_use_cases import (
    create_budget_policy_with_audit,
    update_budget_policy_with_audit,
)
from shared.control_plane.company_store import SqlAlchemyControlPlaneCompanyStore
from shared.control_plane.domain.company_context import CompanyContextCreated
from shared.control_plane.domain_event_audit import (
    DomainEventAuditContext,
    append_control_plane_domain_event_audits,
)
from shared.control_plane.event_outbox_store import SqlAlchemyControlPlaneEventOutboxStore
from shared.control_plane.models import (
    AgentRun,
    BudgetPeriod,
    BudgetPolicy,
    BudgetScope,
    BudgetUsage,
    CompanyContext,
)
from shared.schemas.event import EventTypes, event_from_outbox_row
from shared.schemas.event_payloads import (
    BudgetPolicyEventPayload,
    BudgetUsageRecordedPayload,
    validate_event_payload,
)

_PRIVATE_NOTE = "private-budget-note-value"


@pytest.mark.asyncio
async def test_domain_event_audit_is_staged_in_control_plane_outbox(
    db_session: AsyncSession,
) -> None:
    companies = SqlAlchemyControlPlaneCompanyStore(db_session)
    audit_store = SqlAlchemyControlPlaneAuditEventStore(db_session)
    outbox_store = SqlAlchemyControlPlaneEventOutboxStore(db_session)
    company = await companies.create_company(CompanyContext(name="Wisdoverse Cell"))

    appended = await append_control_plane_domain_event_audits(
        audit_store,
        [
            CompanyContextCreated(
                company_id=company.company_id,
                name_length=len(company.name),
                mission_length=len(company.mission),
                metadata_keys=("source",),
            )
        ],
        DomainEventAuditContext(
            actor_type="system",
            actor_id="control-plane",
            trace_id="trace_control_plane_outbox",
        ),
    )

    pending = await outbox_store.list_pending(limit=10)

    assert len(appended) == 1
    assert len(pending) == 1
    row = pending[0]
    assert row.event_type == EventTypes.COMPANY_CREATED
    assert row.source_agent == "control-plane"
    assert row.status == "pending"
    assert row.trace_id == "trace_control_plane_outbox"
    assert row.correlation_id == appended[0].audit_event_id
    assert row.payload["audit_event_id"] == appended[0].audit_event_id
    assert row.payload["domain_event"] == "CompanyContextCreated"
    assert row.payload["company_id"] == company.company_id
    assert row.payload["detail"]["metadata_keys"] == ["source"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event_type", "domain_event", "payload_model"),
    [
        (EventTypes.BUDGET_POLICY_CREATED, "BudgetPolicyCreated", BudgetPolicyEventPayload),
        (EventTypes.BUDGET_POLICY_UPDATED, "BudgetPolicyUpdated", BudgetPolicyEventPayload),
        (EventTypes.BUDGET_USAGE_RECORDED, "BudgetUsageRecorded", BudgetUsageRecordedPayload),
    ],
    ids=["create", "update", "usage"],
)
async def test_budget_domain_events_stage_v1_receipts(
    db_session: AsyncSession,
    event_type: str,
    domain_event: str,
    payload_model: type[BudgetPolicyEventPayload] | type[BudgetUsageRecordedPayload],
) -> None:
    company_id = "cmp_budget_outbox"
    store = SqlAlchemyControlPlaneBudgetStore(db_session)
    original = await create_budget_policy_with_audit(
        store,
        BudgetPolicy(
            company_id=company_id, scope=BudgetScope.AGENT, scope_id="dev-agent",
            period=BudgetPeriod.MONTHLY, limit_usd=12.5, warning_threshold=0.65,
            model_allowlist=["model-a", "model-b"], metadata={"internal": {"note": _PRIVATE_NOTE}},
        ),
        created_by="human:finance",
    )
    trace_id = "tr_budget_outbox_usage"
    run = await SqlAlchemyControlPlaneAgentRunStore(db_session).create_agent_run(
        AgentRun(company_id=company_id, agent_id="dev-agent", trace_id=trace_id),
    )
    usage = await BudgetGuard(SqlAlchemyControlPlaneBudgetGuardStore(db_session)).record_usage(
        company_id=company_id, budget_id=original.budget_id, cost_usd=0.42, model="model-a",
        input_tokens=17, output_tokens=4, run_id=run.run_id, trace_id=trace_id,
    )
    metadata_only = await update_budget_policy_with_audit(
        store, company_id=company_id, budget_id=original.budget_id, actor_id="human:finance",
        metadata={"internal": [_PRIVATE_NOTE]}, changed_fields=["metadata"],
    )
    changes = ("limit_usd", "model_allowlist", "status", "warning_threshold")
    paused = await update_budget_policy_with_audit(
        store, company_id=company_id, budget_id=original.budget_id, actor_id="human:finance",
        limit_usd=24.75, warning_threshold=0.9, status="paused", model_allowlist=[],
        changed_fields=list(changes),
    )
    receipt_history: dict[str, dict[tuple[str, ...], BudgetPolicy | BudgetUsage]] = {
        EventTypes.BUDGET_POLICY_CREATED: {(): original},
        EventTypes.BUDGET_POLICY_UPDATED: {("metadata",): metadata_only, changes: paused},
        EventTypes.BUDGET_USAGE_RECORDED: {(): usage},
    }
    expected_receipts = receipt_history[event_type]
    audits = await SqlAlchemyControlPlaneAuditEventStore(db_session).list_audit_events(
        company_id=company_id,
    )
    audit_by_id = {audit.audit_event_id: audit for audit in audits if audit.action == event_type}
    pending = await SqlAlchemyControlPlaneEventOutboxStore(db_session).list_pending()
    rows = [row for row in pending if row.event_type == event_type]
    assert len(rows) == len(audit_by_id) == len(expected_receipts)

    for row in rows:
        event = event_from_outbox_row(row)
        payload = event.payload
        assert isinstance(validate_event_payload(event_type, payload), payload_model)
        assert event.schema_version == "1.0" and event.source_agent == "control-plane"
        assert row.attempts == event.metadata.retry_count == 0
        audit = audit_by_id.pop(payload["audit_event_id"])
        assert event.metadata.correlation_id == audit.audit_event_id
        for key in ("company_id", "target_id", "target_type", "actor_id", "actor_type"):
            assert payload[key] == getattr(audit, key)
        detail = payload["detail"]
        assert payload["domain_event"] == detail["domain_event"] == domain_event
        assert audit.detail["domain_event"] == domain_event
        assert _PRIVATE_NOTE not in event.model_dump_json()

        record = expected_receipts.pop(tuple(detail.get("changed_fields", ())))
        common_fields = {"company_id", "budget_id"}
        if event_type == EventTypes.BUDGET_USAGE_RECORDED:
            fields = common_fields | {
                "usage_id", "trace_id", "run_id", "cost_usd", "model", "input_tokens", "output_tokens",
            }
            assert payload["target_id"] == usage.usage_id
            assert payload["trace_id"] == event.metadata.trace_id == audit.trace_id == trace_id
            assert payload["run_id"] == audit.run_id == run.run_id
        else:
            fields = common_fields | {
                "scope", "scope_id", "period", "limit_usd", "warning_threshold", "status", "model_allowlist",
            }
            assert payload["target_id"] == original.budget_id
        expected = record.model_dump(mode="json", include=fields)
        assert {key: payload[key] for key in fields} == expected

        nested_fields = fields
        if event_type == EventTypes.BUDGET_POLICY_UPDATED:
            nested_fields = fields.difference(changes)
            assert detail["changed_fields"] == audit.detail["changed_fields"]
            assert detail["from_status"] == original.status
            assert detail["to_status"] == expected["status"]
        assert {key: detail[key] for key in nested_fields} == {
            key: expected[key] for key in nested_fields
        }
