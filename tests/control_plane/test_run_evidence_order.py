"""Check that evidence IDs match the full-record reads for one run."""

from datetime import UTC, datetime, timedelta
from random import Random

import pytest
from sqlalchemy import event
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
from shared.control_plane.run_evidence import create_run_evidence_artifact, hash_evidence
from shared.control_plane.runtime_plugin_store import SqlAlchemyControlPlaneRuntimePluginStore
from shared.control_plane.store_factory import ControlPlaneStores
from shared.control_plane.tables import (
    ApprovalRequestTable,
    ArtifactTable,
    AuditEventTable,
    BudgetUsageTable,
)
from shared.core.identifiers import CompanyId
from tests.control_plane.test_execution_governance import _postgres_schema_factory


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", [8, 41])
@pytest.mark.parametrize(
    "counts",
    [(0, 0, 0), (0, 2, 1), (100, 101, 2), (101, 103, 105)],
    ids=["empty", "sparse", "mixed", "cutoff"],
)
async def test_run_evidence_matches_full_rows(
    db_session: AsyncSession, counts: tuple[int, int, int], seed: int
) -> None:
    await _assert_run_evidence_matches_full_rows(db_session, counts, seed)


@pytest.mark.asyncio
async def test_postgres_run_evidence_matches_full_rows() -> None:
    async with _postgres_schema_factory("run_evidence_ids") as factory, factory() as session:
        await _assert_run_evidence_matches_full_rows(session, (101, 0, 103), seed=8)


async def _assert_run_evidence_matches_full_rows(
    session: AsyncSession, counts: tuple[int, int, int], seed: int
) -> None:
    stores = ControlPlaneStores(session)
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
    positions = list(range(max(counts)))
    Random(seed).shuffle(positions)
    rows = [
        (company_id, run_id, f"{i:03d}", tied_at + timedelta(seconds=i % 4), i) for i in positions
    ]
    outside_scope_at = tied_at + timedelta(seconds=5)
    rows.extend(
        [
            (company_id, other_run_id, "sibling", outside_scope_at, -1),
            (foreign_id, run_id, "foreign", outside_scope_at, -1),
            (company_id, None, "unlinked", outside_scope_at, -1),
        ]
    )
    for owner, linked_run_id, suffix, created_at, index in rows:
        fields = dict(company_id=owner, run_id=linked_run_id, created_at=created_at)
        if index < counts[0]:
            session.add(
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
                )
            )
        if index < counts[1]:
            session.add(
                BudgetUsageTable(
                    **fields,
                    usage_id=f"busg_{suffix}",
                    budget_id=budgets[owner].budget_id,
                    cost_usd=0.25,
                    model="fixture",
                )
            )
        if index < counts[2]:
            session.add(
                AuditEventTable(
                    **fields,
                    audit_event_id=f"aud_{suffix}",
                    action="run.completed",
                    target_type="run",
                    target_id=linked_run_id or "unlinked",
                )
            )

    scope = dict(company_id=company_id, run_id=run_id)
    operations = stores.agent_operations
    runtime_plugin = SqlAlchemyControlPlaneRuntimePluginStore(session)
    with session.no_autoflush:
        assert await operations.list_approvals(**scope) == []
        assert await operations.list_budget_usage(**scope) == []
        assert await operations.list_audit_events(**scope) == []

    reads = []
    before_artifact = True

    def record_reads(_conn, _cursor, statement, parameters, _context, _executemany):
        nonlocal before_artifact
        if statement.startswith("INSERT INTO") and ArtifactTable.__tablename__ in statement:
            before_artifact = False
        if before_artifact and statement.startswith("SELECT"):
            reads.append((statement, parameters))

    connection = (await session.connection()).sync_connection
    event.listen(connection, "before_cursor_execute", record_reads)
    try:
        limit = 100
        approvals = await stores.approvals.list_approvals(**scope, limit=limit)
        usage = await stores.budgets.list_budget_usage(**scope, limit=limit)
        events = await stores.audit_events.list_audit_events(**scope, limit=limit)
        assert not session.new
        stock_reads = reads.copy()
        assert len(stock_reads) == 3
        oracle = {
            "approvals": [row.approval_id for row in approvals],
            "budget_usage": [row.usage_id for row in usage],
            "audit_events": [row.audit_event_id for row in events],
        }
        expected = {}
        for field, prefix, count in zip(oracle, ("apr", "busg", "aud"), counts, strict=True):
            ordered = sorted(range(count), key=lambda index: (index % 4, index), reverse=True)
            expected[field] = [f"{prefix}_{index:03d}" for index in ordered[:limit]]
        assert oracle == expected

        for adapter in (operations, runtime_plugin):
            reads.clear()
            before_artifact = True
            savepoint = await session.begin_nested()
            try:
                artifact = await create_run_evidence_artifact(
                    adapter,
                    **scope,
                    agent_id="dev-agent",
                    actor_type="agent",
                    actor_id="dev-agent",
                    trigger="test",
                    trace_id=None,
                    goal_id=None,
                    work_item_id=None,
                    adapter_type="process",
                    status="succeeded",
                    input_event=None,
                    output_events=[],
                )
            finally:
                await savepoint.rollback()
            assert not before_artifact
            assert reads == stock_reads
            evidence = artifact.metadata["evidence"]
            assert {key: evidence[key] for key in expected} == expected
            assert artifact.content_hash == hash_evidence({**evidence, **oracle})
    finally:
        event.remove(connection, "before_cursor_execute", record_reads)
