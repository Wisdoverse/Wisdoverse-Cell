"""Tests for durable control-plane LLM budget enforcement."""

from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from math import nextafter
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, create_autospec

import pytest

from shared.control_plane.budget_guard import BudgetExceededError
from shared.control_plane.context import (
    ControlPlaneRunContext,
    reset_current_run_context,
    set_current_run_context,
)
from shared.control_plane.domain.budget_hold import BudgetHold
from shared.control_plane.paid_attempt import PaidAttempt
from shared.infra import llm_gateway as llm_gateway_module
from shared.infra.llm_errors import LLMErrorCategory, default_retry_config
from shared.infra.llm_gateway import LLMGateway


def _mock_response(input_tokens: int = 120, output_tokens: int = 40):
    return SimpleNamespace(
        usage=SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens),
        content=[SimpleNamespace(type="text", text="ok")],
    )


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


@pytest.fixture
def metering(monkeypatch):
    reserve = create_autospec(PaidAttempt.reserve, return_value=None)
    record = create_autospec(PaidAttempt.record)
    monkeypatch.setattr(PaidAttempt, "reserve", reserve)
    monkeypatch.setattr(PaidAttempt, "record", record)
    return reserve, record


def _hold(owner, *, model, estimated_cost_usd, attempt_id="attempt-1", **kwargs):
    return BudgetHold(
        attempt_id=attempt_id,
        company_id=owner.company_id,
        budget_id="bud_test",
        estimated_cost_usd=estimated_cost_usd,
        model=model,
        source_agent_id=owner.source_agent_id,
        run_id=owner.run_id,
        trace_id=owner.trace_id,
        created_at=datetime.now(UTC),
    )


@pytest.mark.asyncio
async def test_gateway_checks_budget_before_provider_and_records_usage(
    gateway, metering, retry_request,
):
    invoke, callback = retry_request
    reserve, record = metering

    async def approved(*, model, **kwargs):
        reserve.assert_awaited_once()
        assert kwargs["_budget_bound"] is True
        assert model == "claude-sonnet-4-6"
        return _mock_response()

    gateway.async_client.messages.create = AsyncMock(side_effect=approved)
    reserve.side_effect = _hold

    await invoke(model="claude-sonnet-4-6")

    owner = reserve.await_args.args[0]
    assert (owner.company_id, owner.source_agent_id, owner.run_id, owner.trace_id) == (
        "cmp_test", "agent-a", "run-1", "trace-1",
    )
    assert reserve.await_args.kwargs["estimated_cost_usd"] > 0
    validate_route = reserve.await_args.kwargs["validate_route"]
    validate_route("claude-sonnet-4-6")
    with pytest.raises(PermissionError, match="budget_route_unsupported"):
        validate_route("openai/gpt-5-mini")
    gateway.async_client.messages.create.assert_awaited_once()
    record.assert_awaited_once_with(
        owner, hold=ANY, cost_usd=gateway.estimate_cost(120, 40, "claude-sonnet-4-6"),
        input_tokens=120, output_tokens=40, publish=llm_gateway_module.publish_budget_usage_recorded,
    )
    assert record.await_args.kwargs["hold"].budget_id == "bud_test"
    if callback is not None:
        assert callback.call_args.args[0].task_type == "general"


@pytest.mark.asyncio
async def test_create_messages_budget_rejection_skips_provider(gateway, metering):
    reserve, record = metering
    reserve.side_effect = BudgetExceededError("budget_exceeded")
    gateway.async_client.messages.create = AsyncMock(return_value=_mock_response())

    with pytest.raises(BudgetExceededError, match="budget_exceeded"):
        await gateway.create_messages(
            agent_id="agent-a",
            messages=[{"role": "user", "content": "hello"}],
        )

    reserve.assert_awaited_once()
    gateway.async_client.messages.create.assert_not_awaited()
    record.assert_not_awaited()
    assert gateway.get_circuit_breaker_stats()["failure_count"] == 0


@pytest.mark.asyncio
async def test_complete_uses_runtime_context_when_run_id_not_passed(gateway, metering):
    reserve, record = metering
    reserve.side_effect = _hold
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
        assert await gateway.complete(prompt="hello", agent_id="agent-a") == "ok"
    finally:
        reset_current_run_context(token)

    owner = reserve.await_args.args[0]
    assert (owner.company_id, owner.source_agent_id, owner.run_id, owner.trace_id) == (
        "cmp_ctx", "agent-a", "run_ctx", "trace-ctx",
    )
    assert record.await_args.args[0] is owner


_PRIMARY_MODEL = "claude-sonnet-4-6"
_FALLBACK_MODEL = "claude-haiku-4-5-20251001"


class ProviderOverloaded(Exception):
    status_code = 503


@pytest.fixture
def retry_provider(gateway, monkeypatch):
    config = default_retry_config()
    category = LLMErrorCategory.OVERLOADED
    config.strategies[category] = replace(
        config.strategies[category], base_delay_s=0, max_delay_s=0, use_jitter=False
    )
    monkeypatch.setattr(llm_gateway_module, "default_retry_config", lambda: config)
    gateway.async_client.messages.create = AsyncMock()
    return gateway.async_client.messages.create


@pytest.fixture
def retry_metering(gateway, monkeypatch):
    redis = MagicMock()
    redis.get = AsyncMock(return_value="0.0")
    redis.incrbyfloat = AsyncMock(return_value=0.1)
    redis.ttl = AsyncMock(return_value=60)
    redis.pipeline.return_value.execute = AsyncMock()
    gateway._get_redis.return_value = redis
    fallback_total = MagicMock()
    monkeypatch.setattr(llm_gateway_module, "LLM_FALLBACK_TOTAL", fallback_total)
    return redis, fallback_total


@pytest.fixture(params=["complete", "create_messages"])
def retry_request(request, gateway):
    options = dict(agent_id="agent-a", trace_id="trace-1", run_id="run-1")
    if request.param == "complete":
        callback = MagicMock()
        return partial(gateway.complete, prompt="hello", persist_callback=callback, **options), callback
    messages = [{"role": "user", "content": "hello"}]
    return partial(gateway.create_messages, messages=messages, **options), None


@pytest.mark.asyncio
@pytest.mark.parametrize("at_cap", [False, True], ids=["below-cap", "at-cap"])
async def test_unbound_create_messages_checks_fallback_model_cost(
    gateway, monkeypatch, retry_provider, retry_metering, metering, at_cap
):
    redis, fallback_total = retry_metering
    reserve, record = metering
    settings = llm_gateway_module.settings
    requested_model = "claude-3-haiku-20240307"
    max_tokens = 512
    # The serialized hello request estimates 19 input tokens at $1 per million.
    fallback_cost = 19 / 1_000_000 + (max_tokens / 1_000_000) * 5
    requested_cost = fallback_cost / 4
    cap = fallback_cost if at_cap else nextafter(fallback_cost, 0)
    monkeypatch.setattr(settings, "llm_per_request_cost_cap_usd", cap)
    response = _mock_response()

    async def loosen_cap(_key):
        monkeypatch.setattr(settings, "llm_per_request_cost_cap_usd", fallback_cost)
        return "0.0"

    async def overload_requested_model(*, model, **kwargs):
        assert reserve.await_count == retry_provider.await_count
        if at_cap and retry_provider.await_count == 2:
            monkeypatch.setattr(settings, "llm_per_request_cost_cap_usd", requested_cost)
        if model == requested_model:
            raise ProviderOverloaded("provider busy")
        return response

    if not at_cap:
        redis.get.side_effect = loosen_cap
    retry_provider.side_effect = overload_requested_model
    invoke = partial(
        gateway.create_messages,
        agent_id="agent-a",
        model=requested_model,
        max_tokens=max_tokens,
        messages=[{"role": "user", "content": "hello"}],
    )
    attempts = [(requested_model, requested_cost)] * 3
    if at_cap:
        assert await invoke() is response
        attempts.append((_FALLBACK_MODEL, fallback_cost))
        cost = (120 + 40 * 5) / 1_000_000
        record.assert_awaited_once_with(
            reserve.await_args.args[0], hold=None, cost_usd=cost, input_tokens=120, output_tokens=40,
            publish=llm_gateway_module.publish_budget_usage_recorded,
        )
        redis.incrbyfloat.assert_awaited_once_with(ANY, cost)
        fallback_total.labels.assert_called_once_with(
            from_model=requested_model, to_model=_FALLBACK_MODEL
        )
        fallback_total.labels.return_value.inc.assert_called_once()
    else:
        with pytest.raises(ValueError, match=f"estimated_cost_exceeds_cap: .*model={_FALLBACK_MODEL}"):
            await invoke()
        record.assert_not_awaited()
        redis.incrbyfloat.assert_not_awaited()
        fallback_total.labels.assert_not_called()
        assert gateway.get_usage_today("agent-a") == {}

    assert [call.kwargs["model"] for call in retry_provider.await_args_list] == [
        model for model, _ in attempts
    ]
    assert all(not call.kwargs.get("_budget_bound") for call in retry_provider.await_args_list)
    assert [
        (call.kwargs["model"], call.kwargs["estimated_cost_usd"]) for call in reserve.await_args_list
    ] == attempts
    assert all(call.kwargs["required_budget_id"] is None for call in reserve.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("overloads", "first_hold", "terminal_error"),
    [
        pytest.param(0, 1, None, id="success-after-0"),
        pytest.param(1, 1, None, id="success-after-1"),
        pytest.param(2, 1, None, id="success-after-2"),
        pytest.param(0, 1, BudgetExceededError, id="denied-after-0"),
        pytest.param(1, 1, BudgetExceededError, id="denied-after-1"),
        pytest.param(2, 1, BudgetExceededError, id="denied-after-2"),
        pytest.param(3, 1, ProviderOverloaded, id="exhausted-bound-first"),
        pytest.param(3, 2, ProviderOverloaded, id="exhausted-bound-on-retry"),
    ],
)
async def test_create_messages_budget_retry_traces_558(
    gateway, monkeypatch, retry_provider, retry_metering, metering, overloads, first_hold, terminal_error
):
    redis, fallback_total = retry_metering
    reserve, record = metering
    monkeypatch.setattr(llm_gateway_module.settings, "llm_per_request_cost_cap_usd", 1.0)
    response = _mock_response()
    overload = ProviderOverloaded("provider busy")
    denial = BudgetExceededError("budget_exceeded")
    retry_provider.side_effect = [overload] * overloads + [response]
    holds = []

    async def reserve_attempt(owner, **kwargs):
        attempt = reserve.await_count
        assert retry_provider.await_count == attempt - 1
        if terminal_error is BudgetExceededError and attempt > overloads:
            raise denial
        if attempt < first_hold:
            return None
        hold = _hold(owner, attempt_id=f"attempt-{attempt}", **kwargs)
        holds.append(hold)
        return hold

    reserve.side_effect = reserve_attempt
    invoke = partial(
        gateway.create_messages,
        agent_id="agent-a",
        model=_PRIMARY_MODEL,
        max_tokens=512,
        messages=[{"role": "user", "content": "hello"}],
    )
    if terminal_error is None:
        assert await invoke() is response
        cost = (120 * 3 + 40 * 15) / 1_000_000
        record.assert_awaited_once_with(
            reserve.await_args.args[0], hold=holds[-1], cost_usd=pytest.approx(cost),
            input_tokens=120, output_tokens=40, publish=llm_gateway_module.publish_budget_usage_recorded,
        )
        redis.incrbyfloat.assert_awaited_once_with(ANY, pytest.approx(cost))
    else:
        with pytest.raises(terminal_error) as error:
            await invoke()
        assert error.value is (denial if terminal_error is BudgetExceededError else overload)
        record.assert_not_awaited()
        redis.incrbyfloat.assert_not_awaited()
        assert gateway.get_usage_today("agent-a") == {}

    dispatches = overloads + (terminal_error is None)
    reservations = dispatches + (terminal_error is BudgetExceededError)
    assert [call.kwargs["model"] for call in retry_provider.await_args_list] == [_PRIMARY_MODEL] * dispatches
    assert [bool(call.kwargs.get("_budget_bound")) for call in retry_provider.await_args_list] == [
        attempt >= first_hold for attempt in range(1, dispatches + 1)
    ]
    assert [call.kwargs["model"] for call in reserve.await_args_list] == [_PRIMARY_MODEL] * reservations
    estimate = (19 * 3 + 512 * 15) / 1_000_000
    assert [call.kwargs["estimated_cost_usd"] for call in reserve.await_args_list] == pytest.approx(
        [estimate] * reservations
    )
    assert [call.kwargs["required_budget_id"] for call in reserve.await_args_list] == [
        "bud_test" if attempt > first_hold else None for attempt in range(1, reservations + 1)
    ]
    fallback_total.labels.assert_not_called()


@pytest.mark.asyncio
async def test_active_budget_rejects_model_fallback(
    gateway, retry_request, retry_provider, retry_metering, metering, monkeypatch
):
    invoke, callback = retry_request
    redis, fallback_total = retry_metering
    reserve, record = metering
    reserve.side_effect = _hold
    config = llm_gateway_module.default_retry_config()
    config.persistent_mode = True
    monkeypatch.setattr(llm_gateway_module, "default_retry_config", lambda: config)
    overload = ProviderOverloaded("provider busy")
    retry_provider.side_effect = [overload] * 3 + [_mock_response()]

    with pytest.raises(ProviderOverloaded) as error:
        await invoke(model=_PRIMARY_MODEL)

    assert error.value is overload
    models = [attempt.kwargs["model"] for attempt in retry_provider.await_args_list]
    assert models == [_PRIMARY_MODEL] * 3
    assert gateway.get_circuit_breaker_stats()["failure_count"] == 1
    assert gateway.get_usage_today("agent-a") == {}
    assert [call.kwargs["required_budget_id"] for call in reserve.await_args_list] == [
        None, "bud_test", "bud_test",
    ]
    assert all(call.kwargs["_budget_bound"] for call in retry_provider.await_args_list)
    record.assert_not_awaited()
    redis.incrbyfloat.assert_not_awaited()
    fallback_total.labels.assert_not_called()
    if callback is not None:
        callback.assert_called_once()
        usage = callback.call_args.args[0]
        assert (usage.success, usage.model, usage.cost_usd) == (False, _PRIMARY_MODEL, 0.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("has_policy", [True, False], ids=["active-policy", "no-active-policy"])
async def test_retry_success_records_actual_model_usage(
    gateway, monkeypatch, retry_request, retry_provider, retry_metering, metering, has_policy
):
    invoke, callback = retry_request
    redis, _ = retry_metering
    response = _mock_response()
    reserve, record = metering
    attempts = 1 if has_policy else 3
    retry_provider.side_effect = [ProviderOverloaded("provider busy")] * attempts + [response]

    async def approve(owner, **kwargs):
        assert retry_provider.await_count == reserve.await_count - 1
        if has_policy:
            return _hold(owner, attempt_id=f"attempt-{reserve.await_count}", **kwargs)
        return None

    reserve.side_effect = approve
    requested_model = _PRIMARY_MODEL
    if callback is None and has_policy:
        requested_model = "claude-opus-4-6"
        redis.get.return_value = str(llm_gateway_module.settings.llm_daily_budget_usd + 1)
        monkeypatch.setattr(llm_gateway_module.settings, "summary_model", _PRIMARY_MODEL)

    gateway._circuit_breaker.record_failure()
    result = await invoke(model=requested_model)

    charged_model = _PRIMARY_MODEL if has_policy else _FALLBACK_MODEL
    cost = gateway.estimate_cost(120, 40, charged_model)
    assert [attempt.kwargs["model"] for attempt in retry_provider.await_args_list] == [
        *([_PRIMARY_MODEL] * attempts), charged_model
    ]
    assert gateway.get_circuit_breaker_stats()["failure_count"] == 0
    assert [call.kwargs["model"] for call in reserve.await_args_list] == [
        *([_PRIMARY_MODEL] * attempts), charged_model
    ]
    owner = reserve.await_args.args[0]
    assert all(call.args[0] is owner for call in reserve.await_args_list)
    assert [call.kwargs.get("_budget_bound") for call in retry_provider.await_args_list] == (
        [True] * (attempts + 1) if has_policy else [None] * (attempts + 1)
    )
    record.assert_awaited_once_with(
        owner, hold=ANY, cost_usd=cost, input_tokens=120, output_tokens=40,
        publish=llm_gateway_module.publish_budget_usage_recorded,
    )
    hold = record.await_args.kwargs["hold"]
    if has_policy:
        assert (hold.attempt_id, hold.model) == ("attempt-2", charged_model)
    else:
        assert hold is None
    if callback is None:
        assert result is response
        redis.incrbyfloat.assert_awaited_once_with(ANY, cost)
    else:
        assert result == "ok"
        callback.assert_called_once()
        usage = callback.call_args.args[0]
        assert (usage.success, usage.model, usage.cost_usd) == (True, charged_model, cost)
        assert (usage.input_tokens, usage.output_tokens, usage.trace_id) == (120, 40, "trace-1")


@pytest.mark.asyncio
@pytest.mark.parametrize("reported", [False, True], ids=["unreported", "explicit-zero"])
async def test_auxiliary_meters_require_reported_usage(
    gateway, metering, retry_request, retry_metering, monkeypatch, reported,
):
    invoke, callback = retry_request
    reserve, record = metering
    redis, _ = retry_metering
    response = _mock_response(0, 0)
    response.usage.reported = reported
    reserve.side_effect = _hold
    gateway.async_client.messages.create = AsyncMock(return_value=response)
    metrics = MagicMock()
    audit = MagicMock()
    monkeypatch.setattr(gateway, "_record_llm_success_metrics", metrics)
    monkeypatch.setattr(llm_gateway_module, "audit_log", audit)

    gateway._circuit_breaker.record_failure()
    assert await invoke(model=_PRIMARY_MODEL) == ("ok" if callback is not None else response)
    assert gateway.get_circuit_breaker_stats()["failure_count"] == 0

    if reported:
        record.assert_awaited_once()
        metrics.assert_called_once()
        audit.assert_called_once()
        assert gateway.get_usage_today("agent-a") == {
            "input_tokens": 0, "output_tokens": 0, "calls": 1,
        }
        if callback is not None:
            callback.assert_called_once()
            assert callback.call_args.args[0].cost_usd == 0
        else:
            redis.incrbyfloat.assert_awaited_once_with(ANY, 0.0)
    else:
        record.assert_not_awaited()
        metrics.assert_not_called()
        audit.assert_not_called()
        assert gateway.get_usage_today("agent-a") == {}
        redis.incrbyfloat.assert_not_awaited()
        if callback is not None:
            callback.assert_not_called()
