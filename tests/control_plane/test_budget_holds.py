"""PostgreSQL contracts for Control Plane budget holds."""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import AsyncIterator
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from shared.control_plane.budget_guard import BudgetExceededError, BudgetGuard
from shared.control_plane.budget_guard_store import SqlAlchemyControlPlaneBudgetGuardStore
from shared.control_plane.domain.execution_policy import ExecutionDenied
from shared.control_plane.execution_models import ExecutionReservationTable
from shared.control_plane.models import (
    AgentRole,
    AgentRun,
    AgentRunStatus,
    BudgetPeriod,
    BudgetPolicy,
    BudgetScope,
    CompanyContext,
)
from shared.control_plane.store_factory import ControlPlaneStores
from shared.control_plane.tables import control_plane_metadata
from shared.core.identifiers import AgentRunId, BudgetPolicyId, CompanyId
from shared.schemas.event import EventTypes
from shared.schemas.event_payloads import BudgetUsageRecordedPayload, validate_event_payload

pytestmark = pytest.mark.asyncio

COMPANY = CompanyId("cmp_hold")
OTHER_COMPANY = CompanyId("cmp_other_hold")
AGENT = "budget-worker"
MODEL = "model-primary"
TOOL = "tool:report"
PERIOD = BudgetPeriod.DAILY


@pytest_asyncio.fixture
async def postgres_sessions() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    raw_url = os.getenv("TEST_DATABASE_URL")
    if not raw_url:
        pytest.skip("TEST_DATABASE_URL is not configured for PostgreSQL budget tests")
    url = make_url(raw_url)
    if not url.drivername.startswith("postgresql"):
        pytest.skip("TEST_DATABASE_URL must use PostgreSQL")
    if url.drivername == "postgresql":
        url = url.set(drivername="postgresql+asyncpg")

    schema = f"test_budget_holds_{uuid4().hex}"
    engine = create_async_engine(url, isolation_level="READ COMMITTED")
    scoped_engine = engine.execution_options(schema_translate_map={None: schema})
    try:
        async with scoped_engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.run_sync(control_plane_metadata.create_all)
        yield async_sessionmaker(scoped_engine, expire_on_commit=False)
    finally:
        try:
            async with engine.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        finally:
            await engine.dispose()


def _guard(session: AsyncSession) -> BudgetGuard:
    return BudgetGuard(SqlAlchemyControlPlaneBudgetGuardStore(session))


def _policy(company_id: CompanyId, limit: float) -> BudgetPolicy:
    return BudgetPolicy(
        company_id=company_id, scope=BudgetScope.COMPANY, period=PERIOD, limit_usd=limit
    )


async def _seed(session: AsyncSession, *, limit: float, other_limit: float | None = None):
    stores = ControlPlaneStores(session)
    await stores.companies.create_company(CompanyContext(company_id=COMPANY, name="Hold Company"))
    await stores.companies.create_company(
        CompanyContext(company_id=OTHER_COMPANY, name="Other Hold Company")
    )
    if other_limit is not None:
        await stores.budgets.create_budget_policy(_policy(OTHER_COMPANY, other_limit))
    return await stores.budgets.create_budget_policy(_policy(COMPANY, limit))


async def _reserve(guard: BudgetGuard, attempt_id: str, estimate: float = 0.1, **overrides):
    facts = {
        "company_id": COMPANY,
        "source_agent_id": AGENT,
        "scope": BudgetScope.COMPANY,
        "period": PERIOD,
        "estimated_cost_usd": estimate,
        "model": MODEL,
    }
    return await guard.reserve(attempt_id=attempt_id, **(facts | overrides))


@pytest.mark.parametrize("commit", [True, False], ids=["commit", "rollback"])
async def test_postgres_admission_waits_for_company_and_rechecks_other_model_holds(
    postgres_sessions, commit: bool
) -> None:
    async with postgres_sessions.begin() as session:
        policy = await _seed(session, limit=0.3, other_limit=0.3)

    async with postgres_sessions() as writer, postgres_sessions() as waiter:
        assert await ControlPlaneStores(writer).budgets.lock_company(COMPANY)
        writer_pid = await writer.scalar(text("SELECT pg_backend_pid()"))
        waiter_pid = await waiter.scalar(text("SELECT pg_backend_pid()"))
        contender = asyncio.create_task(
            _reserve(_guard(waiter), "second", 0.20000000000000004, model=TOOL)
        )
        try:
            async with asyncio.timeout(10):
                while writer_pid not in await writer.scalar(
                    text("SELECT pg_blocking_pids(:pid)"), {"pid": waiter_pid}
                ):
                    if contender.done():
                        contender.result()
                        pytest.fail("Admission completed while the company row was locked")
                    await asyncio.sleep(0.01)

                first = await _reserve(_guard(writer), "first")
                assert first is not None and first.budget_id == policy.budget_id
                async with postgres_sessions.begin() as other:
                    independent = await _reserve(
                        _guard(other), "other", 0.3, company_id=OTHER_COMPANY
                    )
                    assert independent is not None
                    assert independent.budget_id != policy.budget_id

                if commit:
                    await writer.commit()
                    with pytest.raises(BudgetExceededError):
                        await contender
                    await waiter.rollback()
                    assert await _reserve(_guard(waiter), "equal", 0.2, model=TOOL) is not None
                else:
                    await writer.rollback()
                    assert await contender is not None
                await waiter.commit()
        finally:
            if not contender.done():
                contender.cancel()
            await asyncio.gather(contender, return_exceptions=True)

    async with postgres_sessions() as reader:
        guard = _guard(reader)
        open_holds = await guard.list_open_holds(company_id=COMPANY)
        assert [hold.attempt_id for hold in open_holds] == (
            ["first", "equal"] if commit else ["second"]
        )
        assert await guard.list_open_holds(company_id=COMPANY, limit=1) == open_holds[:1]
        assert [
            hold.attempt_id for hold in await guard.list_open_holds(company_id=OTHER_COMPANY)
        ] == ["other"]
        assert await ControlPlaneStores(reader).budgets.list_budget_usage(company_id=COMPANY) == []


@pytest.mark.parametrize("estimate", [0.25, 0.25000000000000006], ids=["exact", "excess"])
async def test_postgres_executor_claim_counts_open_call_holds(postgres_sessions, estimate) -> None:
    async with postgres_sessions.begin() as session:
        policy = await _seed(session, limit=1.0)
        stores = ControlPlaneStores(session)
        agent = await stores.agent_registry.create_agent_role(
            AgentRole(
                company_id=COMPANY,
                agent_id=AGENT,
                display_name="Budget Worker",
                adapter_type="process",
                adapter_config={"command": [sys.executable, "-c", "pass"], "max_cost_usd": 0.75},
                permissions=["work.execute", "adapter:process", "tool:wakeup"],
            )
        )
        run = await stores.agent_runs.create_agent_run(
            AgentRun(company_id=COMPANY, agent_id=AGENT, status=AgentRunStatus.RUNNING)
        )
        assert await _reserve(_guard(session), "paid-call", estimate) is not None

    async with postgres_sessions() as session:
        stores = ControlPlaneStores(session)
        claim = stores.executions.claim(
            agent,
            run_id=run.run_id,
            payload={"task": "report"},
            work_item_id=None,
            goal_id=None,
            actor_id="human:operator",
            idempotency_key="report-claim",
        )
        if estimate > 0.25:
            with pytest.raises(ExecutionDenied, match="execution_budget_exceeded"):
                await claim
            assert (await session.scalars(select(ExecutionReservationTable))).all() == []
            return
        assert (await claim).execution_id
        await session.commit()

    async with postgres_sessions() as session:
        guard = _guard(session)
        decision = await guard.check(
            company_id=COMPANY, scope=BudgetScope.COMPANY, period=PERIOD, estimated_cost_usd=0
        )
        assert decision.allowed and decision.budget_id == policy.budget_id
        assert decision.current_cost_usd == 0 and decision.estimated_total_usd == 1
        with pytest.raises(BudgetExceededError):
            await _reserve(guard, "excess", 0.0000000000000001)
        with pytest.raises(BudgetExceededError):
            await _reserve(guard, "executor-owned", 0, run_id=run.run_id)


async def test_postgres_settlement_is_atomic_and_replays_original_policy(postgres_sessions) -> None:
    async with postgres_sessions.begin() as session:
        policy = await _seed(session, limit=1)
        run = await ControlPlaneStores(session).agent_runs.create_agent_run(
            AgentRun(
                company_id=COMPANY,
                agent_id=AGENT,
                status=AgentRunStatus.RUNNING,
                cost_usd=0.5,
                input_tokens=3,
                output_tokens=2,
            )
        )
        assert (
            await _reserve(_guard(session), "charge", run_id=run.run_id, trace_id="tr_hold")
            is not None
        )

    async with postgres_sessions.begin() as session:
        budgets = ControlPlaneStores(session).budgets
        assert await budgets.lock_company(COMPANY)
        await budgets.update_budget_policy(
            BudgetPolicyId(policy.budget_id), limit_usd=0.01, status="paused"
        )
        await budgets.create_budget_policy(_policy(COMPANY, 0.02))

    facts = {
        "company_id": COMPANY,
        "attempt_id": "charge",
        "cost_usd": 1.25,
        "input_tokens": 13,
        "output_tokens": 7,
        "cost_is_estimate": True,
    }
    async with postgres_sessions() as session:
        assert (await _guard(session).settle(**facts)).applied
        async with postgres_sessions() as reader:
            stores = ControlPlaneStores(reader)
            assert await stores.budgets.list_budget_usage(company_id=COMPANY) == []
            assert await stores.event_outbox.list_pending() == []
            assert await stores.agent_runs.get_agent_run(AgentRunId(run.run_id)) == run
            assert [
                hold.attempt_id for hold in await _guard(reader).list_open_holds(company_id=COMPANY)
            ] == ["charge"]
        await session.rollback()

    async with postgres_sessions.begin() as session:
        result = await _guard(session).settle(**facts)
        assert result.applied and result.usage is not None
        usage = result.usage
        assert result.hold.state == "charged" and result.hold.usage_id == usage.usage_id
        assert result.hold.source_agent_id == AGENT
        assert (usage.budget_id, usage.model, usage.run_id, usage.trace_id) == (
            policy.budget_id,
            MODEL,
            run.run_id,
            "tr_hold",
        )
        assert (usage.cost_usd, usage.input_tokens, usage.output_tokens) == (1.25, 13, 7)
        assert usage.metadata["attempt_id"] == "charge"
        assert usage.metadata["cost_is_estimate"] is True

    from shared.control_plane.budget_guard import BudgetHoldConflict

    async with postgres_sessions.begin() as session:
        replay = await _guard(session).settle(**facts)
        assert not replay.applied and replay.usage == usage
        assert replay.hold.usage_id == usage.usage_id

    for changes in ({"cost_usd": 1}, {"output_tokens": 8}, {"cost_is_estimate": False}):
        async with postgres_sessions() as session:
            with pytest.raises(BudgetHoldConflict):
                await _guard(session).settle(**(facts | changes))

    async with postgres_sessions() as reader:
        stores = ControlPlaneStores(reader)
        assert await stores.budgets.list_budget_usage(company_id=COMPANY) == [usage]
        assert await _guard(reader).list_open_holds(company_id=COMPANY) == []
        updated_run = await stores.agent_runs.get_agent_run(AgentRunId(run.run_id))
        assert updated_run is not None
        assert (updated_run.cost_usd, updated_run.input_tokens, updated_run.output_tokens) == (
            1.75,
            16,
            9,
        )
        (audit,) = await stores.audit_events.list_audit_events(
            company_id=COMPANY, target_type="budget_usage"
        )
        (event,) = await stores.event_outbox.list_pending()
        assert event.event_type == audit.action == EventTypes.BUDGET_USAGE_RECORDED
        assert event.correlation_id == audit.audit_event_id
        assert event.status == "pending" and event.attempts == 0
        assert event.payload["target_id"] == audit.target_id == usage.usage_id
        assert event.payload["run_id"] == audit.run_id == run.run_id
        assert event.trace_id == audit.trace_id == "tr_hold"
        payload = validate_event_payload(event.event_type, event.payload)
        assert isinstance(payload, BudgetUsageRecordedPayload)
        assert payload.usage_id == usage.usage_id and payload.budget_id == policy.budget_id
        assert (payload.cost_usd, payload.input_tokens, payload.output_tokens) == (1.25, 13, 7)


async def test_postgres_invalid_acquisition_or_settlement_preserves_ledger(
    postgres_sessions,
) -> None:
    async with postgres_sessions.begin() as session:
        policy = await _seed(session, limit=1)
        stores = ControlPlaneStores(session)
        await stores.budgets.update_budget_policy(
            BudgetPolicyId(policy.budget_id), model_allowlist=[MODEL]
        )
        foreign_run = await stores.agent_runs.create_agent_run(
            AgentRun(company_id=COMPANY, agent_id=AGENT)
        )
        guard = _guard(session)
        assert await _reserve(guard, "no-policy", company_id=OTHER_COMPANY) is None
        assert await _reserve(guard, "original") is not None

    from shared.control_plane.budget_guard import BudgetHoldConflict, BudgetHoldNotFound

    async with postgres_sessions() as session:
        with pytest.raises(BudgetHoldConflict):
            await _reserve(_guard(session), "original")

    for overrides in (
        {"company_id": "cmp_unknown"},
        {"scope_id": "wrong-company-scope-key"},
        {"model": TOOL},
        {"required_budget_id": "bgt_unknown"},
        {"run_id": "run_missing"},
        {"company_id": OTHER_COMPANY, "run_id": foreign_run.run_id},
        {"company_id": OTHER_COMPANY, "required_budget_id": policy.budget_id},
    ):
        async with postgres_sessions() as session:
            with pytest.raises(BudgetExceededError):
                await _reserve(_guard(session), "denied", **overrides)

    async with postgres_sessions() as session:
        await ControlPlaneStores(session).budgets.create_budget_policy(_policy(COMPANY, 1))
        with pytest.raises(BudgetExceededError):
            await _reserve(_guard(session), "ambiguous")

    for company, attempt in ((COMPANY, "missing"), (OTHER_COMPANY, "original")):
        async with postgres_sessions() as session:
            with pytest.raises(BudgetHoldNotFound):
                await _guard(session).settle(company_id=company, attempt_id=attempt, cost_usd=0)

    facts = {"company_id": COMPANY, "attempt_id": "original", "cost_usd": 0.1}
    for overrides in (
        {"cost_usd": None},
        {"cost_usd": True},
        {"input_tokens": -1},
        {"output_tokens": 2.5},
        {"operator_id": "human:operator"},
    ):
        async with postgres_sessions() as session:
            with pytest.raises(ValueError):
                await _guard(session).settle(**(facts | overrides))

    async with postgres_sessions() as reader:
        guard = _guard(reader)
        assert [hold.attempt_id for hold in await guard.list_open_holds(company_id=COMPANY)] == [
            "original"
        ]
        assert await guard.list_open_holds(company_id=OTHER_COMPANY) == []
        stores = ControlPlaneStores(reader)
        for company in (COMPANY, OTHER_COMPANY):
            assert await stores.budgets.list_budget_usage(company_id=company) == []
        assert await stores.event_outbox.list_pending() == []
