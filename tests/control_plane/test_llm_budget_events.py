"""LLM budget usage and dispatch evidence tests."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shared.control_plane.budget_guard import BudgetExceededError
from shared.control_plane.database import control_plane_db_manager
from shared.control_plane.models import BudgetPeriod, BudgetPolicy, BudgetScope, CompanyContext
from shared.control_plane.store_factory import ControlPlaneStores
from shared.control_plane.tables import BudgetHoldTable
from shared.infra import llm_gateway as llm_gateway_module
from shared.infra.llm_errors import LLMErrorCategory, RetryStrategy, default_retry_config
from shared.infra.llm_gateway import LLMGateway
from shared.schemas.event import EventTypes

pytestmark = pytest.mark.asyncio

COMPANY = "cmp_llm_event"
AGENT = "agent-a"
MODEL = "anthropic/claude-sonnet-4-20250514"
GPT5_MODEL = "openai/gpt-5-mini"
TRACE = "trace-llm-budget"
COST_USD = 0.00075


@pytest.fixture
def primary_sessions(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch):
    sessions = async_sessionmaker(db_session.bind, expire_on_commit=False)
    monkeypatch.setattr(control_plane_db_manager, "async_session", sessions)
    monkeypatch.setattr(control_plane_db_manager, "session", sessions.begin)
    return sessions


@pytest.fixture
def gateway(monkeypatch: pytest.MonkeyPatch) -> LLMGateway:
    settings = llm_gateway_module.settings
    monkeypatch.setattr(settings, "control_plane_llm_budget_enforced", True)
    monkeypatch.setattr(settings, "llm_per_request_cost_cap_usd", 0.01)
    monkeypatch.setattr(settings, "litellm_api_base", "")
    gateway = LLMGateway(api_key="synthetic-test")
    monkeypatch.setattr(gateway, "_get_redis", AsyncMock(return_value=None))
    return gateway


@pytest.fixture
def publish_budget(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    publish = AsyncMock()
    monkeypatch.setattr(llm_gateway_module, "publish_budget_usage_recorded", publish)
    return publish


@pytest.fixture
def immediate_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    config = default_retry_config()
    config.strategies[LLMErrorCategory.OVERLOADED] = RetryStrategy(
        max_attempts=2,
        base_delay_s=0,
        max_delay_s=0,
        use_jitter=False,
        fallback_model="anthropic/claude-3-haiku-20240307",
    )
    monkeypatch.setattr(llm_gateway_module, "default_retry_config", lambda: config)


class ProviderOverloaded(Exception):
    status_code = 503


def _policy(limit_usd: float) -> BudgetPolicy:
    return BudgetPolicy(
        company_id=COMPANY,
        scope=BudgetScope.AGENT,
        scope_id=AGENT,
        period=BudgetPeriod.DAILY,
        limit_usd=limit_usd,
    )


async def _seed_budget(db_session: AsyncSession, limit_usd: float = 5.0) -> BudgetPolicy:
    stores = ControlPlaneStores(db_session)
    await stores.companies.create_company(CompanyContext(company_id=COMPANY, name="LLM Event Test"))
    budget = await stores.budgets.create_budget_policy(_policy(limit_usd))
    await db_session.commit()
    return budget


def _response(input_tokens: int = 100, output_tokens: int = 30, *, reported: bool = True):
    return SimpleNamespace(
        content=[SimpleNamespace(type="text", text="ok")],
        usage=SimpleNamespace(
            input_tokens=input_tokens, output_tokens=output_tokens, reported=reported
        ),
        stop_reason="end_turn",
    )


async def _call(gateway: LLMGateway, method: str, **overrides):
    kwargs = dict(
        agent_id=AGENT,
        company_id=COMPANY,
        model=MODEL,
        max_tokens=50,
        budget_scope=BudgetScope.AGENT.value,
        budget_period=BudgetPeriod.DAILY.value,
        trace_id=TRACE,
    )
    kwargs.update(overrides)
    if method == "complete":
        return await gateway.complete("hello", **kwargs)
    return await gateway.create_messages(messages=[{"role": "user", "content": "hello"}], **kwargs)


async def test_llm_budget_usage_recording_publishes_event(
    db_session,
    primary_sessions,
    gateway,
    publish_budget,
    monkeypatch,
):
    budget = await _seed_budget(db_session)
    provider = AsyncMock(return_value=_response())
    monkeypatch.setattr(gateway, "_litellm_messages_create", provider)

    assert await _call(gateway, "complete") == "ok"
    provider.assert_awaited_once()
    async with primary_sessions() as reader:
        budgets = ControlPlaneStores(reader).budgets
        (usage,) = await budgets.list_budget_usage(company_id=COMPANY)
        assert await budgets.get_budget_usage_total(budget.budget_id) == pytest.approx(COST_USD)

    publish_budget.assert_awaited_once()
    publish_kwargs = publish_budget.await_args.kwargs
    assert publish_kwargs["company_id"] == COMPANY
    assert publish_kwargs["budget_id"] == budget.budget_id
    assert publish_kwargs["usage_id"] == usage.usage_id
    assert publish_kwargs["cost_usd"] == pytest.approx(COST_USD)
    assert publish_kwargs["source_agent_id"] == AGENT
    assert publish_kwargs["input_tokens"] == 100
    assert publish_kwargs["output_tokens"] == 30
    assert publish_kwargs["trace_id"] == TRACE


@pytest.mark.parametrize(
    ("method", "model", "temperature", "api_key", "timeout", "extra_kwargs"),
    [
        pytest.param(method, GPT5_MODEL, temperature, api_key, timeout, {}, id=f"{case}-{method}")
        for method in ("complete", "create_messages")
        for case, temperature, api_key, timeout in (
            ("unsupported-temperature", 0, "synthetic-test", 60),
            ("missing-credential", 1, "", 60),
            ("zero-timeout", 1, "synthetic-test", 0),
            ("infinite-timeout", 1, "synthetic-test", float("inf")),
        )
    ]
    + [
        pytest.param(
            "create_messages", GPT5_MODEL, 1, "synthetic-test", 60,
            {"tools": [{"description": "malformed"}]}, id="malformed-tools",
        ),
        pytest.param(
            "create_messages", "gemini/gemini-2.5-flash", float("inf"), "synthetic-test", 60, {},
            id="gemini-infinite-temperature",
        ),
        pytest.param(
            "create_messages", MODEL, float("nan"), "synthetic-test", 60, {},
            id="claude-nan-temperature",
        ),
    ],
)
async def test_llm_rejects_invalid_funded_request_before_commit(
    db_session,
    primary_sessions,
    gateway,
    publish_budget,
    monkeypatch,
    method,
    model,
    temperature,
    api_key,
    timeout,
    extra_kwargs,
):
    await _seed_budget(db_session)
    monkeypatch.setenv("OPENAI_API_KEY", "")
    monkeypatch.setattr(gateway, "_explicit_api_key", api_key)
    monkeypatch.setattr(gateway, "_provider_api_keys", {"openai": ""})
    gateway.timeout = timeout

    def dispatch_without_network(create_kwargs):
        # Keep local request conversion active if dispatch occurs.
        gateway._litellm_kwargs(create_kwargs)
        return _response()

    dispatch = AsyncMock(side_effect=dispatch_without_network)
    monkeypatch.setattr(gateway, "_litellm_messages_create", dispatch)
    circuit_stats = gateway.get_circuit_breaker_stats()
    commits = []

    def record_commit(connection):
        commits.append(connection)

    engine = db_session.bind.sync_engine
    event.listen(engine, "commit", record_commit)
    try:
        with pytest.raises(PermissionError):
            await _call(gateway, method, model=model, temperature=temperature, **extra_kwargs)
    finally:
        event.remove(engine, "commit", record_commit)

    assert commits == []
    dispatch.assert_not_called()
    publish_budget.assert_not_called()
    assert gateway.get_circuit_breaker_stats() == circuit_stats
    async with primary_sessions() as reader:
        stores = ControlPlaneStores(reader)
        assert (await reader.scalars(select(BudgetHoldTable))).all() == []
        assert await stores.budgets.list_budget_usage(company_id=COMPANY) == []
        assert await stores.event_outbox.list_pending() == []


@pytest.mark.parametrize("method", ["complete", "create_messages"])
async def test_llm_dispatches_funded_gpt5_with_temperature_one(
    db_session,
    primary_sessions,
    gateway,
    publish_budget,
    monkeypatch,
    method,
):
    await _seed_budget(db_session)
    response = _response()
    provider = AsyncMock(return_value=response)
    monkeypatch.setattr(gateway, "_litellm_messages_create", provider)

    result = await _call(gateway, method, model=GPT5_MODEL, temperature=1)

    assert result == ("ok" if method == "complete" else response)
    provider.assert_awaited_once()
    request = provider.await_args.args[0]
    assert (request["model"], request["temperature"]) == (GPT5_MODEL, 1)


@pytest.mark.parametrize("method", ["complete", "create_messages"])
async def test_llm_retry_settles_only_its_own_committed_hold(
    db_session,
    primary_sessions,
    gateway,
    publish_budget,
    immediate_retries,
    monkeypatch,
    method,
):
    budget = await _seed_budget(db_session)
    response = _response()
    models = []
    holds_at_dispatch = []

    async def dispatch(kwargs):
        models.append(kwargs["model"])
        async with primary_sessions() as reader:
            holds_at_dispatch.append(set(await reader.scalars(select(BudgetHoldTable.attempt_id))))
        if len(models) == 1:
            raise ProviderOverloaded("provider busy")
        return response

    monkeypatch.setattr(gateway, "_litellm_messages_create", dispatch)

    assert await _call(gateway, method) == ("ok" if method == "complete" else response)
    assert models == [MODEL, MODEL]
    first_dispatch, second_dispatch = holds_at_dispatch
    assert len(first_dispatch) == 1, "First dispatch must see one committed hold"
    assert len(second_dispatch) == 2, "Retry must see both committed holds"
    assert first_dispatch < second_dispatch
    (first_attempt,) = first_dispatch
    (second_attempt,) = second_dispatch - first_dispatch
    async with primary_sessions() as reader:
        holds = {hold.attempt_id: hold for hold in await reader.scalars(select(BudgetHoldTable))}
        assert set(holds) == second_dispatch
        stores = ControlPlaneStores(reader)
        (usage,) = await stores.budgets.list_budget_usage(company_id=COMPANY)
        (event,) = await stores.event_outbox.list_pending()
        (audit,) = await stores.audit_events.list_audit_events(
            company_id=COMPANY, target_type="budget_usage"
        )

    assert holds[first_attempt].state == "open"
    assert holds[first_attempt].usage_id is None
    assert holds[second_attempt].state == "charged"
    assert holds[second_attempt].usage_id == usage.usage_id
    assert all(
        hold.budget_id == budget.budget_id and hold.model == MODEL for hold in holds.values()
    )
    assert usage.cost_usd == pytest.approx(COST_USD)
    assert usage.metadata["attempt_id"] == second_attempt
    assert usage.metadata["cost_is_estimate"] is True
    assert event.event_type == audit.action == EventTypes.BUDGET_USAGE_RECORDED
    assert event.payload["target_id"] == audit.target_id == usage.usage_id
    publish_budget.assert_awaited_once()
    assert publish_budget.await_args.kwargs["usage_id"] == usage.usage_id


@pytest.mark.parametrize("method", ["complete", "create_messages"])
@pytest.mark.parametrize("reason", ["budget_exceeded", "budget_hold_policy_changed"])
async def test_llm_retry_admission_denial_prevents_second_dispatch(
    db_session,
    primary_sessions,
    gateway,
    publish_budget,
    immediate_retries,
    monkeypatch,
    method,
    reason,
):
    budget = await _seed_budget(db_session, limit_usd=0.001 if reason == "budget_exceeded" else 5.0)
    models = []

    async def dispatch(kwargs):
        models.append(kwargs["model"])
        if len(models) > 1:
            return _response()
        if reason == "budget_hold_policy_changed":
            async with primary_sessions.begin() as writer:
                budgets = ControlPlaneStores(writer).budgets
                await budgets.update_budget_policy(budget.budget_id, status="paused")
                await budgets.create_budget_policy(_policy(5.0))
        raise ProviderOverloaded("provider busy")

    monkeypatch.setattr(gateway, "_litellm_messages_create", dispatch)

    with pytest.raises(BudgetExceededError, match=reason):
        await _call(gateway, method)

    assert models == [MODEL]
    async with primary_sessions() as reader:
        stores = ControlPlaneStores(reader)
        (hold,) = await reader.scalars(select(BudgetHoldTable))
        assert (hold.budget_id, hold.state, hold.usage_id) == (budget.budget_id, "open", None)
        assert await stores.budgets.list_budget_usage(company_id=COMPANY) == []
        assert await stores.event_outbox.list_pending() == []
    publish_budget.assert_not_awaited()


@pytest.mark.parametrize("method", ["complete", "create_messages"])
async def test_llm_exhausted_funded_retries_never_use_fallback(
    db_session,
    primary_sessions,
    gateway,
    publish_budget,
    immediate_retries,
    monkeypatch,
    method,
):
    await _seed_budget(db_session)
    models = []

    async def dispatch(kwargs):
        models.append(kwargs["model"])
        raise ProviderOverloaded("provider busy")

    monkeypatch.setattr(gateway, "_litellm_messages_create", dispatch)

    with pytest.raises(ProviderOverloaded):
        await _call(gateway, method)

    assert models == [MODEL, MODEL]
    async with primary_sessions() as reader:
        holds = (await reader.scalars(select(BudgetHoldTable))).all()
        assert [(hold.model, hold.state) for hold in holds] == [(MODEL, "open"), (MODEL, "open")]
        assert await ControlPlaneStores(reader).budgets.list_budget_usage(company_id=COMPANY) == []
    publish_budget.assert_not_awaited()


@pytest.mark.parametrize("method", ["complete", "create_messages"])
@pytest.mark.parametrize(
    ("input_tokens", "reported"),
    [(0, False), (100, False), (0, True)],
    ids=["missing-usage", "partial-usage", "explicit-zero"],
)
async def test_llm_charges_only_reported_usage(
    db_session,
    primary_sessions,
    gateway,
    publish_budget,
    monkeypatch,
    method,
    input_tokens,
    reported,
):
    budget = await _seed_budget(db_session)
    response = _response(input_tokens, 0, reported=reported)
    provider = AsyncMock(return_value=response)
    monkeypatch.setattr(gateway, "_litellm_messages_create", provider)

    assert await _call(gateway, method) == ("ok" if method == "complete" else response)
    provider.assert_awaited_once()
    async with primary_sessions() as reader:
        stores = ControlPlaneStores(reader)
        usage = await stores.budgets.list_budget_usage(company_id=COMPANY)
        pending = await stores.event_outbox.list_pending()
        holds = (await reader.scalars(select(BudgetHoldTable))).all()

    if not reported:
        assert usage == []
        assert pending == []
        (hold,) = holds
        assert (hold.budget_id, hold.state, hold.usage_id) == (budget.budget_id, "open", None)
        publish_budget.assert_not_awaited()
    else:
        (charge,) = usage
        assert (charge.cost_usd, charge.input_tokens, charge.output_tokens) == (0, 0, 0)
        assert len(holds) == 1, "Explicit zero must settle one committed hold"
        (hold,) = holds
        assert (hold.budget_id, hold.state, hold.usage_id) == (
            budget.budget_id,
            "charged",
            charge.usage_id,
        )
        (event,) = pending
        assert event.event_type == EventTypes.BUDGET_USAGE_RECORDED
        assert event.payload["target_id"] == charge.usage_id
        publish_budget.assert_awaited_once()
        assert publish_budget.await_args.kwargs["usage_id"] == charge.usage_id
