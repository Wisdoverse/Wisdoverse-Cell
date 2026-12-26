"""PostgreSQL contracts for Control Plane budget holds."""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import AsyncIterator
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from shared.config import settings
from shared.control_plane.budget_guard import BudgetExceededError, BudgetGuard
from shared.control_plane.budget_guard_store import SqlAlchemyControlPlaneBudgetGuardStore
from shared.control_plane.budget_use_cases import update_budget_policy_with_audit
from shared.control_plane.database import control_plane_db_manager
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
from shared.control_plane.tables import (
    BudgetHoldTable,
    BudgetPolicyTable,
    ControlPlaneEventOutboxTable,
    control_plane_metadata,
)
from shared.core.identifiers import AgentRunId, BudgetPolicyId, CompanyId
from shared.infra.event_publisher import EventBusEventPublisher
from shared.infra.llm_gateway import LLMGateway
from shared.infra.tool_registry import ToolContext, ToolRegistry, ToolResult, build_tool
from shared.schemas.event import Event, EventTypes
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


def _policy(
    company_id: CompanyId, limit: float, *, period: BudgetPeriod = PERIOD
) -> BudgetPolicy:
    return BudgetPolicy(
        company_id=company_id, scope=BudgetScope.COMPANY, period=period, limit_usd=limit
    )


async def _seed(
    session: AsyncSession,
    *,
    limit: float,
    other_limit: float | None = None,
    period: BudgetPeriod = PERIOD,
):
    stores = ControlPlaneStores(session)
    await stores.companies.create_company(CompanyContext(company_id=COMPANY, name="Hold Company"))
    await stores.companies.create_company(
        CompanyContext(company_id=OTHER_COMPANY, name="Other Hold Company")
    )
    if other_limit is not None:
        await stores.budgets.create_budget_policy(
            _policy(OTHER_COMPANY, other_limit, period=period)
        )
    return await stores.budgets.create_budget_policy(_policy(COMPANY, limit, period=period))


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


async def _wait_for_blocked_admission(
    observer: AsyncSession, blocked_pid: int, blocker_pids: set[int], admission: asyncio.Task
) -> None:
    while blocker_pids.isdisjoint(
        await observer.scalar(text("SELECT pg_blocking_pids(:pid)"), {"pid": blocked_pid})
    ):
        if admission.done():
            admission.result()
            pytest.fail("Admission completed while the company row was locked")
        await asyncio.sleep(0.01)


@pytest.mark.parametrize(
    ("first_call", "competing_call"),
    [("complete", "tool"), ("create_messages", "tool"), ("tool", "complete")],
    ids=["complete-before-tool", "messages-before-tool", "tool-before-complete"],
)
async def test_postgres_paid_dispatch_commits_hold_before_mixed_competitor(
    postgres_sessions, monkeypatch: pytest.MonkeyPatch, first_call: str, competing_call: str
) -> None:
    monkeypatch.setattr(control_plane_db_manager, "async_session", postgres_sessions)
    monkeypatch.setattr(control_plane_db_manager, "session", postgres_sessions.begin)
    monkeypatch.setattr(settings, "control_plane_llm_budget_enforced", True)
    monkeypatch.setattr(settings, "control_plane_tool_budget_enforced", True)
    monkeypatch.setattr(settings, "llm_per_request_cost_cap_usd", 0.01)

    async with postgres_sessions.begin() as session:
        policy = await _seed(session, limit=0.001)
        run = await ControlPlaneStores(session).agent_runs.create_agent_run(
            AgentRun(company_id=COMPANY, agent_id=AGENT, status=AgentRunStatus.RUNNING)
        )

    entered, release = asyncio.Event(), asyncio.Event()
    effects = []

    async def dispatch(model: str) -> None:
        effects.append(model)
        if len(effects) == 1:
            entered.set()
            await release.wait()

    gateway = LLMGateway(api_key="synthetic-test")
    model = "claude-sonnet-4-6"
    response = SimpleNamespace(
        content=[SimpleNamespace(type="text", text="ok")],
        usage=SimpleNamespace(input_tokens=10, output_tokens=20, reported=True),
        stop_reason="end_turn",
    )

    async def provider_call(kwargs):
        await dispatch(kwargs["model"])
        return response

    tool_cost = 0.0008
    tool_result = ToolResult(success=True)

    async def tool_handler(_input, _context):
        await dispatch(TOOL)
        return tool_result

    monkeypatch.setattr(gateway, "_litellm_messages_create", provider_call)
    monkeypatch.setattr(gateway, "_get_redis", AsyncMock(return_value=None))
    registry = ToolRegistry()
    registry.register(
        build_tool("report", "Build a report", tool_handler, estimated_cost_usd=tool_cost)
    )
    tool = registry.get("report")
    assert tool is not None

    published = []

    async def record_publish(_publisher: EventBusEventPublisher, event: Event) -> bool:
        async with postgres_sessions() as reader:
            stores = ControlPlaneStores(reader)
            committed = await stores.budgets.list_budget_usage(company_id=COMPANY)
        published.append((event, [usage.usage_id for usage in committed]))
        return True

    monkeypatch.setattr(EventBusEventPublisher, "publish", record_publish)
    scope = dict(
        company_id=COMPANY, run_id=run.run_id, budget_scope="company", budget_period=PERIOD.value
    )

    async def call(kind: str):
        if kind == "tool":
            return await tool.execute({}, ToolContext(agent_id=AGENT, **scope))
        if kind == "complete":
            return await gateway.complete("hello", AGENT, model=model, max_tokens=50, **scope)
        return await gateway.create_messages(
            agent_id=AGENT,
            model=model,
            max_tokens=50,
            messages=[{"role": "user", "content": "hello"}],
            **scope,
        )

    first = asyncio.create_task(call(first_call))
    expected_model = TOOL if first_call == "tool" else model
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        async with postgres_sessions() as reader:
            stores = ControlPlaneStores(reader)
            holds = await _guard(reader).list_open_holds(company_id=COMPANY)
            assert len(holds) == 1, "Dispatch must start with one committed hold"
            (hold,) = holds
            assert (hold.budget_id, hold.model, hold.run_id) == (
                policy.budget_id, expected_model, run.run_id
            )
            assert await stores.budgets.list_budget_usage(company_id=COMPANY) == []
            assert await stores.agent_runs.get_agent_run(AgentRunId(run.run_id)) == run
        assert published == []
        with pytest.raises(BudgetExceededError, match="budget_exceeded"):
            await asyncio.wait_for(call(competing_call), timeout=10)
        assert effects == [expected_model]
    finally:
        release.set()
        result = await asyncio.wait_for(first, timeout=10)

    expected_results = {"complete": "ok", "create_messages": response, "tool": tool_result}
    assert result == expected_results[first_call]
    expected_cost = tool_cost if first_call == "tool" else gateway.estimate_cost(10, 20, model)
    async with postgres_sessions() as reader:
        stores = ControlPlaneStores(reader)
        (usage,) = await stores.budgets.list_budget_usage(company_id=COMPANY)
        assert usage.cost_usd == pytest.approx(expected_cost)
        assert usage.metadata["cost_is_estimate"] is True
        assert usage.metadata["attempt_id"] == hold.attempt_id
        assert await _guard(reader).list_open_holds(company_id=COMPANY) == []
        (charged,) = (await reader.scalars(select(BudgetHoldTable))).all()
        assert (charged.state, charged.usage_id) == ("charged", usage.usage_id)
        updated = await stores.agent_runs.get_agent_run(AgentRunId(run.run_id))
        assert updated is not None and updated.cost_usd == pytest.approx(expected_cost)

    ((event, visible_usage_ids),) = published
    assert visible_usage_ids == [usage.usage_id]
    assert event.event_type == EventTypes.BUDGET_USAGE_RECORDED
    assert event.payload["usage_id"] == usage.usage_id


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
                await _wait_for_blocked_admission(writer, waiter_pid, {writer_pid}, contender)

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


@pytest.mark.parametrize("commit", [True, False], ids=["commit", "rollback"])
async def test_postgres_waiting_admissions_use_committed_settlement_and_policy_limit(
    postgres_sessions, commit: bool
) -> None:
    async with postgres_sessions.begin() as session:
        policy = await _seed(session, limit=0.4)
        original = await _reserve(_guard(session), "original", 0.4)
        assert original is not None
    budget_id = BudgetPolicyId(policy.budget_id)

    async def admit(session: AsyncSession, attempt_id: str):
        try:
            hold = await _reserve(_guard(session), attempt_id)
        except BudgetExceededError as exc:
            await session.rollback()
            assert str(exc) == "budget_exceeded"
            return None
        assert hold is not None and hold.budget_id == budget_id
        await session.commit()
        return hold

    async with (
        postgres_sessions() as writer,
        postgres_sessions() as first,
        postgres_sessions() as second,
        asyncio.timeout(10),
        asyncio.TaskGroup() as admissions,
    ):
        # Keep the original rows in both SQLAlchemy identity maps during admission.
        cached_policies = [
            await session.get(BudgetPolicyTable, budget_id) for session in (first, second)
        ]
        assert all(row is not None and row.limit_usd == 0.4 for row in cached_policies)
        budgets = ControlPlaneStores(writer).budgets
        assert await budgets.lock_company(COMPANY)
        pid_query = text("SELECT pg_backend_pid()")
        writer_pid = await writer.scalar(pid_query)
        first_pid = await first.scalar(pid_query)
        second_pid = await second.scalar(pid_query)
        first_task = admissions.create_task(admit(first, "first"))
        await _wait_for_blocked_admission(writer, first_pid, {writer_pid}, first_task)
        second_task = admissions.create_task(admit(second, "second"))
        await _wait_for_blocked_admission(writer, second_pid, {writer_pid, first_pid}, second_task)

        settlement = await _guard(writer).settle(
            company_id=COMPANY, attempt_id=original.attempt_id, cost_usd=0.2
        )
        assert settlement.applied and settlement.usage is not None
        await budgets.update_budget_policy(budget_id, limit_usd=0.3)
        if commit:
            await writer.commit()
        else:
            await writer.rollback()

    admitted = [hold for hold in (first_task.result(), second_task.result()) if hold is not None]
    assert len(admitted) == int(commit)
    async with postgres_sessions() as reader:
        stores = ControlPlaneStores(reader)
        saved_policy = await stores.budgets.get_budget_policy(budget_id)
        assert saved_policy is not None and saved_policy.limit_usd == (0.3 if commit else 0.4)
        open_holds = await _guard(reader).list_open_holds(company_id=COMPANY)
        assert open_holds == (admitted if commit else [original])
        assert sum(hold.estimated_cost_usd for hold in open_holds) == (0.1 if commit else 0.4)
        usages = await stores.budgets.list_budget_usage(company_id=COMPANY)
        assert usages == ([settlement.usage] if commit else [])
        charged_query = select(BudgetHoldTable).where(BudgetHoldTable.state == "charged")
        charged = (await reader.scalars(charged_query)).all()
        audits = await stores.audit_events.list_audit_events(
            company_id=COMPANY, target_type="budget_usage"
        )
        events = (await reader.scalars(select(ControlPlaneEventOutboxTable))).all()
        assert len(charged) == len(audits) == len(events) == int(commit)
        if commit:
            charge, audit, event, record = charged[0], audits[0], events[0], usages[0]
            assert charge.attempt_id == "original" and charge.usage_id == record.usage_id
            assert event.event_type == audit.action == EventTypes.BUDGET_USAGE_RECORDED
            assert event.schema_version == "1.0" and event.status == "pending"
            assert event.correlation_id == event.payload["audit_event_id"] == audit.audit_event_id
            assert event.payload["target_type"] == "budget_usage"
            assert event.payload["target_id"] == audit.target_id == record.usage_id
            payload = validate_event_payload(event.event_type, event.payload)
            assert isinstance(payload, BudgetUsageRecordedPayload)
            assert payload.company_id == charge.company_id == COMPANY
            assert payload.budget_id == charge.budget_id == record.budget_id == budget_id
            assert payload.usage_id == record.usage_id
            assert payload.cost_usd == record.cost_usd == 0.2


async def _seed_executor(session: AsyncSession) -> tuple[AgentRole, AgentRun]:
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
    return agent, run


def _claim_executor(session: AsyncSession, agent: AgentRole, run: AgentRun):
    return ControlPlaneStores(session).executions.claim(
        agent,
        run_id=run.run_id,
        payload={"task": "report"},
        work_item_id=None,
        goal_id=None,
        actor_id="human:operator",
        idempotency_key="report-claim",
    )


@pytest.mark.parametrize("estimate", [0.25, 0.25000000000000006], ids=["exact", "excess"])
async def test_postgres_executor_claim_counts_open_call_holds(postgres_sessions, estimate) -> None:
    async with postgres_sessions.begin() as session:
        policy = await _seed(session, limit=1.0)
        agent, run = await _seed_executor(session)
        assert await _reserve(_guard(session), "paid-call", estimate) is not None

    async with postgres_sessions() as session:
        claim = _claim_executor(session, agent, run)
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


@pytest.mark.parametrize("commit_limit", [True, False], ids=["limit-commit", "limit-rollback"])
@pytest.mark.parametrize("commit_settlement", [True, False], ids=["charge-commit", "charge-rollback"])
async def test_postgres_executor_claim_after_independent_policy_and_settlement_transactions(
    postgres_sessions, commit_limit: bool, commit_settlement: bool
) -> None:
    async with postgres_sessions.begin() as session:
        policy = await _seed(session, limit=1.25, period=BudgetPeriod.TOTAL)
        agent, run = await _seed_executor(session)
        guard = _guard(session)
        first = await _reserve(guard, "first", 0.125, run_id=run.run_id, period=policy.period)
        assert first is not None
        assert await _reserve(guard, "second", 0.25, period=policy.period) is not None

    budget_id = BudgetPolicyId(policy.budget_id)
    facts = {"company_id": COMPANY, "attempt_id": "first", "cost_usd": 0.25}
    expected_limit = 1.125 if commit_limit else 1.25
    first_cost = 0.25 if commit_settlement else 0.125
    denied = first_cost + 0.25 + 0.75 > expected_limit
    execution_id = None
    async with postgres_sessions() as claimant:
        cached_policy = await claimant.get(BudgetPolicyTable, budget_id)
        assert cached_policy is not None and cached_policy.limit_usd == 1.25
        async with postgres_sessions() as writer:
            await update_budget_policy_with_audit(
                ControlPlaneStores(writer).budgets,
                company_id=COMPANY,
                budget_id=budget_id,
                limit_usd=1.125,
                actor_id="human:finance",
                changed_fields=["limit_usd"],
            )
            if commit_limit:
                await writer.commit()
            else:
                await writer.rollback()
        async with postgres_sessions() as writer:
            settlement = await _guard(writer).settle(**facts)
            usage = settlement.usage
            assert settlement.applied and usage is not None
            assert (usage.budget_id, usage.run_id, usage.cost_usd) == (budget_id, run.run_id, 0.25)
            if commit_settlement:
                await writer.commit()
            else:
                await writer.rollback()
        # Equal charge and hold groups must both count toward the claim.
        if denied:
            with pytest.raises(ExecutionDenied, match="execution_budget_exceeded"):
                await _claim_executor(claimant, agent, run)
        else:
            execution_id = (await _claim_executor(claimant, agent, run)).execution_id
            await claimant.commit()

    if commit_settlement:
        async with postgres_sessions.begin() as writer:
            replay = await _guard(writer).settle(**facts)
            assert not replay.applied and replay.usage == usage
            assert replay.hold == settlement.hold

    async with postgres_sessions() as reader:
        stores = ControlPlaneStores(reader)
        saved_policy = await stores.budgets.get_budget_policy(budget_id)
        assert saved_policy is not None
        assert saved_policy.limit_usd == expected_limit
        assert await stores.budgets.list_budget_usage(company_id=COMPANY) == (
            [usage] if commit_settlement else []
        )
        first_state = ("charged", usage.usage_id) if commit_settlement else ("open", None)
        holds = (await reader.scalars(select(BudgetHoldTable))).all()
        assert {
            hold.attempt_id: (hold.budget_id, hold.estimated_cost_usd, hold.state, hold.usage_id)
            for hold in holds
        } == {
            "first": (budget_id, 0.125, *first_state),
            "second": (budget_id, 0.25, "open", None),
        }
        saved_run = await stores.agent_runs.get_agent_run(AgentRunId(run.run_id))
        assert saved_run is not None and saved_run.cost_usd == (0.25 if commit_settlement else 0)

        reservations = (await reader.scalars(select(ExecutionReservationTable))).all()
        assert [(r.execution_id, r.budget_id, r.amount_usd, r.state) for r in reservations] == (
            [] if denied else [(execution_id, budget_id, Decimal("0.75"), "reserved")]
        )
        audits = await stores.audit_events.list_audit_events(company_id=COMPANY)
        (execution_audit,) = [audit for audit in audits if audit.target_type == "execution"]
        assert execution_audit.target_id == f"agent:{AGENT}"
        if denied:
            assert execution_audit.action == "execution.denied"
            assert execution_audit.detail == {
                "reason": "execution_budget_exceeded",
                "external_dispatch": False,
            }
        else:
            assert execution_audit.action == "execution.claimed"
            assert execution_audit.detail["execution_id"] == execution_id

        snapshots = {}
        if commit_limit:
            snapshots[EventTypes.BUDGET_POLICY_UPDATED] = (
                "budget_policy", budget_id, "limit_usd", 1.125
            )
        if commit_settlement:
            snapshots[EventTypes.BUDGET_USAGE_RECORDED] = (
                "budget_usage", usage.usage_id, "cost_usd", 0.25
            )
        budget_audits = [
            audit for audit in audits if audit.target_type in {"budget_policy", "budget_usage"}
        ]
        events = (await reader.scalars(select(ControlPlaneEventOutboxTable))).all()
        assert len(budget_audits) == len(events) == len(snapshots)
        events_by_audit = {event.correlation_id: event for event in events}
        for audit in budget_audits:
            target_type, target_id, amount_field, amount = snapshots.pop(audit.action)
            event = events_by_audit.pop(audit.audit_event_id)
            assert event.event_type == audit.action
            assert event.schema_version == "1.0" and event.status == "pending"
            assert event.payload["audit_event_id"] == audit.audit_event_id
            assert event.payload["target_type"] == audit.target_type == target_type
            assert event.payload["target_id"] == audit.target_id == target_id
            assert event.payload["company_id"] == COMPANY and event.payload["budget_id"] == budget_id
            assert event.payload[amount_field] == amount
            validate_event_payload(event.event_type, event.payload)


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
