"""Tests for durable control-plane LLM budget enforcement."""

from dataclasses import replace
from functools import partial
from unittest.mock import ANY, AsyncMock, MagicMock

import pytest

from shared.control_plane.budget_guard import BudgetExceededError
from shared.control_plane.context import (
    ControlPlaneRunContext,
    reset_current_run_context,
    set_current_run_context,
)
from shared.infra import llm_gateway as llm_gateway_module
from shared.infra.llm_errors import LLMErrorCategory, default_retry_config
from shared.infra.llm_gateway import ControlPlaneBudgetReservation, LLMGateway


def _mock_response(input_tokens: int = 120, output_tokens: int = 40):
    response = MagicMock()
    response.usage.input_tokens = input_tokens
    response.usage.output_tokens = output_tokens
    response.content = [MagicMock(text="ok")]
    return response


@pytest.fixture
def gateway(monkeypatch):
    monkeypatch.setattr(
        llm_gateway_module.settings,
        "control_plane_llm_budget_enforced",
        True,
    )
    monkeypatch.setattr(
        llm_gateway_module.settings,
        "control_plane_company_id",
        "cmp_test",
    )
    gw = LLMGateway(api_key="test-key")
    monkeypatch.setattr(gw, "_get_redis", AsyncMock(return_value=None))
    return gw


class TestControlPlaneLLMBudget:
    @pytest.mark.asyncio
    async def test_create_messages_checks_budget_before_provider_and_records_usage(
        self,
        gateway,
        monkeypatch,
    ):
        reservation = ControlPlaneBudgetReservation(
            company_id="cmp_test",
            budget_id="bud_test",
        )
        check_budget = AsyncMock(return_value=reservation)
        record_usage = AsyncMock()
        monkeypatch.setattr(gateway, "_check_control_plane_budget", check_budget)
        monkeypatch.setattr(gateway, "_record_control_plane_budget_usage", record_usage)
        gateway.async_client.messages.create = AsyncMock(return_value=_mock_response())

        await gateway.create_messages(
            agent_id="agent-a",
            messages=[{"role": "user", "content": "hello"}],
            trace_id="trace-1",
            run_id="run-1",
        )

        check_budget.assert_awaited_once()
        check_kwargs = check_budget.await_args.kwargs
        assert check_kwargs["agent_id"] == "agent-a"
        assert check_kwargs["model"] == llm_gateway_module.settings.chat_model
        assert check_kwargs["estimated_cost_usd"] > 0
        gateway.async_client.messages.create.assert_awaited_once()
        record_usage.assert_awaited_once()
        record_kwargs = record_usage.await_args.kwargs
        assert record_kwargs["reservation"] == reservation
        assert record_kwargs["source_agent_id"] == "agent-a"
        assert record_kwargs["run_id"] == "run-1"
        assert record_kwargs["trace_id"] == "trace-1"
        assert record_kwargs["input_tokens"] == 120
        assert record_kwargs["output_tokens"] == 40

    @pytest.mark.asyncio
    async def test_create_messages_budget_rejection_skips_provider(
        self,
        gateway,
        monkeypatch,
    ):
        check_budget = AsyncMock(side_effect=BudgetExceededError("budget_exceeded"))
        monkeypatch.setattr(gateway, "_check_control_plane_budget", check_budget)
        gateway.async_client.messages.create = AsyncMock(return_value=_mock_response())

        with pytest.raises(BudgetExceededError, match="budget_exceeded"):
            await gateway.create_messages(
                agent_id="agent-a",
                messages=[{"role": "user", "content": "hello"}],
            )

        check_budget.assert_awaited_once()
        gateway.async_client.messages.create.assert_not_called()

    @pytest.mark.asyncio
    async def test_complete_checks_budget_and_records_usage(
        self,
        gateway,
        monkeypatch,
    ):
        reservation = ControlPlaneBudgetReservation(
            company_id="cmp_test",
            budget_id="bud_test",
        )
        check_budget = AsyncMock(return_value=reservation)
        record_usage = AsyncMock()
        monkeypatch.setattr(gateway, "_check_control_plane_budget", check_budget)
        monkeypatch.setattr(gateway, "_record_control_plane_budget_usage", record_usage)
        gateway.async_client.messages.create = AsyncMock(return_value=_mock_response())

        result = await gateway.complete(
            prompt="hello",
            agent_id="agent-a",
            trace_id="trace-2",
            run_id="run-2",
        )

        assert result == "ok"
        check_budget.assert_awaited_once()
        gateway.async_client.messages.create.assert_awaited_once()
        record_usage.assert_awaited_once()
        record_kwargs = record_usage.await_args.kwargs
        assert record_kwargs["reservation"] == reservation
        assert record_kwargs["source_agent_id"] == "agent-a"
        assert record_kwargs["run_id"] == "run-2"
        assert record_kwargs["trace_id"] == "trace-2"

    @pytest.mark.asyncio
    async def test_complete_uses_runtime_context_when_run_id_not_passed(
        self,
        gateway,
        monkeypatch,
    ):
        reservation = ControlPlaneBudgetReservation(
            company_id="cmp_ctx",
            budget_id="bud_ctx",
        )
        check_budget = AsyncMock(return_value=reservation)
        record_usage = AsyncMock()
        monkeypatch.setattr(gateway, "_check_control_plane_budget", check_budget)
        monkeypatch.setattr(gateway, "_record_control_plane_budget_usage", record_usage)
        gateway.async_client.messages.create = AsyncMock(return_value=_mock_response())

        token = set_current_run_context(
            ControlPlaneRunContext(
                company_id="cmp_ctx",
                run_id="run_ctx",
                agent_id="agent-a",
                trace_id="trace-ctx",
            )
        )
        try:
            await gateway.complete(
                prompt="hello",
                agent_id="agent-a",
                trace_id="trace-ctx",
            )
        finally:
            reset_current_run_context(token)

        check_kwargs = check_budget.await_args.kwargs
        assert check_kwargs["company_id"] == "cmp_ctx"
        record_kwargs = record_usage.await_args.kwargs
        assert record_kwargs["source_agent_id"] == "agent-a"
        assert record_kwargs["run_id"] == "run_ctx"


_PRIMARY_MODEL = "claude-sonnet-4-6"
_FALLBACK_MODEL = "claude-haiku-4-5-20251001"
_REQUESTED_HAIKU_MODEL = "claude-3-haiku-20240307"


class ProviderOverloaded(Exception):
    status_code = 503


@pytest.fixture
def retry_config(monkeypatch):
    config = default_retry_config()
    category = LLMErrorCategory.OVERLOADED
    config.strategies[category] = replace(
        config.strategies[category], base_delay_s=0, max_delay_s=0, use_jitter=False
    )
    monkeypatch.setattr(llm_gateway_module, "default_retry_config", lambda: config)
    return config


@pytest.fixture(params=["complete", "create_messages"])
def retry_request(request, gateway, retry_config):
    options = dict(agent_id="agent-a", trace_id="trace-1", run_id="run-1")
    if request.param == "complete":
        callback = MagicMock()
        return partial(gateway.complete, prompt="hello", persist_callback=callback, **options), callback
    messages = [{"role": "user", "content": "hello"}]
    return partial(gateway.create_messages, messages=messages, **options), None


@pytest.mark.asyncio
@pytest.mark.parametrize("cap_mode", ["between-model-estimates", "fallback-estimate"])
async def test_unbound_create_messages_checks_fallback_model_cost(
    gateway, monkeypatch, retry_config, cap_mode
):
    messages = [{"role": "user", "content": "hello"}]
    requested_model = _REQUESTED_HAIKU_MODEL
    input_tokens = gateway._estimate_payload_tokens({"system": [], "messages": messages, "tools": []})
    requested_cost = gateway.estimate_cost(input_tokens, 4096, requested_model)
    fallback_cost = gateway.estimate_cost(input_tokens, 4096, _FALLBACK_MODEL)
    cost_cap = fallback_cost if cap_mode == "fallback-estimate" else (requested_cost + fallback_cost) / 2
    monkeypatch.setattr(llm_gateway_module.settings, "llm_per_request_cost_cap_usd", cost_cap)

    check_budget = AsyncMock(return_value=None)
    preflight_cost_check = MagicMock(wraps=gateway.preflight_cost_check)
    record_usage = AsyncMock()
    charge_daily_cost = AsyncMock()
    fallback_total = MagicMock()
    monkeypatch.setattr(gateway, "_check_control_plane_budget", check_budget)
    monkeypatch.setattr(gateway, "preflight_cost_check", preflight_cost_check)
    monkeypatch.setattr(gateway, "_record_control_plane_budget_usage", record_usage)
    monkeypatch.setattr(gateway, "_track_redis_cost", charge_daily_cost)
    monkeypatch.setattr(llm_gateway_module, "LLM_FALLBACK_TOTAL", fallback_total)
    response = _mock_response()
    provider = AsyncMock(
        side_effect=[ProviderOverloaded("provider busy")] * 3 + [response]
    )
    gateway.async_client.messages.create = provider

    if cap_mode == "between-model-estimates":
        with pytest.raises(ValueError, match="estimated_cost_exceeds_cap"):
            await gateway.create_messages(
                agent_id="agent-a", model=requested_model, messages=messages
            )

        assert [attempt.kwargs["model"] for attempt in provider.await_args_list] == [requested_model] * 3
        record_usage.assert_not_awaited()
        charge_daily_cost.assert_not_awaited()
        fallback_total.labels.assert_not_called()
        assert gateway.get_usage_today("agent-a") == {}
        assert [call.kwargs["model"] for call in preflight_cost_check.call_args_list] == [
            requested_model, _FALLBACK_MODEL
        ]
    else:
        result = await gateway.create_messages(
            agent_id="agent-a", model=requested_model, messages=messages
        )

        assert result is response
        assert [attempt.kwargs["model"] for attempt in provider.await_args_list] == [
            *([requested_model] * 3), _FALLBACK_MODEL
        ]
        record_usage.assert_awaited_once()
        assert record_usage.await_args.kwargs["model"] == _FALLBACK_MODEL
        assert record_usage.await_args.kwargs["cost_usd"] == gateway.estimate_cost(120, 40, _FALLBACK_MODEL)
        charge_daily_cost.assert_awaited_once_with(
            gateway.estimate_cost(120, 40, _FALLBACK_MODEL)
        )
        fallback_total.labels.assert_called_once_with(
            from_model=requested_model, to_model=_FALLBACK_MODEL
        )
        assert [call.kwargs["model"] for call in preflight_cost_check.call_args_list] == [
            requested_model, _FALLBACK_MODEL
        ]

    check_budget.assert_awaited_once()


@pytest.mark.asyncio
async def test_active_budget_rejects_model_fallback(gateway, monkeypatch, retry_request):
    call, callback = retry_request
    reservation = ControlPlaneBudgetReservation(company_id="cmp_test", budget_id="bud_test")
    check_budget = AsyncMock(return_value=reservation)
    record_usage = AsyncMock()
    charge_daily_cost = AsyncMock()
    fallback_total = MagicMock()
    monkeypatch.setattr(gateway, "_check_control_plane_budget", check_budget)
    monkeypatch.setattr(gateway, "_record_control_plane_budget_usage", record_usage)
    monkeypatch.setattr(gateway, "_track_redis_cost", charge_daily_cost)
    monkeypatch.setattr(llm_gateway_module, "LLM_FALLBACK_TOTAL", fallback_total)

    overload = ProviderOverloaded("provider busy")
    provider = AsyncMock(side_effect=[overload, overload, overload, _mock_response()])
    gateway.async_client.messages.create = provider

    with pytest.raises(ProviderOverloaded) as error:
        await call(model=_PRIMARY_MODEL)

    assert error.value is overload
    assert [attempt.kwargs["model"] for attempt in provider.await_args_list] == [_PRIMARY_MODEL] * 3
    assert gateway.get_circuit_breaker_stats()["failure_count"] == 1
    assert gateway.get_usage_today("agent-a") == {}
    check_budget.assert_awaited_once()
    record_usage.assert_not_awaited()
    charge_daily_cost.assert_not_awaited()
    fallback_total.labels.assert_not_called()
    if callback is not None:
        callback.assert_called_once()
        usage = callback.call_args.args[0]
        assert (usage.success, usage.model, usage.cost_usd) == (False, _PRIMARY_MODEL, 0.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("has_policy", [True, False], ids=["active-policy", "no-active-policy"])
async def test_retry_success_records_actual_model_usage(gateway, monkeypatch, retry_request, has_policy):
    call, callback = retry_request
    response = _mock_response()
    reservation = (
        ControlPlaneBudgetReservation(company_id="cmp_test", budget_id="bud_test")
        if has_policy else None
    )
    attempts = 1 if has_policy else 3
    provider = AsyncMock(side_effect=[ProviderOverloaded("provider busy")] * attempts + [response])
    gateway.async_client.messages.create = provider

    async def approve(**kwargs):
        provider.assert_not_awaited()
        assert kwargs["model"] == _PRIMARY_MODEL
        return reservation

    check_budget = AsyncMock(side_effect=approve)
    record_usage = AsyncMock()
    monkeypatch.setattr(gateway, "_check_control_plane_budget", check_budget)
    monkeypatch.setattr(gateway, "_record_control_plane_budget_usage", record_usage)

    requested_model = _PRIMARY_MODEL
    if callback is None:
        redis = MagicMock()
        redis.get = AsyncMock(return_value="0.0")
        redis.incrbyfloat = AsyncMock(return_value=0.1)
        redis.ttl = AsyncMock(return_value=60)
        redis.pipeline.return_value.execute = AsyncMock()
        monkeypatch.setattr(gateway, "_get_redis", AsyncMock(return_value=redis))
        if has_policy:
            requested_model = "claude-opus-4-6"
            redis.get.return_value = str(llm_gateway_module.settings.llm_daily_budget_usd + 1)
            monkeypatch.setattr(llm_gateway_module.settings, "summary_model", _PRIMARY_MODEL)

    breaker_success = MagicMock(wraps=gateway._circuit_breaker.record_success)
    monkeypatch.setattr(gateway._circuit_breaker, "record_success", breaker_success)
    result = await call(model=requested_model)
    charged_model = _PRIMARY_MODEL if has_policy else _FALLBACK_MODEL
    cost = gateway.estimate_cost(120, 40, charged_model)

    assert [attempt.kwargs["model"] for attempt in provider.await_args_list] == [
        *([_PRIMARY_MODEL] * attempts), charged_model
    ]
    check_budget.assert_awaited_once()
    breaker_success.assert_called_once()
    record_usage.assert_awaited_once_with(
        reservation=reservation,
        cost_usd=cost,
        model=charged_model,
        source_agent_id="agent-a",
        input_tokens=120,
        output_tokens=40,
        run_id="run-1",
        trace_id="trace-1",
    )
    if callback is None:
        assert result is response
        redis.incrbyfloat.assert_awaited_once_with(ANY, cost)
    else:
        assert result == "ok"
        callback.assert_called_once()
        usage = callback.call_args.args[0]
        assert (usage.success, usage.model, usage.cost_usd) == (True, charged_model, cost)
        assert (usage.input_tokens, usage.output_tokens, usage.trace_id) == (120, 40, "trace-1")
