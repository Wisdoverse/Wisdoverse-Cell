import asyncio
from unittest.mock import AsyncMock, call

import pytest
from structlog import wrap_logger
from structlog.testing import LogCapture

from shared.app import runtime as runtime_module
from shared.app.runtime import AgentRuntime
from shared.schemas.agent import BaseAgent, RetryableEventError
from shared.schemas.event import Event


class HangingAgent(BaseAgent):
    async def handle_event(self, event):
        await asyncio.sleep(9999)
        return []

    async def handle_request(self, request):
        return {}


class FastAgent(BaseAgent):
    async def handle_event(self, event):
        return []

    async def handle_request(self, request):
        return {}


@pytest.fixture
def event():
    return Event(event_type="test.ping", source_agent="test", payload={})


@pytest.mark.asyncio
async def test_handle_event_timeout_raises(event):
    """handle_event that exceeds timeout should raise TimeoutError."""
    agent = HangingAgent(
        agent_id="test-hang",
        agent_name="Hanging Agent",
        subscribed_events=["test.ping"],
    )

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.1):
            await agent.handle_event(event)


@pytest.mark.asyncio
async def test_fast_handler_completes_within_timeout(event):
    """Normal handler should complete fine within timeout."""
    agent = FastAgent(
        agent_id="test-fast",
        agent_name="Fast Agent",
        subscribed_events=["test.ping"],
    )
    async with asyncio.timeout(5):
        result = await agent.handle_event(event)
    assert result == []


@pytest.mark.asyncio
@pytest.mark.parametrize("use_outbox", [False, True])
async def test_runtime_retries_only_the_failed_result(event, use_outbox):
    acknowledged = asyncio.Event()
    results = [
        Event.create(event_type="test.result", source_agent="test", payload={"index": index})
        for index in range(2)
    ]
    publish_results = AsyncMock(side_effect=[True, False, True])

    class Bus:
        publish = publish_results if not use_outbox else AsyncMock(return_value=True)

        async def subscribe(self, event_types, group):
            yield event
            acknowledged.set()
            await asyncio.Event().wait()

    class ResultAgent(FastAgent):
        handle_event = AsyncMock(return_value=results)

    if use_outbox:
        ResultAgent.publish_event_via_outbox = publish_results
    agent = ResultAgent(
        agent_id="test-retry",
        agent_name="Result Agent",
        subscribed_events=[event.event_type],
    )
    agent._event_bus = Bus()
    runtime = AgentRuntime(agent)
    runtime.start_event_loop()
    try:
        await asyncio.wait_for(acknowledged.wait(), timeout=3)
    finally:
        await runtime.shutdown()

    agent.handle_event.assert_awaited_once_with(event)
    assert publish_results.await_args_list == [call(results[0]), call(results[1]), call(results[1])]
    if use_outbox:
        agent._event_bus.publish.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [RetryableEventError, RuntimeError])
async def test_runtime_reserves_redelivery_for_explicit_handler_errors(event, error_type, monkeypatch):
    acknowledged = asyncio.Event()

    class Bus:
        publish_dlq = AsyncMock(return_value=True)

        async def subscribe(self, event_types, group):
            yield event
            acknowledged.set()
            await asyncio.Event().wait()

    agent = FastAgent("test-retry-handler", "Handler", subscribed_events=[event.event_type])
    agent.handle_event = AsyncMock(side_effect=[error_type("synthetic details"), []])
    agent._event_bus = Bus()
    runtime = AgentRuntime(agent)
    capture = LogCapture()
    monkeypatch.setattr(runtime_module, "logger", wrap_logger(None, processors=[capture]))
    runtime.start_event_loop()
    try:
        await asyncio.wait_for(acknowledged.wait(), timeout=3)
    finally:
        await runtime.shutdown()

    if error_type is RetryableEventError:
        assert agent.handle_event.await_args_list == [call(event), call(event)]
        agent._event_bus.publish_dlq.assert_not_awaited()
        errors = [(log["event"], log["error"]) for log in capture.entries if log["log_level"] == "error"]
        assert errors == [
            ("event_handler_failed", "RetryableEventError"),
            ("event_loop_crashed", "RetryableEventError"),
        ]
        assert "synthetic details" not in repr(capture.entries)
    else:
        agent.handle_event.assert_awaited_once_with(event)
        agent._event_bus.publish_dlq.assert_awaited_once_with(
            event, "synthetic details", agent.agent_id
        )
