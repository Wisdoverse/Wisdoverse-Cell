"""Tests for the order of evidence reads for a run."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from shared.control_plane.models import (
    AgentRun,
    AgentRunStatus,
    ApprovalCategory,
    BudgetPeriod,
    BudgetPolicy,
    BudgetScope,
    CompanyContext,
)
from shared.control_plane.store_factory import ControlPlaneStores
from shared.control_plane.tables import ApprovalRequestTable, AuditEventTable, BudgetUsageTable
from shared.core.identifiers import CompanyId


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True], ids=["forward", "reverse"])
@pytest.mark.parametrize("count", [2, 101], ids=["two-ties", "cutoff"])
async def test_run_evidence_order_before_limit(
    db_session: AsyncSession, count: int, reverse: bool
) -> None:
    stores = ControlPlaneStores(db_session)
    company_id = CompanyId("cmp_evidence")
    foreign_id = CompanyId("cmp_foreign")
    run_id = "run_evidence"
    other_run_id = "run_other"
    budgets = {}
    for owner in (company_id, foreign_id):
        await stores.companies.create_company(CompanyContext(company_id=owner, name=owner))
        budgets[owner] = await stores.budgets.create_budget_policy(
            BudgetPolicy(
                company_id=owner,
                scope=BudgetScope.COMPANY,
                period=BudgetPeriod.TOTAL,
                limit_usd=100,
            )
        )
    for identifier in (run_id, other_run_id):
        await stores.agent_runs.create_agent_run(
            AgentRun(
                run_id=identifier,
                company_id=company_id,
                agent_id="dev-agent",
                status=AgentRunStatus.SUCCEEDED,
            )
        )

    tied_at = datetime(2026, 1, 1, tzinfo=UTC)
    recent = tied_at + timedelta(seconds=1)
    suffixes = [f"{index:03d}" for index in range(count)]
    # At the cutoff, the lowest ID has the newest timestamp.
    newest = "000" if count == 101 else None
    rows = [
        (company_id, run_id, suffix, recent if suffix == newest else tied_at)
        for suffix in (reversed(suffixes) if reverse else suffixes)
    ]
    outside_scope_at = recent + timedelta(seconds=1)
    rows.append((company_id, other_run_id, "other", outside_scope_at))
    rows.append((foreign_id, run_id, "foreign", outside_scope_at))
    for owner, linked_run_id, suffix, created_at in rows:
        fields = dict(company_id=owner, run_id=linked_run_id, created_at=created_at)
        db_session.add_all(
            [
                ApprovalRequestTable(
                    **fields,
                    approval_id=f"apr_{suffix}",
                    category=ApprovalCategory.TECHNICAL.value,
                    requested_by="agent:dev-agent",
                    source_agent_id="dev-agent",
                    proposed_action="Apply change",
                    reason="Review change",
                    risk="Runtime behavior changes",
                    rollback_note="Revert change",
                    affected_resources=["runtime"],
                ),
                BudgetUsageTable(
                    **fields,
                    usage_id=f"busg_{suffix}",
                    budget_id=budgets[owner].budget_id,
                    cost_usd=0.25,
                    model="fixture",
                ),
                AuditEventTable(
                    **fields,
                    audit_event_id=f"aud_{suffix}",
                    action="run.completed",
                    target_type="run",
                    target_id=linked_run_id,
                ),
            ]
        )
    await db_session.flush()

    limit = 100
    scope = dict(company_id=company_id, run_id=run_id, limit=limit)
    evidence = stores.agent_operations
    approvals = await evidence.list_approvals(**scope)
    usage = await evidence.list_budget_usage(**scope)
    events = await evidence.list_audit_events(**scope)

    expected = list(reversed(suffixes)) if newest is None else [newest, *reversed(suffixes[1:])]
    expected = expected[:limit]
    assert {
        "approvals": [row.approval_id for row in approvals],
        "budget_usage": [row.usage_id for row in usage],
        "audit_events": [row.audit_event_id for row in events],
    } == {
        "approvals": [f"apr_{suffix}" for suffix in expected],
        "budget_usage": [f"busg_{suffix}" for suffix in expected],
        "audit_events": [f"aud_{suffix}" for suffix in expected],
    }
