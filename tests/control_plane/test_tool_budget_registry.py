"""Tool registry budget enforcement against the control-plane ledger."""

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shared.control_plane.approval_gate import ApprovalGate, ApprovalRequiredError
from shared.control_plane.budget_guard import BudgetExceededError
from shared.control_plane.database import control_plane_db_manager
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
from shared.control_plane.tables import AgentRunTable, CompanyContextTable
from shared.infra.tool_registry import ToolContext, ToolResult, build_tool
from tests.control_plane.test_execution_governance import _postgres_schema_factory


def _session_provider(db_session: AsyncSession):
    @asynccontextmanager
    async def _provider():
        yield db_session
        await db_session.flush()

    return _provider


@pytest.mark.parametrize(
    ("suppress_autoflush", "target_pending", "expected_cost"),
    [
        (False, True, 1.25),
        (True, True, 0.0),
        (True, False, 1.25),
    ],
    ids=("ordinary", "suppressed-target-edit", "suppressed-unrelated-edit"),
)
@pytest.mark.asyncio
async def test_expensive_tool_merges_cost_into_agent_run(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    suppress_autoflush: bool,
    target_pending: bool,
    expected_cost: float,
):
    monkeypatch.setattr(
        "shared.infra.tool_registry.settings.control_plane_tool_budget_enforced",
        False,
    )
    stores = ControlPlaneStores(db_session)
    company = await stores.companies.create_company(
        CompanyContext(company_id="cmp_tool_cost", name="Tool Cost Test")
    )
    run = await stores.agent_runs.create_agent_run(
        AgentRun(
            company_id=company.company_id,
            agent_id="dev-agent",
            status=AgentRunStatus.RUNNING,
            trace_id="trace-tool-cost",
        )
    )
    run_row = await db_session.get(AgentRunTable, run.run_id)
    assert run_row is not None
    pending_write = CompanyContextTable(
        company_id="cmp_tool_cost_pending",
        name="Pending Caller Write",
    )
    db_session.add(pending_write)
    await db_session.flush()
    if target_pending:
        run_row.last_successful_step = "caller-progress"
        assert run_row in db_session.dirty
    else:
        pending_write.name = "caller-progress"
        assert pending_write in db_session.dirty
    caller_transaction = db_session.get_transaction()

    async def handler(_input: dict, _context: ToolContext) -> ToolResult:
        return ToolResult(success=True, data={"ok": True})

    tool = build_tool(
        name="agentforge_run",
        description="Run an AgentForge workflow",
        handler=handler,
        estimated_cost_usd=1.25,
    )

    def context() -> ToolContext:
        return ToolContext(
            agent_id="dev-agent",
            company_id=company.company_id,
            run_id=run.run_id,
            trace_id="trace-tool-cost",
            control_plane_session_provider=_session_provider(db_session),
        )

    if suppress_autoflush:
        with db_session.no_autoflush:
            result = await tool.execute({}, context())
    else:
        result = await tool.execute({}, context())

    updated = await stores.agent_runs.get_agent_run(run.run_id)
    assert result.success is True
    assert updated is not None
    assert updated.cost_usd == pytest.approx(expected_cost)
    assert updated.last_successful_step == ("caller-progress" if target_pending else None)
    assert pending_write.name == (
        "Pending Caller Write" if target_pending else "caller-progress"
    )
    caller_transaction_active = caller_transaction is not None and caller_transaction.is_active
    caller_transaction_preserved = db_session.get_transaction() is caller_transaction

    await db_session.rollback()
    pending_write_rolled_back = (
        await db_session.get(CompanyContextTable, "cmp_tool_cost_pending") is None
    )
    assert (
        caller_transaction_active,
        caller_transaction_preserved,
        pending_write_rolled_back,
    ) == (True, True, True)


@pytest.mark.asyncio
async def test_expensive_tool_uses_primary_factory_when_enforcement_is_disabled(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        "shared.infra.tool_registry.settings.control_plane_tool_budget_enforced",
        False,
    )
    stores = ControlPlaneStores(db_session)
    company = await stores.companies.create_company(
        CompanyContext(company_id="cmp_tool_factory", name="Tool Factory Test")
    )
    run = await stores.agent_runs.create_agent_run(
        AgentRun(
            company_id=company.company_id,
            agent_id="dev-agent",
            status=AgentRunStatus.RUNNING,
            trace_id="trace-tool-factory",
        )
    )
    await db_session.commit()
    session_factory = async_sessionmaker(db_session.bind, expire_on_commit=False)
    monkeypatch.setattr(control_plane_db_manager, "async_session", session_factory)

    async def handler(_input: dict, _context: ToolContext) -> ToolResult:
        return ToolResult(success=True)

    tool = build_tool(
        name="agentforge_run",
        description="Run an AgentForge workflow",
        handler=handler,
        estimated_cost_usd=1.25,
    )

    result = await tool.execute(
        {},
        ToolContext(
            agent_id="dev-agent",
            company_id=company.company_id,
            run_id=run.run_id,
            trace_id="trace-tool-factory",
            control_plane_session_provider=session_factory,
        ),
    )

    async with session_factory() as reader:
        updated = await ControlPlaneStores(reader).agent_runs.get_agent_run(run.run_id)
    assert result.success is True
    assert updated is not None
    assert updated.cost_usd == pytest.approx(1.25)


@pytest.mark.asyncio
async def test_postgres_borrowed_tool_usage_allows_same_company_funding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enforced = "shared.infra.tool_registry.settings.control_plane_tool_budget_enforced"
    monkeypatch.setattr(enforced, False)
    monkeypatch.setattr("shared.infra.tool_registry.publish_budget_usage_recorded", AsyncMock())
    handler = AsyncMock(return_value=ToolResult(success=True))
    tool = build_tool(
        name="agentforge_apply",
        description="Apply an AgentForge workflow",
        handler=handler,
        estimated_cost_usd=0.75,
    )

    options = {"server_settings": {"lock_timeout": "1s"}}
    async with _postgres_schema_factory("borrowed_usage", connect_args=options) as factory, factory() as caller:
        monkeypatch.setattr(control_plane_db_manager, "async_session", factory)
        stores = ControlPlaneStores(caller)
        company = await stores.companies.create_company(
            CompanyContext(company_id="cmp_borrowed_usage", name="Tool Usage Test")
        )
        budget = await stores.budgets.create_budget_policy(
            BudgetPolicy(
                company_id=company.company_id,
                scope=BudgetScope.COMPANY,
                period=BudgetPeriod.DAILY,
                limit_usd=1.0,
            )
        )
        await caller.commit()

        caller_write = CompanyContext(company_id="cmp_caller_write", name="Caller Write")
        await stores.companies.create_company(caller_write)
        run_a = await stores.agent_runs.create_agent_run(
            AgentRun(
                company_id=company.company_id,
                agent_id="dev-agent",
                status=AgentRunStatus.RUNNING,
            )
        )
        transaction = caller.get_transaction()
        assert transaction is not None
        optional_result = await tool.execute(
            {},
            ToolContext(
                agent_id=run_a.agent_id,
                company_id=company.company_id,
                run_id=run_a.run_id,
                control_plane_session_provider=_session_provider(caller),
            ),
        )
        assert optional_result.success
        optional_run = await stores.agent_runs.get_agent_run(run_a.run_id)
        assert optional_run is not None
        assert optional_run.cost_usd == 0.75
        assert caller.get_transaction() is transaction and transaction.is_active

        monkeypatch.setattr(enforced, True)
        async with factory.begin() as independent:
            run_b = await ControlPlaneStores(independent).agent_runs.create_agent_run(
                AgentRun(
                    company_id=company.company_id,
                    agent_id="qa-agent",
                    status=AgentRunStatus.RUNNING,
                )
            )
        enforced_result = await tool.execute(
            {},
            ToolContext(
                agent_id=run_b.agent_id,
                company_id=company.company_id,
                run_id=run_b.run_id,
                budget_scope=BudgetScope.COMPANY.value,
                budget_period=BudgetPeriod.DAILY.value,
            ),
        )
        assert enforced_result.success
        assert [call.args[1].run_id for call in handler.await_args_list] == [run_a.run_id, run_b.run_id]

        async with factory() as reader:
            charges = await ControlPlaneStores(reader).budgets.list_budget_usage(
                company_id=company.company_id,
                budget_id=budget.budget_id,
            )
            assert [(charge.run_id, charge.cost_usd) for charge in charges] == [(run_b.run_id, 0.75)]

        await caller.rollback()
        async with factory() as reader:
            persisted = ControlPlaneStores(reader)
            assert await persisted.companies.get_company(caller_write.company_id) is None
            assert await persisted.agent_runs.get_agent_run(run_a.run_id) is None
            settled_run = await persisted.agent_runs.get_agent_run(run_b.run_id)
            assert settled_run is not None
            assert settled_run.cost_usd == 0.75


@pytest.mark.asyncio
async def test_expensive_tool_budget_blocks_before_handler(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        "shared.infra.tool_registry.settings.control_plane_tool_budget_enforced",
        True,
    )
    stores = ControlPlaneStores(db_session)
    company = await stores.companies.create_company(
        CompanyContext(company_id="cmp_tool_block", name="Tool Block Test")
    )
    await stores.budgets.create_budget_policy(
        BudgetPolicy(
            company_id=company.company_id,
            scope=BudgetScope.AGENT,
            scope_id="dev-agent",
            period=BudgetPeriod.DAILY,
            limit_usd=0.5,
        )
    )
    run = await stores.agent_runs.create_agent_run(
        AgentRun(
            company_id=company.company_id,
            agent_id="dev-agent",
            status=AgentRunStatus.RUNNING,
            trace_id="trace-tool-block",
        )
    )
    await db_session.commit()
    monkeypatch.setattr(
        control_plane_db_manager,
        "async_session",
        async_sessionmaker(db_session.bind, expire_on_commit=False),
    )
    calls = 0

    async def handler(_input: dict, _context: ToolContext) -> ToolResult:
        nonlocal calls
        calls += 1
        return ToolResult(success=True)

    tool = build_tool(
        name="expensive_delete",
        description="Expensive destructive tool",
        handler=handler,
        estimated_cost_usd=1.0,
    )

    with pytest.raises(BudgetExceededError, match="budget_exceeded"):
        await tool.execute(
            {},
            ToolContext(
                agent_id="dev-agent",
                company_id=company.company_id,
                run_id=run.run_id,
            ),
        )

    updated = await stores.agent_runs.get_agent_run(run.run_id)
    assert calls == 0
    assert updated is not None
    assert updated.cost_usd == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_destructive_tool_requires_approved_control_plane_approval(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        "shared.infra.tool_registry.settings.control_plane_approval_enforced",
        True,
    )
    stores = ControlPlaneStores(db_session)
    company = await stores.companies.create_company(
        CompanyContext(company_id="cmp_tool_approval", name="Tool Approval Test")
    )
    calls = 0

    async def handler(_input: dict, _context: ToolContext) -> ToolResult:
        nonlocal calls
        calls += 1
        return ToolResult(success=True, data={"approved": True})

    tool = build_tool(
        name="agentforge_deploy",
        description="Run a production deployment workflow",
        handler=handler,
        is_destructive=True,
    )
    context = ToolContext(
        agent_id="dev-agent",
        company_id=company.company_id,
        control_plane_session_provider=_session_provider(db_session),
    )

    with pytest.raises(ApprovalRequiredError, match="control_plane_approval_required"):
        await tool.execute({}, context)

    approval = await ApprovalGate(stores.approvals).request_approval(
        company_id=company.company_id,
        category=ApprovalCategory.TECHNICAL,
        requested_by="agent:dev-agent",
        source_agent_id="dev-agent",
        proposed_action="Run production deployment workflow",
        reason="Operator requested deployment",
        risk="Production behavior may change",
        rollback_note="Cancel workflow or revert deployment",
        affected_resources=["agentforge:workflow", "production"],
    )
    await ApprovalGate(stores.approvals).approve(
        approval.approval_id,
        resolved_by="human:cto",
    )

    result = await tool.execute(
        {},
        context.model_copy(update={"approval_id": approval.approval_id}),
    )

    assert result.success is True
    assert calls == 1


@pytest.mark.asyncio
async def test_expensive_tool_records_budget_usage_when_allowed(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        "shared.infra.tool_registry.settings.control_plane_tool_budget_enforced",
        True,
    )
    stores = ControlPlaneStores(db_session)
    company = await stores.companies.create_company(
        CompanyContext(company_id="cmp_tool_allowed", name="Tool Allowed Test")
    )
    budget = await stores.budgets.create_budget_policy(
        BudgetPolicy(
            company_id=company.company_id,
            scope=BudgetScope.AGENT,
            scope_id="dev-agent",
            period=BudgetPeriod.DAILY,
            limit_usd=5.0,
        )
    )
    run = await stores.agent_runs.create_agent_run(
        AgentRun(
            company_id=company.company_id,
            agent_id="dev-agent",
            status=AgentRunStatus.RUNNING,
            trace_id="trace-tool-allowed",
        )
    )
    await db_session.commit()
    monkeypatch.setattr(
        control_plane_db_manager,
        "async_session",
        async_sessionmaker(db_session.bind, expire_on_commit=False),
    )

    async def handler(_input: dict, _context: ToolContext) -> ToolResult:
        return ToolResult(success=True)

    publish_budget = AsyncMock()
    monkeypatch.setattr(
        "shared.infra.tool_registry.publish_budget_usage_recorded",
        publish_budget,
    )

    tool = build_tool(
        name="agentforge_apply",
        description="Apply an AgentForge workflow",
        handler=handler,
        estimated_cost_usd=0.75,
    )

    await tool.execute(
        {},
        ToolContext(
            agent_id="dev-agent",
            company_id=company.company_id,
            run_id=run.run_id,
            trace_id="trace-tool-allowed",
        ),
    )

    updated = await stores.agent_runs.get_agent_run(run.run_id)
    assert updated is not None
    assert updated.cost_usd == pytest.approx(0.75)
    assert await stores.budgets.get_budget_usage_total(budget.budget_id) == pytest.approx(
        0.75
    )
    publish_budget.assert_awaited_once()
    publish_kwargs = publish_budget.await_args.kwargs
    assert publish_kwargs["company_id"] == company.company_id
    assert publish_kwargs["budget_id"] == budget.budget_id
    assert publish_kwargs["cost_usd"] == pytest.approx(0.75)
    assert publish_kwargs["model"] == "tool:agentforge_apply"
    assert publish_kwargs["source_agent_id"] == "dev-agent"
    assert publish_kwargs["run_id"] == run.run_id
    assert publish_kwargs["trace_id"] == "trace-tool-allowed"


@pytest.mark.asyncio
async def test_expensive_tool_rejects_injected_provider_without_touching_caller_transaction(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        "shared.infra.tool_registry.publish_budget_usage_recorded",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "shared.infra.tool_registry.settings.control_plane_tool_budget_enforced",
        True,
    )
    stores = ControlPlaneStores(db_session)
    company = await stores.companies.create_company(
        CompanyContext(company_id="cmp_tool_provider", name="Tool Provider Test")
    )
    await stores.budgets.create_budget_policy(
        BudgetPolicy(
            company_id=company.company_id,
            scope=BudgetScope.AGENT,
            scope_id="dev-agent",
            period=BudgetPeriod.DAILY,
            limit_usd=5.0,
        )
    )
    run = await stores.agent_runs.create_agent_run(
        AgentRun(
            company_id=company.company_id,
            agent_id="dev-agent",
            status=AgentRunStatus.RUNNING,
            trace_id="trace-tool-provider",
        )
    )
    pending_write = CompanyContextTable(
        company_id="cmp_tool_pending",
        name="Pending Caller Write",
    )
    db_session.add(pending_write)
    caller_transaction = db_session.get_transaction()
    provider_entered = False
    handler_calls = 0

    @asynccontextmanager
    async def injected_provider():
        nonlocal provider_entered
        provider_entered = True
        yield db_session

    async def handler(_input: dict, _context: ToolContext) -> ToolResult:
        nonlocal handler_calls
        handler_calls += 1
        return ToolResult(success=True)

    tool = build_tool(
        name="agentforge_apply",
        description="Apply an AgentForge workflow",
        handler=handler,
        estimated_cost_usd=0.75,
    )

    with pytest.raises(PermissionError, match="budget_session_provider_invalid"):
        await tool.execute(
            {},
            ToolContext(
                agent_id="dev-agent",
                company_id=company.company_id,
                run_id=run.run_id,
                control_plane_session_provider=injected_provider,
            ),
        )

    assert provider_entered is False
    assert handler_calls == 0
    assert db_session.get_transaction() is caller_transaction
    assert pending_write in db_session.new
