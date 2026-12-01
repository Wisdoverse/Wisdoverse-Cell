"""Verify runtime registration and the shared outbox dispatcher lifecycle."""

import asyncio
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from structlog.testing import capture_logs

from shared.app import create_agent_app
from shared.app.plugins import outbox_dispatcher
from shared.app.runtime import HealthCheckResult
from shared.observability.metrics import (
    OUTBOX_DISPATCH_DURATION_SECONDS,
    OUTBOX_DISPATCH_ERRORS,
    OUTBOX_DISPATCH_EVENTS,
)
from shared.schemas.agent import BaseAgent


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
            outcome: OUTBOX_DISPATCH_EVENTS.labels(runtime="dev-agent", outcome=outcome)._value.get()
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
    with capture_logs() as logs:
        await plugin.startup(runtime)
        try:
            assert await health_after_tick() == HealthCheckResult("degraded", "dispatcher_not_available")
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
            assert await health_after_tick() == HealthCheckResult("ok", "last total=3 published=2 failed=1")
            recovered_outcomes = {
                name: initial_outcomes[name] + count
                for name, count in (("total", 3), ("published", 2), ("failed", 1))
            }
            assert outcomes() == recovered_outcomes

            resume.release()
            assert await health_after_tick() == HealthCheckResult("ok", "last total=0 published=0 failed=0")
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
