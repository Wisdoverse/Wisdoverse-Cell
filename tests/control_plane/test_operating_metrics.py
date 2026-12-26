from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from shared.control_plane.api_routes.operating_metrics import (
    OperatingMetricsReader,
    create_operating_metrics_router,
)
from shared.control_plane.execution_models import ExecutionLeaseTable, ExecutionReservationTable
from shared.control_plane.operating_metrics_store import SqlAlchemyOperatingMetricsStore
from shared.control_plane.operator_auth import OperatorPrincipal, require_operator
from shared.control_plane.outcome_models import OutcomeAcceptanceTable
from shared.control_plane.outcome_store import SqlAlchemyOutcomeStore
from shared.control_plane.tables import (
    AgentRunTable,
    ApprovalRequestTable,
    ArtifactTable,
    BudgetPolicyTable,
    BudgetUsageTable,
    CompanyContextTable,
    ControlPlaneEventOutboxTable,
    WorkItemTable,
)
from tests.control_plane.test_execution_governance import _postgres_schema_factory
from tests.control_plane.test_outcome_acceptance import _seed_reviewable, _versioned_output

COMPANY = "cmp_metrics_test"
OTHER_COMPANY = "cmp_metrics_other"


@pytest_asyncio.fixture(params=["sqlite", "postgres"])
async def cost_session(
    request: pytest.FixtureRequest, db_session: AsyncSession,
) -> AsyncGenerator[AsyncSession, None]:
    if request.param == "sqlite":
        yield db_session
        return
    async with _postgres_schema_factory("test_cost_metrics") as factory, factory() as session:
        yield session


def _run(
    company_id: str,
    run_id: str,
    started_at: datetime,
    *,
    cost: float,
    status: str = "succeeded",
    work_item_id: str | None = None,
    error_category: str | None = None,
) -> AgentRunTable:
    return AgentRunTable(
        run_id=run_id,
        company_id=company_id,
        agent_id="agent-test",
        status=status,
        work_item_id=work_item_id,
        started_at=started_at,
        completed_at=started_at + timedelta(seconds=5),
        error_category=error_category,
        cost_usd=cost,
        metadata_json={},
        output_events=[],
    )


def _lease(
    key: str, now: datetime, *, state: str = "succeeded", company: str = COMPANY,
) -> ExecutionLeaseTable:
    return ExecutionLeaseTable(
        execution_id=f"exec-{key}", company_id=company, resource_id=f"work:{key}",
        intent_hash=f"intent-{key}", run_id=f"run-{key}", owner_id="owner", state=state,
        control_action="resume", expires_at=now + timedelta(minutes=1), created_at=now,
    )


def _reservation(key: str, budget: str, amount: float, now: datetime) -> ExecutionReservationTable:
    return ExecutionReservationTable(
        execution_id=f"exec-{key}", budget_id=budget, amount_usd=amount,
        state="settled", created_at=now,
    )


def _pending_approval(created_at: datetime) -> ApprovalRequestTable:
    return ApprovalRequestTable(
        approval_id="approval-old", company_id=COMPANY, category="technical", status="pending",
        requested_by="operator", source_agent_id="agent-test", proposed_action="review",
        reason="risk", risk="risk", rollback_note="rollback", created_at=created_at,
    )


async def _add_company(session: AsyncSession, company_id: str) -> None:
    session.add(CompanyContextTable(company_id=company_id, name=company_id))
    await session.flush()


def _acceptance(
    acceptance_id: str,
    company_id: str,
    work_item_id: str,
    artifact_id: str,
    run_id: str,
    verdict: str,
    now: datetime,
) -> OutcomeAcceptanceTable:
    return OutcomeAcceptanceTable(
        acceptance_id=acceptance_id,
        company_id=company_id,
        work_item_id=work_item_id,
        artifact_id=artifact_id,
        run_id=run_id,
        artifact_hash="hash",
        verdict=verdict,
        actor_id="operator",
        reason="Reviewed",
        created_at=now,
    )


@pytest.mark.asyncio
async def test_adapter_errors_count_only_failed_runs_for_the_company(
    cost_session: AsyncSession,
) -> None:
    now = datetime(2025, 1, 1, 12, tzinfo=UTC)
    started_at = now - timedelta(minutes=1)
    await _add_company(cost_session, COMPANY)
    await _add_company(cost_session, OTHER_COMPANY)
    store = SqlAlchemyOperatingMetricsStore(cost_session)
    cases = (
        (COMPANY, "failed", "adapter_disabled", 1),
        (COMPANY, "failed", "adapter_config_error", 1),
        (COMPANY, "failed", "adapter_not_allowlisted", 1),
        (OTHER_COMPANY, "failed", "adapter_disabled", 0),
        (OTHER_COMPANY, "failed", "process_failed", 0),
        (COMPANY, "pending", "adapter_disabled", 0),
        (COMPANY, "running", "adapter_config_error", 0),
        (COMPANY, "cancelled", "process_failed", 0),
        (COMPANY, "succeeded", "executor_contract", 0),
        (COMPANY, "timed_out", "timeout", 0),
        (COMPANY, "failed", "execution_denied", 0),
        (COMPANY, "failed", "wakeup_error", 0),
        (COMPANY, "failed", "uncertain_effects", 0),
        (COMPANY, "failed", "RuntimeError", 0),
        (COMPANY, "failed", None, 0),
        (COMPANY, "failed", "process_failed", 1),
        (COMPANY, "failed", "unsupported_adapter", 1),
        (COMPANY, "failed", "executor_contract", 1),
        (COMPANY, "failed", "timeout", 1),
    )
    expected_count = 0
    for index, (company_id, status, category, increment) in enumerate(cases):
        cost_session.add(
            _run(
                company_id, f"run-{index}", started_at, cost=0, status=status,
                error_category=category,
            )
        )
        await cost_session.flush()
        expected_count += increment
        metrics = await store.get_metrics(COMPANY, now=now)
        assert metrics["runs"]["adapter_errors"] == expected_count, (company_id, status, category)


@pytest.mark.asyncio
async def test_full_cost_includes_failed_attempts_and_deduplicates_policy_charges(
    cost_session: AsyncSession,
) -> None:
    now = datetime(2025, 1, 1, 12, tzinfo=UTC)
    await _add_company(cost_session, COMPANY)
    await _add_company(cost_session, OTHER_COMPANY)
    successful = _run(
        COMPANY,
        "run-success",
        now - timedelta(minutes=9),
        cost=1,
        work_item_id="work-success",
    )
    failed = _run(
        COMPANY,
        "run-failed",
        now - timedelta(minutes=2),
        cost=2,
        status="failed",
        error_category="adapter_disabled",
    )
    foreign = _run(OTHER_COMPANY, "run-foreign", now - timedelta(minutes=3), cost=100)
    cost_session.add_all(
        [
            WorkItemTable(
                work_item_id="work-success",
                company_id=COMPANY,
                title="Success",
                created_at=now - timedelta(minutes=9, seconds=30),
                metadata_json={"acceptance_id": "accept-success"},
            ),
            # Older accepted history must not count once the current work-item pointer
            # has moved to a later rejection.
            WorkItemTable(
                work_item_id="work-rejected",
                company_id=COMPANY,
                title="Rejected",
                metadata_json={"acceptance_id": "accept-latest-rejection"},
            ),
        ]
    )
    await cost_session.flush()
    cost_session.add_all([successful, failed, foreign])
    await cost_session.flush()
    cost_session.add_all(
        [
            ArtifactTable(
                artifact_id="artifact-success",
                company_id=COMPANY,
                artifact_type="report",
                title="Result",
                uri="local:test",
                run_id="run-success",
                work_item_id="work-success",
            ),
            ArtifactTable(
                artifact_id="artifact-rejected",
                company_id=COMPANY,
                artifact_type="report",
                title="Rejected",
                uri="local:rejected",
                run_id="run-success",
                work_item_id="work-rejected",
            ),
            BudgetPolicyTable(
                budget_id="budget-one",
                company_id=COMPANY,
                scope="company",
                period="daily",
                limit_usd=100,
            ),
            BudgetPolicyTable(
                budget_id="budget-two",
                company_id=COMPANY,
                scope="agent",
                scope_id="agent-test",
                period="daily",
                limit_usd=100,
            ),
            BudgetPolicyTable(
                budget_id="budget-foreign", company_id=OTHER_COMPANY, scope="company",
                period="daily", limit_usd=100,
            ),
            _lease("success", now - timedelta(minutes=9)),
            _lease("failed", now - timedelta(minutes=2), state="failed"),
            _lease("unestimated", now, state="running"),
            _lease("zero", now),
            _lease("foreign", now, company=OTHER_COMPANY),
        ]
    )
    await cost_session.flush()
    cost_session.add_all(
        [
            _acceptance(
                "accept-success",
                COMPANY,
                "work-success",
                "artifact-success",
                "run-success",
                "accepted",
                now,
            ),
            _acceptance(
                "accept-history",
                COMPANY,
                "work-rejected",
                "artifact-rejected",
                "run-success",
                "accepted",
                now - timedelta(days=1),
            ),
            _acceptance(
                "accept-latest-rejection",
                COMPANY,
                "work-rejected",
                "artifact-rejected",
                "run-success",
                "rejected",
                now,
            ),
            _reservation("success", "budget-one", 10, now),
            _reservation("success", "budget-two", 10, now),
            _reservation("failed", "budget-one", 4, now),
            _reservation("failed", "budget-two", 4, now),
            _reservation("zero", "budget-one", 0, now),
            _reservation("foreign", "budget-foreign", 100, now),
            # One charge recorded against overlapping budget policies is counted once.
            BudgetUsageTable(
                usage_id="usage-success-one",
                company_id=COMPANY,
                budget_id="budget-one",
                cost_usd=1,
                model="m",
                run_id="run-success",
                metadata_json={"execution_id": "exec-success"},
                created_at=now,
            ),
            BudgetUsageTable(
                usage_id="usage-success-two",
                company_id=COMPANY,
                budget_id="budget-two",
                cost_usd=1,
                model="m",
                run_id="run-success",
                metadata_json={"execution_id": "exec-success"},
                created_at=now,
            ),
            BudgetUsageTable(
                usage_id="usage-failed-one",
                company_id=COMPANY,
                budget_id="budget-one",
                cost_usd=2,
                model="m",
                run_id="run-failed",
                metadata_json={"execution_id": "exec-failed", "charged_ceiling": True},
                created_at=now,
            ),
            BudgetUsageTable(
                usage_id="usage-failed-two",
                company_id=COMPANY,
                budget_id="budget-two",
                cost_usd=2,
                model="m",
                run_id="run-failed",
                metadata_json={"execution_id": "exec-failed"},
                created_at=now,
            ),
        ]
    )
    await cost_session.flush()

    metrics = await SqlAlchemyOperatingMetricsStore(cost_session).get_metrics(COMPANY, now=now)
    assert metrics["runs"]["total"] == 2
    assert metrics["runs"]["by_status"] == {"failed": 1, "succeeded": 1}
    assert metrics["runs"]["adapter_errors"] == 1
    assert metrics["runs"]["success_rate"] == 0.5
    assert metrics["queue_delay"]["p95_seconds"] == 30
    assert metrics["queue_delay"]["sample_size"] == 1
    assert metrics["queue_delay"]["source"].startswith("work_item.created_at")
    assert metrics["costs"]["accepted_outcome_count"] == 1
    assert metrics["costs"]["estimated_ceiling_usd_per_accepted_outcome"] == 14
    assert metrics["costs"]["estimated_ceiling_usd_total"] == 14
    assert metrics["costs"]["estimated_execution_count"] == 3
    assert metrics["costs"]["unestimated_execution_count"] == 1
    assert metrics["costs"]["deduplicated_budget_usage_usd_total"] == 3
    assert metrics["costs"]["failed_run_reported_cost_usd"] == 2
    assert metrics["costs"]["failed_run_budget_charges_usd"] == 2
    assert metrics["costs"]["charged_ceiling_usd_total"] == 2
    assert metrics["costs"]["charged_ceiling_charge_count"] == 1
    assert metrics["costs"]["full_cost_usd_per_accepted_outcome"] == 3


@pytest.mark.asyncio
async def test_distinct_usage_rows_with_same_trace_are_both_counted(
    cost_session: AsyncSession,
) -> None:
    now = datetime(2025, 1, 1, 12, tzinfo=UTC)
    await _add_company(cost_session, COMPANY)
    cost_session.add_all(
        [
            _run(COMPANY, "run-a", now - timedelta(minutes=1), cost=0),
            WorkItemTable(
                work_item_id="work-a",
                company_id=COMPANY,
                title="Accepted",
                metadata_json={"acceptance_id": "accept-a"},
            ),
        ]
    )
    await cost_session.flush()
    cost_session.add_all(
        [
            ArtifactTable(
                artifact_id="artifact-a",
                company_id=COMPANY,
                artifact_type="report",
                title="Accepted",
                uri="local:a",
                run_id="run-a",
                work_item_id="work-a",
            ),
            BudgetPolicyTable(
                budget_id="budget-a",
                company_id=COMPANY,
                scope="company",
                period="daily",
                limit_usd=100,
            ),
        ]
    )
    await cost_session.flush()
    cost_session.add_all(
        [
            _acceptance("accept-a", COMPANY, "work-a", "artifact-a", "run-a", "accepted", now),
            BudgetUsageTable(
                usage_id="usage-a",
                company_id=COMPANY,
                budget_id="budget-a",
                cost_usd=0.5,
                model="m",
                run_id="run-a",
                trace_id="shared-trace",
                metadata_json={},
                created_at=now,
            ),
            BudgetUsageTable(
                usage_id="usage-b",
                company_id=COMPANY,
                budget_id="budget-a",
                cost_usd=0.75,
                model="m",
                run_id="run-a",
                trace_id="shared-trace",
                metadata_json={},
                created_at=now,
            ),
        ]
    )
    await cost_session.flush()

    metrics = await SqlAlchemyOperatingMetricsStore(cost_session).get_metrics(COMPANY, now=now)
    assert metrics["costs"]["deduplicated_budget_usage_usd_total"] == 1.25
    assert metrics["costs"]["full_cost_usd_per_accepted_outcome"] == 1.25
    assert metrics["costs"]["unmetered_run_count"] == 0


@pytest.mark.asyncio
async def test_postgres_metrics_keep_related_values_consistent_during_commits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(UTC)
    async with (
        _postgres_schema_factory("metrics_snapshot", isolation_level="READ COMMITTED") as factory,
        factory() as reader,
        factory() as writer,
    ):
        work, _, artifact = await _seed_reviewable(
            writer, company_id=COMPANY,
            output=_versioned_output("process", cost_usd=0, response={"report": "ready"}),
        )

        async def review(verdict: str) -> None:
            await SqlAlchemyOutcomeStore(writer).review(
                company_id=COMPANY, work_item_id=work.work_item_id, artifact_id=artifact.artifact_id,
                actor_id="reviewer", verdict=verdict, reason="Reviewed the report.",
            )

        await review("accepted")
        run = _run(COMPANY, "run-a", now - timedelta(minutes=1), cost=0, status="running")
        run.completed_at = None
        writer.add_all(
            [
                run,
                BudgetPolicyTable(
                    budget_id="budget-a",
                    company_id=COMPANY,
                    scope="company",
                    period="daily",
                    limit_usd=100,
                ),
            ]
        )
        await writer.commit()

        pending = {
            AgentRunTable: (AgentRunTable,),
            ApprovalRequestTable: (ApprovalRequestTable,),
            OutcomeAcceptanceTable: (
                OutcomeAcceptanceTable, BudgetUsageTable, ExecutionReservationTable,
            ),
        }

        async def change(table):
            if table is AgentRunTable:
                run.status = "failed"
                run.error_category = "process_failed"
                run.completed_at = now
            elif table is ApprovalRequestTable:
                writer.add(_pending_approval(now - timedelta(seconds=30)))
            else:
                await review("rejected")
                await writer.commit()

                lease = _lease("a", now, state="failed")
                lease.resource_id = f"agent:{run.agent_id}"
                writer.add(lease)
                await writer.flush()
                writer.add(_reservation("a", "budget-a", 0.125, now))
                writer.add(BudgetUsageTable(
                    usage_id="usage-a", company_id=COMPANY, budget_id="budget-a",
                    cost_usd=0.125, model="m", run_id=run.run_id,
                    metadata_json={"execution_id": lease.execution_id, "charged_ceiling": True},
                    created_at=now,
                ))
            await writer.commit()

        def commit_after_first_read(query):
            async def wrapped(statement, *args, **kwargs):
                result = await query(statement, *args, **kwargs)
                sql = str(statement)
                for table, inputs in tuple(pending.items()):
                    if any(input_table.__tablename__ in sql for input_table in inputs):
                        await change(table)
                        del pending[table]
                return result

            return wrapped

        monkeypatch.setattr(reader, "scalar", commit_after_first_read(reader.scalar))
        monkeypatch.setattr(reader, "execute", commit_after_first_read(reader.execute))
        store = SqlAlchemyOperatingMetricsStore(reader)
        first = await store.get_metrics(COMPANY, now=now)
        assert not pending
        second = await store.get_metrics(COMPANY, now=now)

        for metrics, cost, metered, outcomes in ((first, 0, 0, 1), (second, 0.125, 1, 0)):
            per_outcome = cost / outcomes if outcomes else None
            expected = {
                "accepted_outcome_count": outcomes,
                "deduplicated_budget_usage_usd_total": cost,
                "full_cost_usd_total": cost,
                "full_cost_usd_per_accepted_outcome": per_outcome,
                "charged_ceiling_usd_total": cost,
                "charged_ceiling_charge_count": metered,
                "failed_run_budget_charges_usd": cost,
                "budget_usage_run_coverage": metered,
                "run_cost_coverage": 0,
                "unmetered_run_count": 2 - metered,
                "estimated_ceiling_usd_total": cost,
                "estimated_ceiling_usd_per_accepted_outcome": per_outcome,
                "estimated_execution_count": metered,
                "unestimated_execution_count": 0,
            }
            assert {field: metrics["costs"][field] for field in expected} == expected

        assert first["runs"] == {
            "total": 2,
            "by_status": {"running": 1, "succeeded": 1},
            "success_rate": 1,
            "adapter_errors": 0,
        }
        assert second["runs"] == {
            "total": 2,
            "by_status": {"failed": 1, "succeeded": 1},
            "success_rate": 0.5,
            "adapter_errors": 1,
        }
        assert first["approvals"] == {"pending": 0, "oldest_pending_age_seconds": None}
        assert second["approvals"] == {"pending": 1, "oldest_pending_age_seconds": 30}


@pytest.mark.asyncio
async def test_metrics_include_old_approval_and_unresolved_delivery_ages(
    db_session: AsyncSession,
) -> None:
    now = datetime(2025, 1, 1, 12, tzinfo=UTC)
    await _add_company(db_session, COMPANY)
    db_session.add_all(
        [
            _pending_approval(now - timedelta(hours=2)),
            ExecutionLeaseTable(
                execution_id="exec-old",
                company_id=COMPANY,
                resource_id="work:old",
                intent_hash="intent",
                run_id="run-old",
                owner_id="owner",
                state="recovery_required",
                control_action="resume",
                expires_at=now - timedelta(minutes=30),
                created_at=now - timedelta(hours=1),
            ),
            ControlPlaneEventOutboxTable(
                event_id="event-old",
                event_type="work.updated",
                source_agent="control-plane",
                payload={"company_id": COMPANY},
                status="pending",
                attempts=1,
                created_at=now - timedelta(minutes=20),
            ),
        ]
    )
    await db_session.flush()

    metrics = await SqlAlchemyOperatingMetricsStore(db_session).get_metrics(COMPANY, now=now)
    assert metrics["approvals"]["pending"] == 1
    assert metrics["approvals"]["oldest_pending_age_seconds"] == 7200
    assert metrics["unresolved_execution_leases"]["count"] == 1
    assert metrics["unresolved_execution_leases"]["oldest_age_seconds"] == 3600
    assert metrics["pending_outbox"]["count"] == 1
    assert metrics["pending_outbox"]["oldest_age_seconds"] == 1200
    assert metrics["export_policy"]["retention_days"] == 90


def test_metrics_routes_enforce_scope_and_emit_low_cardinality_prometheus() -> None:
    async def get_store() -> AsyncGenerator[OperatingMetricsReader, None]:
        yield _FakeMetricsStore()

    router = create_operating_metrics_router(get_store=get_store)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_operator] = lambda: OperatorPrincipal(
        "actor", frozenset({COMPANY}), frozenset({"control-plane:read"})
    )
    app.dependency_overrides[get_store] = lambda: _FakeMetricsStore()

    client = TestClient(app)
    denied = client.get(f"/operating-metrics/prometheus?company_id={OTHER_COMPANY}")
    allowed = client.get(f"/operating-metrics/prometheus?company_id={COMPANY}")
    json_metrics = client.get(f"/operating-metrics?company_id={COMPANY}")
    assert denied.status_code == 403
    assert allowed.status_code == 200
    assert json_metrics.status_code == 200
    assert json_metrics.json() == {
        "company_id": COMPANY,
        "approvals": {"oldest_pending_age_seconds": 42},
        "unresolved_execution_leases": {"count": 1},
        "pending_outbox": {"oldest_age_seconds": 60},
        "runs": {"adapter_errors": 2, "success_rate": 0.75},
        "queue_delay": {"p95_seconds": 12},
        "costs": {"full_cost_usd_per_accepted_outcome": 4.5},
    }
    body = allowed.text
    assert "control_plane_work_queue_delay_p95_seconds 12" in body
    assert "control_plane_run_success_rate 0.75" in body
    assert "control_plane_full_cost_usd_per_accepted_outcome 4.5" in body
    for metric_name in (
        "control_plane_pending_approval_oldest_age_seconds",
        "control_plane_unresolved_execution_leases",
        "control_plane_pending_outbox_oldest_age_seconds",
        "control_plane_adapter_errors_total",
        "control_plane_work_queue_delay_p95_seconds",
        "control_plane_run_success_rate",
        "control_plane_full_cost_usd_per_accepted_outcome",
    ):
        assert metric_name in body
    assert COMPANY not in body and OTHER_COMPANY not in body and "run-" not in body


class _FakeMetricsStore:
    async def get_metrics(self, company_id: str) -> dict[str, Any]:
        return {
            "company_id": company_id,
            "approvals": {"oldest_pending_age_seconds": 42},
            "unresolved_execution_leases": {"count": 1},
            "pending_outbox": {"oldest_age_seconds": 60},
            "runs": {"adapter_errors": 2, "success_rate": 0.75},
            "queue_delay": {"p95_seconds": 12},
            "costs": {"full_cost_usd_per_accepted_outcome": 4.5},
        }


@pytest.mark.asyncio
async def test_full_cost_sums_disjoint_run_and_usage_ledger_costs(
    cost_session: AsyncSession,
) -> None:
    now = datetime(2025, 1, 1, 12, tzinfo=UTC)
    await _add_company(cost_session, COMPANY)
    cost_session.add_all(
        [
            _run(COMPANY, "run-a", now - timedelta(minutes=2), cost=2),
            _run(COMPANY, "run-b", now - timedelta(minutes=1), cost=0),
            WorkItemTable(
                work_item_id="work-b",
                company_id=COMPANY,
                title="Accepted",
                metadata_json={"acceptance_id": "accept-b"},
            ),
        ]
    )
    await cost_session.flush()
    cost_session.add_all(
        [
            ArtifactTable(
                artifact_id="artifact-b",
                company_id=COMPANY,
                artifact_type="report",
                title="Accepted",
                uri="local:b",
                run_id="run-b",
                work_item_id="work-b",
            ),
            BudgetPolicyTable(
                budget_id="budget-b",
                company_id=COMPANY,
                scope="company",
                period="daily",
                limit_usd=100,
            ),
        ]
    )
    await cost_session.flush()
    cost_session.add_all(
        [
            _acceptance("accept-b", COMPANY, "work-b", "artifact-b", "run-b", "accepted", now),
            BudgetUsageTable(
                usage_id="usage-b",
                company_id=COMPANY,
                budget_id="budget-b",
                cost_usd=1,
                model="m",
                run_id="run-b",
                metadata_json={},
                created_at=now,
            ),
        ]
    )
    await cost_session.flush()

    metrics = await SqlAlchemyOperatingMetricsStore(cost_session).get_metrics(COMPANY, now=now)
    assert metrics["costs"]["full_cost_usd_total"] == 3
    assert metrics["costs"]["full_cost_usd_per_accepted_outcome"] == 3


@pytest.mark.asyncio
async def test_cost_reconciliation_preserves_coverage_and_company_scope(
    cost_session: AsyncSession,
) -> None:
    now = datetime(2025, 1, 1, 12, tzinfo=UTC)
    started_at = now - timedelta(minutes=1)
    await _add_company(cost_session, COMPANY)
    await _add_company(cost_session, OTHER_COMPANY)
    cost_session.add_all(
        [
            _run(COMPANY, "run-reported-higher", started_at, cost=8, status="failed"),
            _run(COMPANY, "run-usage-higher", started_at, cost=1),
            _run(COMPANY, "run-zero-metered", started_at, cost=0),
            _run(COMPANY, "run-zero-unmetered", started_at, cost=0),
            _run(OTHER_COMPANY, "run-foreign", started_at, cost=64, status="failed"),
            BudgetPolicyTable(
                budget_id="budget-a", company_id=COMPANY, scope="company", period="daily",
                limit_usd=100,
            ),
        ]
    )
    await cost_session.flush()
    charges = (
        ("run-reported-higher", 2),
        ("run-usage-higher", 2),
        ("run-usage-higher", 4),
        ("run-zero-metered", 0),
        (None, 8),
        ("run-foreign", 16),
    )
    cost_session.add_all(
        BudgetUsageTable(
            usage_id=f"usage-{index}", company_id=COMPANY, budget_id="budget-a",
            cost_usd=amount, model="m", run_id=run_id, created_at=now,
        )
        for index, (run_id, amount) in enumerate(charges)
    )
    await cost_session.flush()

    store = SqlAlchemyOperatingMetricsStore(cost_session)
    costs = (await store.get_metrics(COMPANY, now=now))["costs"]
    assert costs["full_cost_usd_total"] == 8 + 6 + 8 + 16
    assert costs["run_reported_cost_usd_total"] == 9
    assert costs["deduplicated_budget_usage_usd_total"] == 32
    assert costs["failed_run_reported_cost_usd"] == 8
    assert costs["failed_run_budget_charges_usd"] == 2
    assert costs["budget_usage_run_coverage"] == 4
    assert costs["run_cost_coverage"] == 2
    assert costs["unmetered_run_count"] == 1

    foreign_costs = (await store.get_metrics(OTHER_COMPANY, now=now))["costs"]
    assert foreign_costs["full_cost_usd_total"] == 64
    assert foreign_costs["deduplicated_budget_usage_usd_total"] == 0
    assert foreign_costs["failed_run_reported_cost_usd"] == 64
    assert foreign_costs["failed_run_budget_charges_usd"] == 0
    assert foreign_costs["budget_usage_run_coverage"] == 0
    assert foreign_costs["run_cost_coverage"] == 1
