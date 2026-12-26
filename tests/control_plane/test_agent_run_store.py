"""Tests for the dedicated control-plane agent-run store."""

import asyncio
from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from shared.control_plane.agent_run_store import SqlAlchemyControlPlaneAgentRunStore
from shared.control_plane.company_store import SqlAlchemyControlPlaneCompanyStore
from shared.control_plane.goal_store import SqlAlchemyControlPlaneGoalStore
from shared.control_plane.models import (
    AgentRun,
    AgentRunStatus,
    CompanyContext,
    Goal,
    WorkItem,
)
from shared.control_plane.tables import AgentRunTable
from shared.control_plane.work_item_store import SqlAlchemyControlPlaneWorkItemStore
from tests.control_plane.test_execution_governance import (
    _postgres_schema_factory,
    _wait_for_transaction_lock,
)


@pytest.mark.asyncio
async def test_agent_run_store_owns_run_queries(db_session: AsyncSession) -> None:
    company_store = SqlAlchemyControlPlaneCompanyStore(db_session)
    goal_store = SqlAlchemyControlPlaneGoalStore(db_session)
    work_item_store = SqlAlchemyControlPlaneWorkItemStore(db_session)
    run_store = SqlAlchemyControlPlaneAgentRunStore(db_session)
    company = await company_store.create_company(
        CompanyContext(company_id="cmp_agent_run_store", name="Wisdoverse Cell")
    )
    goal = await goal_store.create_goal(
        Goal(company_id=company.company_id, title="Ship runtime ledger")
    )
    work_item = await work_item_store.create_work_item(
        WorkItem(
            company_id=company.company_id,
            goal_id=goal.goal_id,
            title="Run store extraction",
        )
    )
    run = await run_store.create_agent_run(
        AgentRun(
            company_id=company.company_id,
            run_id="run_tie_a",
            started_at=datetime(2026, 12, 25, tzinfo=UTC),
            agent_id="requirement-manager",
            status=AgentRunStatus.RUNNING,
            trace_id="trace_agent_run_store",
            goal_id=goal.goal_id,
            work_item_id=work_item.work_item_id,
            output_events=[{"event_type": "agent_run.started"}],
            metadata={"source": "agent-run-store"},
        )
    )

    rows = await run_store.list_agent_runs(
        company_id=company.company_id,
        status=AgentRunStatus.RUNNING.value,
        agent_id="requirement-manager",
        trace_id="trace_agent_run_store",
        goal_id=goal.goal_id,
        work_item_id=work_item.work_item_id,
    )
    fetched = await run_store.get_agent_run(run.run_id)

    assert [row.run_id for row in rows] == [run.run_id]
    assert fetched is not None
    assert fetched.output_events == [{"event_type": "agent_run.started"}]
    assert fetched.metadata == {"source": "agent-run-store"}
    assert not hasattr(fetched, "metadata_json")

    await run_store.create_agent_run(run.model_copy(update={"run_id": "run_tie_b"}))
    await run_store.create_agent_run(
        run.model_copy(update={"run_id": "run_zz_older", "started_at": datetime(2026, 12, 24, tzinfo=UTC)})
    )
    for limit in (1, 3):
        page = await run_store.list_agent_runs(
            company_id=company.company_id, work_item_id=work_item.work_item_id, limit=limit,
        )
        assert [row.run_id for row in page] == ["run_tie_b", "run_tie_a", "run_zz_older"][:limit]


@pytest.mark.asyncio
async def test_agent_run_store_updates_status_and_usage(
    db_session: AsyncSession,
) -> None:
    company_store = SqlAlchemyControlPlaneCompanyStore(db_session)
    run_store = SqlAlchemyControlPlaneAgentRunStore(db_session)
    company = await company_store.create_company(
        CompanyContext(company_id="cmp_agent_run_usage", name="Wisdoverse Cell")
    )
    run = await run_store.create_agent_run(
        AgentRun(
            company_id=company.company_id,
            agent_id="dev-agent",
            status=AgentRunStatus.RUNNING,
        )
    )

    await run_store.add_agent_run_usage(
        run.run_id,
        cost_usd=0.25,
        input_tokens=100,
        output_tokens=40,
    )
    usage = await run_store.add_agent_run_usage(
        run.run_id,
        cost_usd=0.75,
        input_tokens=30,
        output_tokens=20,
    )
    failed = await run_store.update_agent_run_status(
        run.run_id,
        AgentRunStatus.FAILED,
        error_category="network",
        error_message="provider timeout",
        last_successful_step="validated_input",
    )

    assert usage is not None
    assert usage.cost_usd == pytest.approx(1.0)
    assert usage.input_tokens == 130
    assert usage.output_tokens == 60
    assert failed is not None
    assert failed.status == AgentRunStatus.FAILED.value
    assert failed.completed_at is not None
    assert failed.error_category == "network"
    assert failed.last_successful_step == "validated_input"


@pytest.mark.asyncio
@pytest.mark.parametrize("first_commits", [True, False], ids=["commit", "rollback"])
async def test_postgres_agent_run_usage_preserves_concurrent_updates(first_commits: bool) -> None:
    async with _postgres_schema_factory("agent_run_usage") as factory:
        async with factory() as first, factory() as second:
            first_store = SqlAlchemyControlPlaneAgentRunStore(first)
            company = await SqlAlchemyControlPlaneCompanyStore(first).create_company(
                CompanyContext(company_id="cmp_concurrent_usage", name="Run usage test")
            )
            run = await first_store.create_agent_run(
                AgentRun(
                    company_id=company.company_id,
                    agent_id="dev-agent",
                    status=AgentRunStatus.RUNNING,
                    cost_usd=0.25,
                    input_tokens=30,
                    output_tokens=15,
                    metadata={"source": "agent-run-store"},
                )
            )
            await first.commit()

            first_pid = await first.scalar(text("SELECT pg_backend_pid()"))
            await second.connection(execution_options={"isolation_level": "READ COMMITTED"})
            second_pid = await second.scalar(text("SELECT pg_backend_pid()"))
            assert first_pid is not None and second_pid is not None
            # Keep the original ORM row in the second session's identity map.
            cached = await second.get(AgentRunTable, run.run_id)
            assert cached is not None

            finished = await first_store.update_agent_run_status(
                run.run_id, AgentRunStatus.SUCCEEDED, last_successful_step="recorded_output"
            )
            assert finished is not None
            first_usage = await first_store.add_agent_run_usage(
                run.run_id, cost_usd=0.5, input_tokens=100, output_tokens=40
            )
            assert first_usage == finished.model_copy(
                update={"cost_usd": 0.75, "input_tokens": 130, "output_tokens": 55}
            )

            task = asyncio.create_task(
                SqlAlchemyControlPlaneAgentRunStore(second).add_agent_run_usage(
                    run.run_id, cost_usd=0.75, input_tokens=30, output_tokens=20
                )
            )
            try:
                await _wait_for_transaction_lock(first, first_pid, second_pid)
                if first_commits:
                    await first.commit()
                    expected = finished.model_copy(
                        update={"cost_usd": 1.5, "input_tokens": 160, "output_tokens": 75}
                    )
                else:
                    await first.rollback()
                    expected = run.model_copy(
                        update={"cost_usd": 1.0, "input_tokens": 60, "output_tokens": 35}
                    )
                updated = await asyncio.wait_for(task, timeout=10)
                await second.commit()
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

        async with factory() as readback:
            persisted = await SqlAlchemyControlPlaneAgentRunStore(readback).get_agent_run(
                run.run_id
            )

        assert (updated, persisted) == (expected, expected)
