import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from itertools import product
from math import isfinite
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from shared.config import settings
from shared.control_plane.api import create_control_plane_router
from shared.control_plane.api_routes.operating_metrics import (
    OperatingMetricsReader,
    create_operating_metrics_router,
)
from shared.control_plane.execution_models import ExecutionLeaseTable, ExecutionReservationTable
from shared.control_plane.models import AgentRunStatus, WorkItemStatus
from shared.control_plane.operating_metrics_store import (
    SqlAlchemyOperatingMetricsStore,
    render_prometheus_metrics,
)
from shared.control_plane.operator_auth import OperatorPrincipal, require_operator
from shared.control_plane.outcome_models import OutcomeAcceptanceTable
from shared.control_plane.outcome_store import SqlAlchemyOutcomeStore
from shared.control_plane.runtime_plugin_store import SqlAlchemyControlPlaneRuntimePluginStore
from shared.control_plane.runtime_plugin_use_cases import start_event_run
from shared.control_plane.store_factory import ControlPlaneStores
from shared.control_plane.tables import (
    AgentRunTable,
    ApprovalRequestTable,
    ArtifactTable,
    BudgetPolicyTable,
    BudgetUsageTable,
    CompanyContextTable,
    ControlPlaneEventOutboxTable,
    GoalTable,
    WorkItemTable,
    control_plane_metadata,
)
from shared.control_plane.work_item_operation_use_cases import close_work_item
from shared.schemas.event import Event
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
async def test_attempts_count_distinct_work_in_one_company(
    cost_session: AsyncSession,
) -> None:
    now = datetime.now(UTC)
    await _add_company(cost_session, COMPANY)
    await _add_company(cost_session, OTHER_COMPANY)
    store = SqlAlchemyOperatingMetricsStore(cost_session)
    empty = {
        "attempted": 0,
        "accepted": 0,
        "acceptance_rate": None,
        "rejected": 0,
        "failed": 0,
        "cancelled": 0,
        "approval_blocked": 0,
    }
    assert (await store.get_metrics(COMPANY, now=now))["work_items"] == empty

    statuses = ("pending", "running", "succeeded", "failed", "timed_out", "cancelled")
    cost_session.add_all(
        WorkItemTable(work_item_id=f"work-{status}", company_id=COMPANY, title=status)
        for status in statuses
    )
    cost_session.add(WorkItemTable(
        work_item_id="work-foreign", company_id=OTHER_COMPANY, title="Foreign", status="failed",
    ))
    await cost_session.flush()
    cost_session.add_all(
        _run(COMPANY, f"run-{status}", now, cost=0, status=status, work_item_id=f"work-{status}")
        for status in statuses
    )
    cost_session.add_all([
        _run(COMPANY, "run-retry", now, cost=0, work_item_id="work-succeeded"),
        _run(OTHER_COMPANY, "run-foreign-on-local", now, cost=0, work_item_id="work-pending"),
        _run(COMPANY, "run-local-on-foreign", now, cost=0, work_item_id="work-foreign"),
        _run(COMPANY, "run-standalone", now, cost=0),
    ])
    await cost_session.flush()

    assert (await store.get_metrics(COMPANY, now=now))["work_items"] == (
        empty | {"attempted": 5, "acceptance_rate": 0}
    )


@pytest.mark.asyncio
async def test_outcome_rate_counts_current_reviews_on_the_latest_run(
    cost_session: AsyncSession,
) -> None:
    work, run, artifact = await _seed_reviewable(
        cost_session, company_id=COMPANY, run_id="run-reviewed",
        output=_versioned_output("process", response={"report": "ready"}),
    )
    work_row = await cost_session.get(WorkItemTable, work.work_item_id)
    run_row = await cost_session.get(AgentRunTable, run.run_id)
    artifact_row = await cost_session.get(ArtifactTable, artifact.artifact_id)
    assert work_row is not None and run_row is not None and artifact_row is not None
    store = SqlAlchemyOperatingMetricsStore(cost_session)

    async def review(verdict: str) -> None:
        await SqlAlchemyOutcomeStore(cost_session).review(
            company_id=COMPANY, work_item_id=work.work_item_id, artifact_id=artifact.artifact_id,
            actor_id="reviewer", verdict=verdict, reason="Reviewed the report.",
        )

    await review("accepted")
    legacy = await store.get_metrics(COMPANY)
    assert legacy["costs"]["accepted_outcome_count"] == 1
    assert legacy["work_items"]["attempted"] == 1
    assert legacy["work_items"]["accepted"] == 0
    assert legacy["work_items"]["acceptance_rate"] == 0

    goal = GoalTable(goal_id="goal-report", company_id=COMPANY, title="Report")
    cost_session.add_all([
        goal,
        WorkItemTable(work_item_id="work-in-progress", company_id=COMPANY, title="In progress"),
    ])
    await cost_session.flush()
    work_row.goal_id = run_row.goal_id = goal.goal_id
    earlier = _run(
        COMPANY, "run-reviewed-older", run.started_at - timedelta(seconds=1), cost=0,
        work_item_id=work.work_item_id,
    )
    cost_session.add_all([
        _run(COMPANY, "run-in-progress", run.started_at, cost=0, status="running",
             work_item_id="work-in-progress"),
        earlier,
    ])
    await cost_session.flush()
    assert (await store.get_metrics(COMPANY))["work_items"]["accepted"] == 0

    artifact_row.goal_id = goal.goal_id
    await cost_session.flush()
    accepted = (await store.get_metrics(COMPANY))["work_items"]
    assert accepted == {
        "attempted": 2,
        "accepted": 1,
        "acceptance_rate": 0.5,
        "rejected": 0,
        "failed": 0,
        "cancelled": 0,
        "approval_blocked": 0,
    }

    latest = work_row.metadata_json
    work_row.metadata_json = {**latest, "last_outcome_review_id": "unrelated"}
    await cost_session.flush()
    conflicting = await store.get_metrics(COMPANY)
    assert conflicting["work_items"]["accepted"] == 0
    assert conflicting["costs"]["accepted_outcome_count"] == 0
    work_row.metadata_json = {key: value for key, value in latest.items() if key != "last_outcome_review_id"}
    await cost_session.flush()
    fallback = await store.get_metrics(COMPANY)
    assert fallback["work_items"] == accepted
    assert fallback["costs"]["accepted_outcome_count"] == 1
    work_row.metadata_json = latest
    work_row.status = "failed"
    await cost_session.flush()
    assert (await store.get_metrics(COMPANY))["work_items"] == (
        accepted | {"accepted": 0, "acceptance_rate": 0, "failed": 1}
    )

    work_row.status = "blocked"
    await cost_session.flush()
    await review("rejected")
    rejected = accepted | {"accepted": 0, "acceptance_rate": 0, "rejected": 1}
    unreviewed = rejected | {"rejected": 0}
    assert (await store.get_metrics(COMPANY))["work_items"] == rejected

    review_metadata = work_row.metadata_json
    work_row.metadata_json = {}
    await cost_session.flush()
    assert (await store.get_metrics(COMPANY))["work_items"] == rejected
    for pointer in ("last_outcome_review_id", "acceptance_id"):
        work_row.metadata_json = {pointer: "unrelated"}
        await cost_session.flush()
        assert (await store.get_metrics(COMPANY))["work_items"] == unreviewed, pointer
    work_row.metadata_json = review_metadata
    artifact_row.content_hash = "changed-after-review"
    await cost_session.flush()
    assert (await store.get_metrics(COMPANY))["work_items"] == unreviewed

    artifact_row.content_hash = artifact.content_hash
    work_row.status = "cancelled"
    await cost_session.flush()
    assert (await store.get_metrics(COMPANY))["work_items"] == (
        rejected | {"rejected": 0, "cancelled": 1}
    )

    work_row.status = "blocked"
    retry = _run(
        COMPANY, "run-retry", run.started_at, cost=0, status="running",
        work_item_id=work.work_item_id,
    )
    retry.goal_id = goal.goal_id
    retry.completed_at = None
    cost_session.add(retry)
    await cost_session.flush()
    assert (await store.get_metrics(COMPANY))["work_items"] == rejected

    earlier.started_at = run.started_at
    await cost_session.flush()
    assert (await store.get_metrics(COMPANY))["work_items"] == unreviewed

    earlier.started_at = run.started_at - timedelta(seconds=1)
    retry.started_at = run.started_at + timedelta(seconds=1)
    await cost_session.flush()
    assert (await store.get_metrics(COMPANY))["work_items"] == unreviewed
    retry.status = "succeeded"
    retry.completed_at = retry.started_at + timedelta(seconds=5)
    work_row.metadata_json = {}
    await cost_session.flush()
    assert (await store.get_metrics(COMPANY))["work_items"] == unreviewed


@pytest.mark.asyncio
async def test_approval_blocks_count_distinct_work_before_dispatch(cost_session: AsyncSession) -> None:
    now = datetime.now(UTC)
    await _add_company(cost_session, COMPANY)
    execution, plan = (
        WorkItemTable(
            work_item_id=name, company_id=COMPANY, title=name, status=status, owner_agent_id="agent-test",
        )
        for name, status in (("job", "awaiting_approval"), ("plan", "blocked"))
    )
    cost_session.add_all([execution, plan])
    await cost_session.flush()
    first, second, wbs = (_pending_approval(now) for _ in range(3))
    for index, row in enumerate((first, second)):
        row.approval_id = f"dispatch-{index}"
        row.work_item_id = execution.work_item_id
        row.expires_at = now + timedelta(hours=1)
        row.metadata_json = {"execution_intent_hash": str(index) * 64}
    wbs.work_item_id = plan.work_item_id
    wbs.category = "customer"
    wbs.source_agent_id = "pjm-agent"
    wbs.requested_by = "agent:pjm-agent"
    wbs.metadata_json = {"native_wbs_review": {"intent_hash": "a" * 64}}
    cost_session.add_all([first, second, wbs])
    store = SqlAlchemyOperatingMetricsStore(cost_session)

    async def blocked() -> int:
        await cost_session.flush()
        counts = (await store.get_metrics(COMPANY, now=now))["work_items"]
        assert counts["attempted"] == 0 and counts["acceptance_rate"] is None
        return counts["approval_blocked"]

    assert await blocked() == 1
    first.status = "approved"
    second.expires_at = now
    assert await blocked() == 0
    wbs.status = "rejected"
    second.expires_at = now + timedelta(hours=1)
    execution.owner_agent_id = "replacement"
    assert await blocked() == 0

    legacy = second.metadata_json
    identity = {"company_id": COMPANY, "work_item_id": execution.work_item_id}
    for owner in ("replacement", None):
        execution.owner_agent_id = owner
        second.metadata_json = legacy | {
            "reviewed_parameters": {"work_item": identity | {"owner_agent_id": owner}},
        }
        assert await blocked() == 1, owner
        execution.owner_agent_id = second.source_agent_id
        assert await blocked() == 0, owner

    snapshot = identity | {"owner_agent_id": execution.owner_agent_id}
    for key, value in (("company_id", OTHER_COMPANY), ("work_item_id", plan.work_item_id)):
        second.metadata_json = legacy | {
            "reviewed_parameters": {"work_item": snapshot | {key: value}},
        }
        assert await blocked() == 0, key

    reviewed = legacy | {"reviewed_parameters": {"work_item": snapshot}}
    second.metadata_json = reviewed
    assert await blocked() == 1

    for agent, user in (("replacement", "user-current"), (None, None)):
        execution.owner_agent_id = agent
        execution.owner_user_id = user
        second.metadata_json = reviewed | {
            "execution_work_owner": {"owner_agent_id": agent, "owner_user_id": user},
        }
        assert await blocked() == 1

    execution.owner_agent_id = second.source_agent_id
    execution.owner_user_id = None
    second.metadata_json = reviewed
    assert await blocked() == 1
    for dedicated_owner in (
        None,
        {"owner_agent_id": second.source_agent_id},
        {"owner_user_id": None},
        {"owner_agent_id": "replacement", "owner_user_id": None},
        {"owner_agent_id": second.source_agent_id, "owner_user_id": "other-user"},
    ):
        second.metadata_json = reviewed | {"execution_work_owner": dedicated_owner}
        assert await blocked() == 0, dedicated_owner

    execution.owner_user_id = "current-user"
    second.metadata_json = reviewed
    assert await blocked() == 0
    second.metadata_json = legacy | {
        "reviewed_parameters": {"work_item": snapshot | {"owner_user_id": "current-user"}},
    }
    assert await blocked() == 1
    execution.owner_user_id = None
    assert await blocked() == 0

    second.metadata_json = reviewed
    assert await blocked() == 1
    for marker in (
        {"consumed_execution_id": "exec-prior"},
        {"execution_namespace": "scheduled_heartbeat"},
        {"heartbeat_review_version": 1},
        wbs.metadata_json,
    ):
        second.metadata_json = reviewed | marker
        assert await blocked() == 0, marker
    second.metadata_json = reviewed
    execution.status = "cancelled"
    assert await blocked() == 0


@pytest.mark.asyncio
async def test_adapter_errors_count_only_failed_runs_for_the_company(
    cost_session: AsyncSession,
) -> None:
    now = datetime(2025, 1, 1, 12, tzinfo=UTC)
    started_at = now - timedelta(minutes=1)
    await _add_company(cost_session, COMPANY)
    await _add_company(cost_session, OTHER_COMPANY)
    store = SqlAlchemyOperatingMetricsStore(cost_session)
    included = (
        "adapter_disabled", "adapter_config_error", "adapter_not_allowlisted", "adapter",
        "process_failed", "unsupported_adapter", "executor_contract", "timeout",
    )
    excluded = (
        "execution_denied", "wakeup_error", "uncertain_effects", "RuntimeError", "AdapterError",
        "ADAPTER_CONFIG_ERROR", "other_adapter_error", "process_failed_extra", None,
    )
    # Insert all negative controls first so overcounts cannot hide missing failures.
    matching = []
    cases = product((COMPANY, OTHER_COMPANY), AgentRunStatus, included + excluded)
    for index, (company_id, status, category) in enumerate(cases):
        run = _run(company_id, f"run-{index}", started_at, cost=0, status=status, error_category=category)
        if company_id == COMPANY and status == AgentRunStatus.FAILED and category in included:
            matching.append(run)
        else:
            cost_session.add(run)

    for rows, expected in (([], 0), (matching, len(included))):
        cost_session.add_all(rows)
        await cost_session.flush()
        metrics = await store.get_metrics(COMPANY, now=now)
        assert metrics["runs"]["adapter_errors"] == expected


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
    cost_session.add(
        WorkItemTable(
            work_item_id="work-a",
            company_id=COMPANY,
            title="Accepted",
            metadata_json={"acceptance_id": "accept-a"},
        )
    )
    await cost_session.flush()
    cost_session.add(
        _run(COMPANY, "run-a", now - timedelta(minutes=1), cost=0, work_item_id="work-a")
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
    cost_session.add(_acceptance("accept-a", COMPANY, "work-a", "artifact-a", "run-a", "accepted", now))
    charges = [
        BudgetUsageTable(
            usage_id=usage_id, company_id=COMPANY, budget_id="budget-a", cost_usd=amount,
            model="m", run_id="run-a", trace_id="shared-trace", metadata_json={}, created_at=now,
        )
        for usage_id, amount in (("usage-a", 0.5), ("usage-b", 0.75))
    ]
    cost_session.add_all(charges)
    store = SqlAlchemyOperatingMetricsStore(cost_session)
    for metadata, total in [
        ({}, 1.25),
        ({"execution_id": None}, 1.25),
        ({"execution_id": ""}, 1.25),
        ({"execution_id": " \t\n\u00a0\ufeff"}, 1.25),
        ({"execution_id": False}, 1.25),
        ({"execution_id": 7}, 1.25),
        ({"execution_id": ["exec"]}, 1.25),
        ({"execution_id": {"id": "exec"}}, 1.25),
        ({"execution_id": "exec"}, 0.75),
    ]:
        for charge in charges:
            charge.metadata_json = metadata
        await cost_session.flush()
        metrics = await store.get_metrics(COMPANY, now=now)
        assert metrics["costs"]["deduplicated_budget_usage_usd_total"] == total, metadata
        assert metrics["costs"]["full_cost_usd_per_accepted_outcome"] == total
        assert metrics["costs"]["unmetered_run_count"] == 0
        summary = await store.get_work_item_cost_summary(company_id=COMPANY, work_item_id="work-a")
        assert summary["cost_usd"] == total, metadata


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
            assert metrics["work_items"]["rejected"] == 1 - outcomes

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


@pytest_asyncio.fixture(params=["postgres", "sqlite"])
async def metrics_snapshot_sessions(
    request: pytest.FixtureRequest, tmp_path: Path,
) -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    if request.param == "postgres":
        async with _postgres_schema_factory(
            "metrics_route_snapshot", isolation_level="READ COMMITTED",
        ) as factory:
            yield factory
        return

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/metrics.db")
    try:
        async with engine.begin() as connection:
            assert (await connection.execute(text("PRAGMA journal_mode=WAL"))).scalar_one() == "wal"
            await connection.run_sync(control_plane_metadata.create_all)
        yield async_sessionmaker(engine)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("response_format", ["json", "prometheus"])
async def test_metrics_endpoint_reads_one_committed_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    metrics_snapshot_sessions: async_sessionmaker[AsyncSession],
    response_format: str,
) -> None:
    monkeypatch.setattr(settings, "app_env", "test")
    monkeypatch.setattr(settings, "control_plane_operators_json", "")
    sessions = metrics_snapshot_sessions
    started_at = datetime.now(UTC) - timedelta(minutes=1)
    async with sessions() as writer:
        await _add_company(writer, COMPANY)
        writer.add(_run(COMPANY, "run-original", started_at, cost=0))
        await writer.commit()

    committed = False

    @asynccontextmanager
    async def session_provider() -> AsyncGenerator[AsyncSession, None]:
        async with sessions() as reader:
            execute = reader.execute

            async def execute_then_commit(statement, *args, **kwargs):
                nonlocal committed
                result = await execute(statement, *args, **kwargs)
                if (
                    not committed
                    and isinstance(statement, Select)
                    and statement.get_final_froms() == [AgentRunTable.__table__]
                ):
                    async with asyncio.timeout(10), sessions() as writer:
                        writer.add_all([
                            _run(
                                COMPANY, "run-later", started_at, cost=0,
                                status="failed", error_category="process_failed",
                            ),
                            _pending_approval(started_at),
                        ])
                        await writer.commit()
                    committed = True
                return result

            reader.execute = execute_then_commit
            yield reader

    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=session_provider))
    endpoint = "/api/v1/control-plane/operating-metrics"
    if response_format == "prometheus":
        endpoint += "/prometheus"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        original = await client.get(endpoint, params={"company_id": COMPANY})
        assert committed
        latest = await client.get(endpoint, params={"company_id": COMPANY})

    for response, failed_runs in ((original, 0), (latest, 1)):
        assert response.status_code == 200
        success_rate = 1 / (1 + failed_runs)
        if response_format == "prometheus":
            samples = dict(line.split() for line in response.text.splitlines() if not line.startswith("#"))
            assert float(samples["control_plane_run_success_rate"]) == success_rate
            assert float(samples["control_plane_adapter_errors_total"]) == failed_runs
            approval_age = float(samples["control_plane_pending_approval_oldest_age_seconds"])
            assert int(isfinite(approval_age)) == failed_runs
        else:
            metrics = response.json()
            assert metrics["runs"]["total"] == 1 + failed_runs
            assert metrics["runs"]["success_rate"] == success_rate
            assert metrics["runs"]["adapter_errors"] == failed_runs
            assert metrics["approvals"]["pending"] == failed_runs
            assert metrics["costs"]["unmetered_run_count"] == 1 + failed_runs


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [
    WorkItemStatus.FAILED, WorkItemStatus.CANCELLED, pytest.param(None, id="new-event-run"),
])
async def test_cost_denominator_excludes_stale_acceptance(
    metrics_snapshot_sessions: async_sessionmaker[AsyncSession], status: WorkItemStatus | None,
) -> None:
    sessions = metrics_snapshot_sessions
    async with sessions.begin() as writer:
        work, run, artifact = await _seed_reviewable(
            writer, company_id=COMPANY,
            output=_versioned_output("process", cost_usd=2, response={"report": "ready"}),
        )
        assert work.goal_id is None
        await ControlPlaneStores(writer).agent_runs.add_agent_run_usage(run.run_id, cost_usd=2)
        scope = {"company_id": COMPANY, "work_item_id": work.work_item_id}
        review = await SqlAlchemyOutcomeStore(writer).review(
            **scope, artifact_id=artifact.artifact_id, actor_id="reviewer",
            verdict="accepted", reason="Reviewed the report.",
        )
        assert review["work_item"]["status"] == WorkItemStatus.BLOCKED
        acceptance_id = review["acceptance"]["acceptance_id"]

    async with sessions() as reader:
        metrics = await SqlAlchemyOperatingMetricsStore(reader).get_metrics(COMPANY)
        assert metrics["work_items"]["accepted"] == 0
        assert metrics["costs"]["accepted_outcome_count"] == 1
        assert metrics["costs"]["full_cost_usd_per_accepted_outcome"] == 2
        assert metrics["costs"]["estimated_ceiling_usd_per_accepted_outcome"] == 0

    async with sessions.begin() as writer:
        if status is None:
            await start_event_run(
                SqlAlchemyControlPlaneRuntimePluginStore(writer),
                agent_id=run.agent_id,
                event=Event.create(event_type="work.execute", source_agent="test", payload=scope),
                default_company_id=COMPANY,
                default_company_name="Outcome Co",
            )
        else:
            await close_work_item(
                ControlPlaneStores(writer).work_items, **scope, status=status,
                actor_id="reviewer", reason="Closed after review.",
                expected_acceptance_id=acceptance_id,
            )

    async with sessions() as reader:
        receipt = await reader.get(OutcomeAcceptanceTable, acceptance_id)
        assert receipt is not None
        assert (receipt.verdict, receipt.run_id, receipt.artifact_id) == (
            "accepted", run.run_id, artifact.artifact_id,
        )
        if status is None:
            persisted = await reader.get(WorkItemTable, work.work_item_id)
            assert persisted is not None
            assert persisted.metadata_json["acceptance_id"] == acceptance_id
        metrics = await SqlAlchemyOperatingMetricsStore(reader).get_metrics(COMPANY)

    if status is None:
        assert metrics["runs"]["by_status"] == {"running": 1, "succeeded": 1}
    else:
        assert metrics["work_items"][status.value] == 1
    costs = metrics["costs"]
    assert costs["full_cost_usd_total"] == 2
    assert (
        costs["accepted_outcome_count"],
        costs["full_cost_usd_per_accepted_outcome"],
        costs["estimated_ceiling_usd_per_accepted_outcome"],
    ) == (0, None, None)
    assert "control_plane_full_cost_usd_per_accepted_outcome NaN" in (
        render_prometheus_metrics(metrics).splitlines()
    )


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
        "work_items": {"acceptance_rate": 0.5},
        "queue_delay": {"p95_seconds": 12},
        "costs": {"full_cost_usd_per_accepted_outcome": 4.5},
    }
    body = allowed.text
    assert "control_plane_work_queue_delay_p95_seconds 12" in body
    assert "control_plane_run_success_rate 0.75" in body
    assert "# TYPE control_plane_work_item_acceptance_rate gauge" in body.splitlines()
    assert "control_plane_work_item_acceptance_rate 0.5" in body.splitlines()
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
            "work_items": {"acceptance_rate": 0.5},
            "queue_delay": {"p95_seconds": 12},
            "costs": {"full_cost_usd_per_accepted_outcome": 4.5},
        }


@pytest.mark.asyncio
async def test_full_cost_sums_disjoint_run_and_usage_ledger_costs(
    cost_session: AsyncSession,
) -> None:
    now = datetime(2025, 1, 1, 12, tzinfo=UTC)
    await _add_company(cost_session, COMPANY)
    cost_session.add(
        WorkItemTable(
            work_item_id="work-b",
            company_id=COMPANY,
            title="Accepted",
            metadata_json={"acceptance_id": "accept-b"},
        )
    )
    await cost_session.flush()
    cost_session.add_all(
        [
            _run(COMPANY, "run-a", now - timedelta(minutes=2), cost=2),
            _run(COMPANY, "run-b", now - timedelta(minutes=1), cost=0, work_item_id="work-b"),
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
    work_id = "work-reconciliation"
    cost_session.add(WorkItemTable(work_item_id=work_id, company_id=COMPANY, title="Reconcile"))
    await cost_session.flush()
    cost_session.add_all(
        [
            _run(
                COMPANY, "run-reported-higher", started_at, cost=8, status="failed",
                work_item_id=work_id,
            ),
            _run(COMPANY, "run-usage-higher", started_at, cost=1, work_item_id=work_id),
            _run(COMPANY, "run-zero-metered", started_at, cost=0, work_item_id=work_id),
            _run(COMPANY, "run-zero-unmetered", started_at, cost=0, work_item_id=work_id),
            _run(OTHER_COMPANY, "run-foreign", started_at, cost=64, status="failed"),
            BudgetPolicyTable(
                budget_id="budget-a", company_id=COMPANY, scope="company", period="daily",
                limit_usd=100,
            ),
        ]
    )
    await cost_session.flush()
    charges = (
        ("run-reported-higher", 2, {"charged_ceiling": "unknown", "cost_is_estimate": True}),
        ("run-usage-higher", 2, {"charged_ceiling": 1}),
        ("run-usage-higher", 4, {"charged_ceiling": True, "execution_id": "usage-1"}),
        ("run-zero-metered", 0, {"charged_ceiling": "true"}),
        (None, 8, {"charged_ceiling": None}),
        ("run-foreign", 16, {"charged_ceiling": False}),
    )
    cost_session.add_all(
        BudgetUsageTable(
            usage_id=f"usage-{index}", company_id=COMPANY, budget_id="budget-a",
            cost_usd=amount, model="m", run_id=run_id, created_at=now, metadata_json=metadata,
        )
        for index, (run_id, amount, metadata) in enumerate(charges)
    )
    await cost_session.flush()

    store = SqlAlchemyOperatingMetricsStore(cost_session)
    metrics = await store.get_metrics(COMPANY, now=now)
    costs = metrics["costs"]
    assert costs["full_cost_usd_total"] == 8 + 6 + 8 + 16
    assert costs["run_reported_cost_usd_total"] == 9
    assert costs["deduplicated_budget_usage_usd_total"] == 32
    assert costs["failed_run_reported_cost_usd"] == 8
    assert costs["failed_run_budget_charges_usd"] == 2
    assert costs["budget_usage_run_coverage"] == 3
    assert costs["charged_ceiling_charge_count"] == 1
    assert costs["charged_ceiling_usd_total"] == 4
    assert costs["run_cost_coverage"] == 2
    assert costs["unmetered_run_count"] == 1
    assert costs["budget_usage_run_coverage"] + costs["unmetered_run_count"] <= metrics["runs"]["total"]

    foreign_costs = (await store.get_metrics(OTHER_COMPANY, now=now))["costs"]
    assert foreign_costs["full_cost_usd_total"] == 64
    assert foreign_costs["deduplicated_budget_usage_usd_total"] == 0
    assert foreign_costs["failed_run_reported_cost_usd"] == 64
    assert foreign_costs["failed_run_budget_charges_usd"] == 0
    assert foreign_costs["budget_usage_run_coverage"] == 0
    assert foreign_costs["run_cost_coverage"] == 1

    assert await store.get_work_item_cost_summary(
        company_id=COMPANY, work_item_id=work_id,
    ) == {
        "run_count": 4,
        "cost_usd": 14,
        "estimated_run_count": 2,
        "unmetered_run_count": 1,
    }


@pytest.mark.asyncio
async def test_work_item_cost_summary_attributes_charges_and_estimates(
    db_session: AsyncSession,
) -> None:
    now = datetime(2025, 1, 1, 12, tzinfo=UTC)
    await _add_company(db_session, COMPANY)
    await _add_company(db_session, OTHER_COMPANY)
    work_id = "work-cost"
    other_work_id = "work-other"
    db_session.add_all([
        WorkItemTable(work_item_id=work_id, company_id=COMPANY, title="Count attempts"),
        WorkItemTable(work_item_id=other_work_id, company_id=COMPANY, title="Other work"),
        BudgetPolicyTable(
            budget_id="budget-company", company_id=COMPANY, scope="company", period="daily",
            limit_usd=100,
        ),
        BudgetPolicyTable(
            budget_id="budget-agent", company_id=COMPANY, scope="agent", scope_id="agent-test",
            period="daily", limit_usd=100,
        ),
        BudgetPolicyTable(
            budget_id="budget-foreign", company_id=OTHER_COMPANY, scope="company", period="daily",
            limit_usd=256,
        ),
    ])
    await db_session.flush()
    store = SqlAlchemyOperatingMetricsStore(db_session)
    scope = {"company_id": COMPANY, "work_item_id": work_id}
    assert await store.get_work_item_cost_summary(**scope) == {
        "run_count": 0,
        "cost_usd": 0,
        "estimated_run_count": 0,
        "unmetered_run_count": 0,
    }

    failed = _run(COMPANY, "run-failed", now, cost=1, status="failed", work_item_id=work_id)
    retry = _run(COMPANY, "run-retry", now + timedelta(hours=1), cost=3, work_item_id=work_id)
    retry.metadata_json = {"cost_is_estimate": "true"}
    no_budget = _run(COMPANY, "run-no-budget", now, cost=8, work_item_id=work_id)
    no_budget.metadata_json = {"cost_is_estimate": True}
    both_sources = _run(COMPANY, "run-both-sources", now, cost=2, work_item_id=work_id)
    both_sources.metadata_json = {"cost_is_estimate": True}
    db_session.add_all([
        failed,
        retry,
        no_budget,
        both_sources,
        _run(COMPANY, "run-zero-metered", now, cost=0, work_item_id=work_id),
        _run(COMPANY, "run-unmetered", now, cost=0, work_item_id=work_id),
        _run(COMPANY, "run-other-work", now, cost=32, work_item_id=other_work_id),
        _run(OTHER_COMPANY, "run-foreign", now, cost=64, work_item_id=work_id),
        _lease("unmetered", now),
    ])
    await db_session.flush()
    db_session.add(_reservation("unmetered", "budget-company", 16, now))
    charges = (
        ("run-failed", "budget-company", 4, {"execution_id": "exec-failed"}),
        ("run-failed", "budget-agent", 2, {"execution_id": "exec-failed", "charged_ceiling": True}),
        ("run-failed", "budget-company", 1, {"execution_id": "exec-extra"}),
        ("run-retry", "budget-company", 2, {}),
        ("run-retry", "budget-company", 2, {}),
        ("run-both-sources", "budget-company", 1, {"charged_ceiling": True}),
        ("run-both-sources", "budget-company", 0.5, {"charged_ceiling": True}),
        ("run-zero-metered", "budget-company", 0, {}),
        ("run-other-work", "budget-company", 32, {"charged_ceiling": True}),
        (None, "budget-company", 64, {"charged_ceiling": True}),
        ("run-unmetered", "budget-foreign", 128, {"charged_ceiling": True}),
    )
    db_session.add_all(
        BudgetUsageTable(
            usage_id=f"usage-{index}", run_id=run_id, budget_id=budget_id,
            company_id=OTHER_COMPANY if budget_id == "budget-foreign" else COMPANY,
            cost_usd=cost, metadata_json=metadata, model="m", trace_id="trace-cost", created_at=now,
        )
        for index, (run_id, budget_id, cost, metadata) in enumerate(charges)
    )
    await db_session.flush()

    assert await store.get_work_item_cost_summary(**scope) == {
        "run_count": 6,
        "cost_usd": 5 + 4 + 8 + 2,
        "estimated_run_count": 3,
        "unmetered_run_count": 1,
    }
