"""Check that evidence IDs match the full-record reads for one run."""

from datetime import UTC, datetime, timedelta
from random import Random

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from shared.control_plane.budget_guard import BudgetGuard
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
from shared.control_plane.run_evidence_ports import RunEvidenceIds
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
@pytest.mark.parametrize(
    "counts", [(0, 0, 0), (101, 0, 103), (101, 103, 105)], ids=["empty", "sparse", "cutoff"]
)
async def test_postgres_run_evidence_matches_full_rows(counts: tuple[int, int, int]) -> None:
    async with _postgres_schema_factory("run_evidence_ids") as factory, factory() as session:
        await _assert_run_evidence_matches_full_rows(session, counts, seed=8)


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
    pending_rows = []
    for owner, linked_run_id, suffix, created_at, index in rows:
        fields = dict(company_id=owner, run_id=linked_run_id, created_at=created_at)
        if index < counts[0]:
            pending_rows.append(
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
            pending_rows.append(
                BudgetUsageTable(
                    **fields,
                    usage_id=f"busg_{suffix}",
                    budget_id=budgets[owner].budget_id,
                    cost_usd=0.25,
                    model="fixture",
                )
            )
        if index < counts[2]:
            pending_rows.append(
                AuditEventTable(
                    **fields,
                    audit_event_id=f"aud_{suffix}",
                    action="run.completed",
                    target_type="run",
                    target_id=linked_run_id or "unlinked",
                )
            )

    scope = dict(company_id=company_id, run_id=run_id)
    limit = 100
    oracle_savepoint = await session.begin_nested()
    try:
        session.add_all(pending_rows)
        approvals = await stores.approvals.list_approvals(**scope, limit=limit)
        usage = await stores.budgets.list_budget_usage(**scope, limit=limit)
        events = await stores.audit_events.list_audit_events(**scope, limit=limit)
        oracle = {
            "approvals": [row.approval_id for row in approvals],
            "budget_usage": [row.usage_id for row in usage],
            "audit_events": [row.audit_event_id for row in events],
        }
    finally:
        await oracle_savepoint.rollback()
    expected = {}
    for field, prefix, count in zip(oracle, ("apr", "busg", "aud"), counts, strict=True):
        ordered = sorted(range(count), key=lambda index: (index % 4, index), reverse=True)
        expected[field] = [f"{prefix}_{index:03d}" for index in ordered[:limit]]
    assert oracle == expected

    reads = []
    before_artifact = False

    def record_reads(_conn, _cursor, statement, _parameters, _context, _executemany):
        nonlocal before_artifact
        if statement.startswith("INSERT INTO") and ArtifactTable.__tablename__ in statement:
            before_artifact = False
        if before_artifact and statement.startswith("SELECT"):
            reads.append(statement)

    connection = (await session.connection()).sync_connection
    event.listen(connection, "before_cursor_execute", record_reads)
    try:
        for adapter in (stores.agent_operations, SqlAlchemyControlPlaneRuntimePluginStore(session)):
            savepoint = await session.begin_nested()
            try:
                session.add_all(pending_rows)
                with session.no_autoflush:
                    assert await adapter.list_run_evidence_ids(**scope) == RunEvidenceIds(
                        [], [], []
                    )
                assert len(session.new) == len(pending_rows)
                reads.clear()
                before_artifact = True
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
            assert len(reads) == 1
            evidence = artifact.metadata["evidence"]
            assert {key: evidence[key] for key in expected} == expected
            assert artifact.content_hash == hash_evidence({**evidence, **oracle})
    finally:
        event.remove(connection, "before_cursor_execute", record_reads)


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime_plugin", [False, True], ids=["operations", "plugin"])
async def test_postgres_evidence_uses_one_snapshot_for_usage_and_audit_605(
    runtime_plugin: bool,
) -> None:
    company_id = CompanyId("cmp_snapshot")
    scope = dict(company_id=company_id, run_id="run_snapshot")
    async with _postgres_schema_factory("snapshot") as factory:
        async with factory.begin() as setup:
            stores = ControlPlaneStores(setup)
            await stores.companies.create_company(
                CompanyContext(company_id=company_id, name="Test")
            )
            policy = await stores.budgets.create_budget_policy(
                BudgetPolicy(
                    company_id=company_id,
                    scope=BudgetScope.COMPANY,
                    period=BudgetPeriod.TOTAL,
                    limit_usd=100,
                )
            )
            await stores.agent_runs.create_agent_run(
                AgentRun(**scope, agent_id="dev-agent", status=AgentRunStatus.SUCCEEDED)
            )

        async def record_charge(_driver=None):
            async with factory.begin() as writer:
                stores = ControlPlaneStores(writer)
                charge = await BudgetGuard(stores.budget_guard).record_usage(
                    **scope, budget_id=policy.budget_id, cost_usd=0.25, model="fixture"
                )
                (audit,) = await stores.audit_events.list_audit_events(
                    **scope, target_id=charge.usage_id
                )
                return charge.usage_id, audit.audit_event_id

        first = await record_charge()
        late = None

        def after_usage_read(conn, _cursor, statement, _params, _context, _many):
            nonlocal late
            if (
                late is None
                and statement.startswith("SELECT")
                and BudgetUsageTable.__tablename__ in statement
            ):
                late = conn.connection.dbapi_connection.run_async(record_charge)

        async with factory.begin() as reader:
            stores = ControlPlaneStores(reader)
            await stores.agent_runs.get_agent_run_for_update(scope["run_id"])
            adapter = (
                SqlAlchemyControlPlaneRuntimePluginStore(reader)
                if runtime_plugin
                else stores.agent_operations
            )
            connection = (await reader.connection()).sync_connection
            event.listen(connection, "after_cursor_execute", after_usage_read)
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
                event.remove(connection, "after_cursor_execute", after_usage_read)

        async with factory() as observer:
            stores = ControlPlaneStores(observer)
            proof = await stores.artifacts.get_artifact(artifact.artifact_id)
            assert proof is not None and late is not None
            assert late[0] in {
                row.usage_id for row in await stores.budgets.list_budget_usage(**scope)
            }
            assert late[1] in {
                row.audit_event_id for row in await stores.audit_events.list_audit_events(**scope)
            }
            evidence = proof.metadata["evidence"]
            assert evidence["budget_usage"] == [first[0]]
            assert evidence["audit_events"] == [first[1]]
            assert proof.content_hash == hash_evidence(evidence)
