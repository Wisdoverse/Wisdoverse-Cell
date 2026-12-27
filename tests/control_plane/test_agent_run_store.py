"""Tests for the dedicated control-plane agent-run store."""

import asyncio
from datetime import UTC, datetime

import pytest
from sqlalchemy import event, text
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
@pytest.mark.parametrize("status", list(AgentRunStatus))
async def test_status_update_returns_persisted_fields_in_one_statement(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, status: AgentRunStatus,
) -> None:
    now = datetime(2026, 12, 27, tzinfo=UTC)
    monkeypatch.setattr("shared.control_plane.agent_run_store.now_utc", lambda: now)
    company = await SqlAlchemyControlPlaneCompanyStore(db_session).create_company(
        CompanyContext(company_id="cmp_status_update", name="Run status test")
    )
    store = SqlAlchemyControlPlaneAgentRunStore(db_session)
    run = await store.create_agent_run(
        AgentRun(
            company_id=company.company_id,
            agent_id="dev-agent",
            status=AgentRunStatus.RUNNING,
            started_at=datetime(2026, 12, 25, tzinfo=UTC),
            completed_at=None if status == AgentRunStatus.RUNNING else datetime(2026, 12, 26, tzinfo=UTC),
            error_category="network",
            error_message="provider timeout",
            last_successful_step="validated_input",
            output_events=[{"event_type": "agent_run.started"}],
            cost_usd=0.25,
            input_tokens=100,
            output_tokens=40,
            metadata={"source": "agent-run-store"},
        )
    )
    await db_session.commit()
    cached = await db_session.get(AgentRunTable, run.run_id)
    before = await store.get_agent_run(run.run_id)
    assert cached is not None and before is not None

    cleared_fields = {
        "error_category": "",
        "error_message": "",
        "last_successful_step": "",
        "output_events": [],
        "cost_usd": 0.0,
        "input_tokens": 0,
        "output_tokens": 0,
    }
    connection = (await db_session.connection()).sync_connection
    statements: list[str] = []

    def record_statement(conn, cursor, statement, params, context, executemany):
        statements.append(statement)

    event.listen(connection, "before_cursor_execute", record_statement)
    try:
        updated = await store.update_agent_run_status(run.run_id, status, error_message=None)
        cleared = await store.update_agent_run_status(run.run_id, status.value, **cleared_fields)
        missing = await store.update_agent_run_status("run_missing", status)
    finally:
        event.remove(connection, "before_cursor_execute", record_statement)

    completed_at = before.completed_at if status in {AgentRunStatus.PENDING, AgentRunStatus.RUNNING} else now
    expected = before.model_copy(update={"status": status, "completed_at": completed_at})
    assert updated == expected
    assert cleared == expected.model_copy(update=cleared_fields)
    assert missing is None
    assert cached.status == status.value
    assert cached.output_events == []
    assert cached.input_tokens == 0
    assert not db_session.dirty
    assert len(statements) == 3
    assert all(sql.startswith("UPDATE ") and " RETURNING " in sql for sql in statements)

    await db_session.rollback()
    assert await store.get_agent_run(run.run_id) == before


@pytest.mark.asyncio
async def test_status_update_keeps_pending_run_edits(db_session: AsyncSession) -> None:
    company = await SqlAlchemyControlPlaneCompanyStore(db_session).create_company(
        CompanyContext(company_id="cmp_pending_run_edits", name="Run status test")
    )
    store = SqlAlchemyControlPlaneAgentRunStore(db_session)
    run = await store.create_agent_run(
        AgentRun(company_id=company.company_id, agent_id="dev-agent", status=AgentRunStatus.RUNNING)
    )
    cached = await db_session.get(AgentRunTable, run.run_id)
    assert cached is not None
    cached.last_successful_step = "validated_input"
    with db_session.no_autoflush:
        finished = await store.update_agent_run_status(run.run_id, AgentRunStatus.SUCCEEDED)

    assert finished is not None
    assert finished.last_successful_step == "validated_input"
    await db_session.refresh(cached)
    assert cached.last_successful_step == "validated_input"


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


@pytest.mark.asyncio
@pytest.mark.parametrize("usage_commits", [True, False], ids=["commit", "rollback"])
async def test_postgres_status_update_returns_current_usage(usage_commits: bool) -> None:
    async with _postgres_schema_factory("agent_run_status") as factory:
        async with factory() as writer, factory() as finisher:
            writer_store = SqlAlchemyControlPlaneAgentRunStore(writer)
            company = await SqlAlchemyControlPlaneCompanyStore(writer).create_company(
                CompanyContext(company_id="cmp_status_and_usage", name="Run status test")
            )
            run = await writer_store.create_agent_run(
                AgentRun(company_id=company.company_id, agent_id="dev-agent", status=AgentRunStatus.RUNNING)
            )
            await writer.commit()
            writer_pid = await writer.scalar(text("SELECT pg_backend_pid()"))
            await finisher.connection(execution_options={"isolation_level": "READ COMMITTED"})
            finisher_pid = await finisher.scalar(text("SELECT pg_backend_pid()"))
            assert writer_pid is not None and finisher_pid is not None
            cached = await finisher.get(AgentRunTable, run.run_id)
            assert cached is not None and cached.cost_usd == 0
            await writer_store.add_agent_run_usage(
                run.run_id, cost_usd=0.25, input_tokens=100, output_tokens=40
            )

            store = SqlAlchemyControlPlaneAgentRunStore(finisher)
            task = asyncio.create_task(store.update_agent_run_status(run.run_id, AgentRunStatus.SUCCEEDED))
            try:
                await _wait_for_transaction_lock(writer, writer_pid, finisher_pid)
                if usage_commits:
                    await writer.commit()
                else:
                    await writer.rollback()
                finished = await asyncio.wait_for(task, timeout=10)
                assert finished is not None and finished.status == AgentRunStatus.SUCCEEDED
                expected_usage = (0.25, 100, 40) if usage_commits else (0, 0, 0)
                assert (finished.cost_usd, finished.input_tokens, finished.output_tokens) == expected_usage
                assert (cached.cost_usd, cached.input_tokens, cached.output_tokens) == expected_usage
                await finisher.commit()
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

        async with factory() as readback:
            assert await SqlAlchemyControlPlaneAgentRunStore(readback).get_agent_run(run.run_id) == finished
