"""Verify runtime registration, outbox delivery, and the dispatcher lifecycle."""

import asyncio
from contextlib import contextmanager
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

import pytest
from structlog import wrap_logger
from structlog.processors import format_exc_info
from structlog.testing import LogCapture

from agents.chat_agent.core.outbox_delivery_use_cases import ChatAgentOutboxDeliveryUseCase
from agents.dev_agent.core.outbox_delivery_use_cases import DevOutboxDeliveryUseCase
from services.gateways.channel.core.outbox_delivery_use_cases import (
    ChannelGatewayOutboxDeliveryUseCase,
)
from services.orchestration.coordinator.core.outbox_delivery_use_cases import (
    CoordinatorOutboxDeliveryUseCase,
)
from shared.app import create_agent_app
from shared.app.plugins import outbox_dispatcher
from shared.app.runtime import HealthCheckResult
from shared.capabilities.analysis.core.outbox_delivery_use_cases import (
    AnalysisOutboxDeliveryUseCase,
)
from shared.capabilities.evolution.core.outbox_delivery_use_cases import (
    EvolutionOutboxDeliveryUseCase,
)
from shared.observability.metrics import (
    OUTBOX_DISPATCH_DURATION_SECONDS,
    OUTBOX_DISPATCH_ERRORS,
    OUTBOX_DISPATCH_EVENTS,
    OUTBOX_PENDING_OLDEST_AGE_SECONDS,
)
from shared.schemas.agent import BaseAgent
from shared.schemas.event import Event, EventMetadata


@contextmanager
def _capture_logs(instance):
    capture = LogCapture()
    logger = wrap_logger(None, processors=[format_exc_info, capture])
    with patch.object(instance, "_logger", logger):
        yield capture.entries


@pytest.mark.parametrize(
    ("package", "class_name", "prefix", "metric_label"),
    [
        ("agents.chat_agent", "ChatAgent", "chat-agent", "chat-agent"),
        ("agents.dev_agent", "Dev", "dev", "dev-agent"),
        ("agents.pjm_agent", "PJM", "pjm", "pjm-agent"),
        ("agents.qa_agent", "QA", "qa", "qa-agent"),
        ("agents.requirement_manager", "Requirement", "requirement", "requirement-manager"),
        ("services.gateways.channel", "Channel", "channel", "channel-gateway"),
        ("services.orchestration.coordinator", "Coordinator", "coordinator", "coordinator"),
        ("shared.capabilities.analysis", "Analysis", "analysis", "analysis-module"),
        ("shared.capabilities.evolution", "Evolution", "evolution", "evolution-module"),
        ("shared.capabilities.sync", "Sync", "sync", "sync-module"),
    ],
)
@pytest.mark.asyncio
async def test_runtime_registers_dispatcher_and_calls_its_owned_method(
    monkeypatch, package, class_name, prefix, metric_label
):
    runtime = import_module(f"{package}.app.main").app.state.runtime
    plugin_module = import_module(f"{package}.app.plugins.outbox_dispatcher")
    plugin_type = getattr(plugin_module, f"{class_name}OutboxDispatcherPlugin")
    name = f"{prefix}-outbox-dispatcher"
    assert isinstance(runtime.get_plugin(name), plugin_type)
    plugin = plugin_type()

    dispatched = asyncio.Event()
    task_names = []

    async def dispatch(*, limit):
        task_names.append(asyncio.current_task().get_name())
        dispatched.set()
        return {"total": limit, "published": 1, "failed": 0}

    dispatcher = AsyncMock(side_effect=dispatch)
    method = f"publish_pending_{prefix.replace('-', '_')}_events"
    monkeypatch.setattr(runtime.agent, method, dispatcher)
    published = OUTBOX_DISPATCH_EVENTS.labels(runtime=metric_label, outcome="published")._value
    before = published.get()

    await plugin.startup(runtime)
    try:
        await asyncio.wait_for(dispatched.wait(), timeout=2)
        dispatcher.assert_awaited_once_with(limit=100)
        assert task_names == [name.replace("-", "_")]
        assert published.get() == before + 1
    finally:
        await plugin.shutdown(runtime)


class TestAgent(BaseAgent):
    __test__ = False

    async def handle_event(self, event):
        return []

    async def handle_request(self, request):
        return {}


@pytest.mark.asyncio
async def test_dispatcher_lifecycle_health_and_metrics_through_runtime(monkeypatch):
    from agents.dev_agent.app.plugins.outbox_dispatcher import DevOutboxDispatcherPlugin

    plugin = DevOutboxDispatcherPlugin()
    raw_agent = TestAgent("dev-agent", "Dev Agent")
    runtime = create_agent_app(raw_agent, plugins=[plugin], evolution_enabled=False).state.runtime
    delay = asyncio.Queue()
    resume = asyncio.Semaphore(0)
    shutdown_waits = []

    async def pause(seconds):
        delay.put_nowait(seconds)
        await resume.acquire()

    async def wait_on_dispatcher(task, *, timeout):
        shutdown_waits.append(timeout)
        return await asyncio.wait_for(task, timeout)

    monkeypatch.setattr(
        outbox_dispatcher,
        "asyncio",
        SimpleNamespace(
            create_task=asyncio.create_task,
            sleep=pause,
            wait_for=wait_on_dispatcher,
            CancelledError=asyncio.CancelledError,
            TimeoutError=asyncio.TimeoutError,
        ),
    )

    async def health():
        return (await runtime.health_check())["dev-outbox-dispatcher.dispatcher"]

    async def health_after_tick():
        assert await asyncio.wait_for(delay.get(), timeout=2) == 30
        return await health()

    def outcomes():
        return {
            outcome: OUTBOX_DISPATCH_EVENTS.labels(
                runtime="dev-agent", outcome=outcome
            )._value.get()
            for outcome in ("total", "published", "failed")
        }

    def observed_durations():
        histogram = OUTBOX_DISPATCH_DURATION_SECONDS.labels(runtime="dev-agent")
        return next(
            sample.value
            for sample in histogram.collect()[0].samples
            if sample.name.endswith("_count")
        )

    errors = OUTBOX_DISPATCH_ERRORS.labels(runtime="dev-agent", error_type="RuntimeError")._value
    initial_errors = errors.get()
    initial_outcomes = outcomes()
    initial_durations = observed_durations()
    assert await health() == HealthCheckResult("down", "task not created")
    with _capture_logs(plugin) as logs:
        await plugin.startup(runtime)
        try:
            assert await health_after_tick() == HealthCheckResult(
                "degraded", "dispatcher_not_available"
            )
            assert observed_durations() == initial_durations

            wrapped = TestAgent("dev-agent", "Wrapped Dev Agent")
            wrapped.publish_pending_dev_events = AsyncMock(
                side_effect=[
                    RuntimeError("sensitive exception text"),
                    {"total": 3, "published": 2, "failed": 1},
                    {"total": 0, "published": 0, "failed": 0},
                ]
            )
            monkeypatch.setattr(runtime, "_agent", wrapped)
            resume.release()
            assert await health_after_tick() == HealthCheckResult("degraded", "RuntimeError")
            assert errors.get() == initial_errors + 1
            assert observed_durations() == initial_durations + 1
            assert outcomes() == initial_outcomes

            resume.release()
            assert await health_after_tick() == HealthCheckResult(
                "ok", "last total=3 published=2 failed=1"
            )
            recovered_outcomes = {
                name: initial_outcomes[name] + count
                for name, count in (("total", 3), ("published", 2), ("failed", 1))
            }
            assert outcomes() == recovered_outcomes

            resume.release()
            assert await health_after_tick() == HealthCheckResult(
                "ok", "last total=0 published=0 failed=0"
            )
            assert outcomes() == recovered_outcomes
            assert errors.get() == initial_errors + 1
            assert observed_durations() == initial_durations + 3
            assert wrapped.publish_pending_dev_events.await_count == 3
        finally:
            await plugin.shutdown(runtime)

    assert shutdown_waits == [5]
    assert await health() == HealthCheckResult("degraded", "task exited")
    assert logs == [
        {"event": "dev_outbox_dispatcher_missing", "log_level": "warning"},
        {"event": "dev_outbox_dispatch_error", "error": "RuntimeError", "log_level": "error"},
    ]


@pytest.fixture(
    params=[
        pytest.param((DevOutboxDeliveryUseCase, "dev-agent", True), id="dev"),
        pytest.param((AnalysisOutboxDeliveryUseCase, "analysis-module", True), id="analysis"),
        pytest.param((EvolutionOutboxDeliveryUseCase, "evolution-module", True), id="evolution"),
        pytest.param((CoordinatorOutboxDeliveryUseCase, "coordinator", True), id="coordinator"),
        pytest.param((ChannelGatewayOutboxDeliveryUseCase, "channel-gateway", False), id="channel"),
        pytest.param((ChatAgentOutboxDeliveryUseCase, "chat-agent", False), id="chat"),
    ]
)
def outbox_delivery(request: pytest.FixtureRequest):
    use_case, runtime, accepts_staging = request.param
    ports = Mock(
        store=Mock(
            add=AsyncMock(),
            list_pending=AsyncMock(),
            mark_published=AsyncMock(),
            mark_failed=AsyncMock(),
        ),
        bus=Mock(connect=AsyncMock()),
        publisher=Mock(publish=AsyncMock(return_value=True)),
    )
    delivery = use_case(
        outbox_store=ports.store, event_bus=ports.bus, event_publisher=ports.publisher
    )
    return delivery, ports, runtime, accepts_staging


@pytest.fixture
def outbox_event(outbox_delivery) -> Event:
    _, _, runtime, _ = outbox_delivery
    return Event(
        event_id="evt_outbox_delivery",
        event_type="outbox.test-completed",
        source_agent=runtime,
        payload={"value": 0},
        metadata=EventMetadata(
            trace_id="trace-test", correlation_id="correlation-test", retry_count=2
        ),
    )


_PRIVATE_ERROR = "private synthetic exception detail"
_BROKER_REJECTED = "event_bus_publish_returned_false"
_BROKER_FAILED = "event_bus_publish_failed"


@pytest.mark.parametrize(
    "broker_outcome", [True, False, None], ids=["accepted", "rejected", "exception"]
)
@pytest.mark.parametrize("receipt_fails", [False, True], ids=["receipt-saved", "receipt-error"])
@pytest.mark.asyncio
async def test_outbox_delivery_preserves_broker_result_and_redacts_errors(
    outbox_delivery, outbox_event: Event, broker_outcome: bool | None, receipt_fails: bool
) -> None:
    delivery, ports, _, accepts_staging = outbox_delivery
    if broker_outcome is None:
        ports.publisher.publish.side_effect = TimeoutError(_PRIVATE_ERROR)
    else:
        ports.publisher.publish.return_value = broker_outcome
    if broker_outcome is True:
        receipt = ports.store.mark_published
        receipt_call = call.store.mark_published(outbox_event.event_id)
    else:
        receipt = ports.store.mark_failed
        reason = _BROKER_FAILED if broker_outcome is None else _BROKER_REJECTED
        receipt_call = call.store.mark_failed(outbox_event.event_id, reason)
    if receipt_fails:
        receipt.side_effect = ValueError(_PRIVATE_ERROR)

    with _capture_logs(delivery) as logs:
        accepted = await delivery.publish_event_via_outbox(outbox_event)

    assert accepted is (accepts_staging or broker_outcome is True)
    assert ports.mock_calls == [
        call.store.add(outbox_event),
        call.bus.connect(),
        call.publisher.publish(outbox_event),
        receipt_call,
    ]
    ports.store.add.assert_awaited_once_with(outbox_event)
    ports.bus.connect.assert_awaited_once_with()
    ports.publisher.publish.assert_awaited_once_with(outbox_event)
    assert receipt.await_count == 1
    assert _PRIVATE_ERROR not in repr(logs)
    if broker_outcome is None:
        assert any(entry.get("error_type") == "TimeoutError" for entry in logs)
    if receipt_fails:
        assert any(entry.get("error_type") == "ValueError" for entry in logs)


def _outbox_row(event: Event) -> SimpleNamespace:
    return SimpleNamespace(
        **event.model_dump(exclude={"metadata", "timestamp"}),
        **event.metadata.model_dump(),
        created_at=event.timestamp,
    )


@pytest.mark.asyncio
async def test_outbox_pending_counts_follow_broker_and_preserve_store_order(
    outbox_delivery, outbox_event: Event
) -> None:
    delivery, ports, runtime, _ = outbox_delivery
    first, second, third = [
        outbox_event.model_copy(update={"event_id": f"evt_{suffix}"}) for suffix in ("z", "m", "a")
    ]
    ports.store.list_pending.return_value = [_outbox_row(event) for event in (first, second, third)]
    ports.publisher.publish.side_effect = [False, True, True]
    ports.store.mark_failed.side_effect = ValueError(_PRIVATE_ERROR)
    ports.store.mark_published.side_effect = [ValueError(_PRIVATE_ERROR), None]
    age = OUTBOX_PENDING_OLDEST_AGE_SECONDS.labels(runtime=runtime)
    previous_age = age._value.get()
    age.set(-1)
    try:
        assert await delivery.publish_pending_events(limit=7) == {
            "total": 3,
            "published": 2,
            "failed": 1,
        }
        assert age._value.get() >= 0
    finally:
        age.set(previous_age)

    assert ports.mock_calls == [
        call.store.list_pending(limit=7),
        call.bus.connect(),
        call.publisher.publish(first),
        call.store.mark_failed(first.event_id, _BROKER_REJECTED),
        call.bus.connect(),
        call.publisher.publish(second),
        call.store.mark_published(second.event_id),
        call.bus.connect(),
        call.publisher.publish(third),
        call.store.mark_published(third.event_id),
    ]


@pytest.mark.asyncio
async def test_outbox_connection_failure_records_safe_reason_without_publish(
    outbox_delivery, outbox_event: Event
) -> None:
    delivery, ports, _, accepts_staging = outbox_delivery
    ports.bus.connect.side_effect = ConnectionError(_PRIVATE_ERROR)
    with _capture_logs(delivery) as logs:
        assert await delivery.publish_event_via_outbox(outbox_event) is accepts_staging

    assert ports.mock_calls == [
        call.store.add(outbox_event),
        call.bus.connect(),
        call.store.mark_failed(outbox_event.event_id, _BROKER_FAILED),
    ]
    assert any(entry.get("error_type") == "ConnectionError" for entry in logs)
    assert _PRIVATE_ERROR not in repr(logs)


@pytest.mark.parametrize("cancelled", [False, True], ids=["store-error", "cancelled"])
@pytest.mark.asyncio
async def test_outbox_staging_failure_never_attempts_delivery(
    outbox_delivery, outbox_event: Event, cancelled: bool
) -> None:
    delivery, ports, runtime, _ = outbox_delivery
    failure = asyncio.CancelledError() if cancelled else OSError(_PRIVATE_ERROR)
    ports.store.add.side_effect = failure
    with _capture_logs(delivery) as logs:
        if runtime == "channel-gateway" and not cancelled:
            assert await delivery.publish_event_via_outbox(outbox_event) is False
            assert any(entry.get("error_type") == "OSError" for entry in logs)
        else:
            with pytest.raises(type(failure)) as caught:
                await delivery.publish_event_via_outbox(outbox_event)
            assert caught.value is failure

    assert ports.mock_calls == [call.store.add(outbox_event)]
    assert _PRIVATE_ERROR not in repr(logs)


@pytest.mark.parametrize("step", ["connect", "publish", "mark_published", "mark_failed"])
@pytest.mark.asyncio
async def test_outbox_cancellation_stops_pending_delivery(
    outbox_delivery, outbox_event: Event, step: str
):
    delivery, ports, _, _ = outbox_delivery
    next_event = outbox_event.model_copy(update={"event_id": "evt_next"})
    ports.store.list_pending.return_value = [_outbox_row(outbox_event), _outbox_row(next_event)]
    rejected = step == "mark_failed"
    ports.publisher.publish.return_value = not rejected
    steps = {
        "connect": (ports.bus.connect, call.bus.connect()),
        "publish": (ports.publisher.publish, call.publisher.publish(outbox_event)),
        "mark_failed": (
            ports.store.mark_failed,
            call.store.mark_failed(outbox_event.event_id, _BROKER_REJECTED),
        ),
        "mark_published": (
            ports.store.mark_published,
            call.store.mark_published(outbox_event.event_id),
        ),
    }
    failure = asyncio.CancelledError()
    steps[step][0].side_effect = failure
    with pytest.raises(asyncio.CancelledError) as caught:
        await delivery.publish_pending_events(limit=2)
    assert caught.value is failure
    prefix = ["connect", "publish", "mark_failed" if rejected else "mark_published"]
    assert ports.mock_calls == [
        call.store.list_pending(limit=2),
        *(steps[name][1] for name in prefix[: prefix.index(step) + 1]),
    ]
