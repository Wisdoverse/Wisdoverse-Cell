"""Exercise runtime acknowledgments and recovery against a disposable Redis server."""

import asyncio
import os
from contextlib import aclosing
from uuid import uuid4

import pytest
import pytest_asyncio

from shared.app.runtime import AgentRuntime
from shared.config import settings
from shared.infra.event_bus import EventBus
from shared.schemas.agent import BaseAgent
from shared.schemas.event import Event, EventTypes

REDIS_URL = os.environ.get("TEST_REDIS_URL", "")
GROUP = "test-consumer"
INPUT = "test.input"
RESULT = "test.result"
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not REDIS_URL, reason="TEST_REDIS_URL must provide disposable Redis"),
]


@pytest_asyncio.fixture
async def bus(monkeypatch):
    monkeypatch.setattr(settings, "event_bus_pending_claim_idle_ms", 50)
    monkeypatch.setattr(settings, "event_handler_timeout_seconds", 1)
    bus = EventBus(redis_url=REDIS_URL, queue_prefix=f"cell-recovery:{uuid4().hex}")
    await bus.connect()
    try:
        await bus._redis.ping()
        yield bus
    finally:
        keys = [key async for key in bus._redis.scan_iter(match=f"{bus.queue_prefix}:*")]
        if keys:
            await bus._redis.delete(*keys)
        await bus.disconnect()


class RecordingAgent(BaseAgent):
    def __init__(self, bus):
        super().__init__(GROUP, "Recording Agent", subscribed_events=[INPUT])
        self._event_bus = bus
        self.handled = []
        self.results = []

    async def handle_event(self, event):
        self.handled.append(event.event_id)
        if event.payload["fail"]:
            raise RuntimeError("handler failed")
        result = self.create_event(RESULT, {"input_event_id": event.event_id})
        self.results.append(result)
        return [result]

    async def handle_request(self, request):
        return {}


async def wait_until(condition):
    async with asyncio.timeout(8):
        while not await condition():
            await asyncio.sleep(0.02)


async def pending_is(bus, count):
    state = await bus._redis.xpending(bus._get_stream_key(INPUT), GROUP)
    return state["pending"] == count


@pytest.mark.parametrize("claim_count", [1, 2])
async def test_subscriber_reclaims_past_a_full_scan_of_live_entries(bus, monkeypatch, claim_count):
    claim_idle_ms = 30_000
    monkeypatch.setattr(settings, "event_bus_pending_claim_idle_ms", claim_idle_ms)
    monkeypatch.setattr(settings, "event_bus_pending_claim_count", claim_count)
    redis = bus._redis
    stream = bus._get_stream_key(INPUT)
    await bus._ensure_consumer_group(stream, GROUP)

    # Redis scans at most ten times COUNT on each XAUTOCLAIM call.
    live_count = 10 * claim_count
    events = [
        Event.create(event_type=INPUT, source_agent="test", payload={"position": index})
        for index in range(live_count + 1)
    ]
    for event in events:
        assert await bus.publish(event) is True
    [(_, rows)] = await redis.xreadgroup(GROUP, "original", {stream: ">"}, count=len(events))
    stale_id = rows[-1][0]
    assert await redis.xclaim(
        stream, GROUP, "original", 0, [stale_id], idle=claim_idle_ms, justid=True
    ) == [stale_id]

    async with aclosing(bus.subscribe([INPUT], group=GROUP)) as subscriber:
        assert await asyncio.wait_for(anext(subscriber), timeout=3) == events[-1]
        live_entries = await redis.xpending_range(
            stream, GROUP, "-", "+", count=len(events), consumername="original"
        )
        assert [entry["message_id"] for entry in live_entries] == [
            message_id for message_id, _ in rows[:-1]
        ]


@pytest.mark.parametrize("stream_sizes", [(3,), (2, 1)], ids=["one-stream", "two-streams"])
@pytest.mark.parametrize("claim_count", [1, 3])
@pytest.mark.parametrize("yield_count", [1, 2])
async def test_pr476_interrupted_reclaim_keeps_unyielded_entries_eligible(
    bus, monkeypatch, stream_sizes, claim_count, yield_count
):
    claim_idle_ms = 30_000
    monkeypatch.setattr(settings, "event_bus_pending_claim_idle_ms", claim_idle_ms)
    monkeypatch.setattr(settings, "event_bus_pending_claim_count", claim_count)
    monkeypatch.setattr(bus, "_consumer_name", lambda: "interrupted")
    redis = bus._redis
    event_types = [INPUT, RESULT][: len(stream_sizes)]
    seeded = {}
    for event_type, size in zip(event_types, stream_sizes, strict=True):
        stream = bus._get_stream_key(event_type)
        await bus._ensure_consumer_group(stream, GROUP)
        events = [
            Event.create(event_type=event_type, source_agent="test", payload={})
            for _ in range(size)
        ]
        for event in events:
            assert await bus.publish(event) is True
        [(_, rows)] = await redis.xreadgroup(GROUP, "original", {stream: ">"}, count=size)
        message_ids = [message_id for message_id, _ in rows]
        aged = await redis.xclaim(
            stream, GROUP, "original", 0, message_ids, idle=claim_idle_ms, justid=True
        )
        assert aged == message_ids
        seeded[stream] = dict(zip(message_ids, events, strict=True))

    async with aclosing(bus.subscribe(event_types, group=GROUP)) as subscriber:
        yielded = [await asyncio.wait_for(anext(subscriber), timeout=3) for _ in range(yield_count)]

    untouched = []
    for stream, events in seeded.items():
        pending = {
            entry["message_id"]: entry
            for entry in await redis.xpending_range(stream, GROUP, "-", "+", count=3)
        }
        assert set(pending) == {
            message_id for message_id, event in events.items() if event not in yielded[:-1]
        }
        for message_id, event in events.items():
            if event == yielded[-1]:
                assert pending[message_id]["time_since_delivered"] < claim_idle_ms
            elif event not in yielded:
                entry = pending[message_id]
                assert (entry["consumer"], entry["times_delivered"]) == ("original", 1)
                assert entry["time_since_delivered"] >= claim_idle_ms
                untouched.append(event)
    assert len(untouched) == 3 - yield_count

    replacement = EventBus(redis_url=REDIS_URL, queue_prefix=bus.queue_prefix)
    monkeypatch.setattr(replacement, "_consumer_name", lambda: "replacement")
    try:
        async with aclosing(replacement.subscribe(event_types, group=GROUP)) as subscriber:
            assert await asyncio.wait_for(anext(subscriber), timeout=3) in untouched
    finally:
        await replacement.disconnect()


@pytest.mark.parametrize("malformed", [False, True])
async def test_dlq_write_failure_is_reclaimed_without_new_messages(bus, monkeypatch, malformed):
    dlq = bus._get_stream_key(EventTypes.DLQ_FAILED)
    await bus._redis.set(dlq, "blocked")
    method_name = "publish_raw_dlq" if malformed else "publish_dlq"
    original = getattr(bus, method_name)
    write_failed = asyncio.Event()

    async def observe_dlq_write(*args, **kwargs):
        try:
            await original(*args, **kwargs)
        except Exception:
            write_failed.set()
            raise

    monkeypatch.setattr(bus, method_name, observe_dlq_write)
    agent = RecordingAgent(bus)
    runtime = AgentRuntime(agent)
    runtime.start_event_loop()
    try:
        event = Event.create(event_type=INPUT, source_agent="test", payload={"fail": True})
        if malformed:
            await bus._redis.xadd(bus._get_stream_key(INPUT), {"data": "{not-json"})
        else:
            assert await bus.publish(event) is True

        await asyncio.wait_for(write_failed.wait(), timeout=2)
        assert await pending_is(bus, 1)

        await bus._redis.delete(dlq)
        await wait_until(lambda: pending_is(bus, 0))
        dead_letters = await bus.list_dead_letters()
        assert len(dead_letters) == 1
        if malformed:
            assert dead_letters[0].payload["failure_stage"] == "validation"
            assert dead_letters[0].payload["original_payload"]["raw_event_data_bytes"] == 9
            assert agent.handled == []
        else:
            assert dead_letters[0].payload["failure_stage"] == "handler"
            assert dead_letters[0].payload["original_event_id"] == event.event_id
            assert agent.handled == [event.event_id, event.event_id]
    finally:
        await asyncio.wait_for(runtime.shutdown(), timeout=2)


async def test_result_replay_after_restart_and_idle_shutdown(bus, monkeypatch):
    redis = bus._redis
    result_key = bus._get_stream_key(RESULT)
    await redis.set(result_key, "blocked")
    failed_attempts = []
    publish = bus.publish

    async def observe_publish(event):
        published = await publish(event)
        if not published:
            failed_attempts.append(event.event_id)
        return published

    monkeypatch.setattr(bus, "publish", observe_publish)
    agent = RecordingAgent(bus)
    runtime = AgentRuntime(agent)
    runtime.start_event_loop()
    event = Event.create(event_type=INPUT, source_agent="test", payload={"fail": False})

    async def abandoned():
        lock_key = bus._processing_event_key(GROUP, event.event_id)
        return len(failed_attempts) == 2 and not await redis.exists(lock_key)

    try:
        assert await bus.publish(event) is True
        await wait_until(abandoned)
        assert await pending_is(bus, 1)
        assert agent.handled == [event.event_id]
        assert failed_attempts == [agent.results[0].event_id] * 2
        assert await redis.get(bus._processed_event_key(GROUP, event.event_id)) is None
    finally:
        await asyncio.wait_for(runtime.shutdown(), timeout=2)

    await redis.delete(result_key)
    replacement_bus = EventBus(redis_url=REDIS_URL, queue_prefix=bus.queue_prefix)
    monkeypatch.setattr(replacement_bus, "_consumer_name", lambda: "replacement")
    replacement_agent = RecordingAgent(replacement_bus)
    replacement = AgentRuntime(replacement_agent)
    replacement.start_event_loop()

    async def reading_while_idle():
        clients = await redis.client_list()
        return any(client["cmd"] == "xreadgroup" and "b" in client["flags"] for client in clients)

    try:
        await wait_until(lambda: pending_is(bus, 0))
        assert replacement_agent.handled == [event.event_id]
        assert await redis.get(bus._processed_event_key(GROUP, event.event_id)) == "1"

        fresh = Event.create(event_type=INPUT, source_agent="test", payload={"fail": False})
        assert await bus.publish(fresh) is True
        await wait_until(lambda: redis.exists(bus._processed_event_key(GROUP, fresh.event_id)))
        await wait_until(lambda: pending_is(bus, 0))

        rows = await redis.xrange(result_key)
        delivered = [Event.model_validate_json(fields["data"]) for _, fields in rows]
        assert delivered == replacement_agent.results
        assert [result.payload["input_event_id"] for result in delivered] == [
            event.event_id,
            fresh.event_id,
        ]
        await wait_until(reading_while_idle)
    finally:
        try:
            await asyncio.wait_for(replacement.shutdown(), timeout=0.5)
        finally:
            await replacement_bus.disconnect()


@pytest.mark.parametrize("reacquired", [False, True])
async def test_expired_owner_cannot_mark_or_ack_pending_entry(bus, reacquired):
    redis = bus._redis
    stream = bus._get_stream_key(INPUT)
    event = Event.create(event_type=INPUT, source_agent="test", payload={})
    await bus._ensure_consumer_group(stream, GROUP)
    assert await bus.publish(event) is True
    original_rows = await redis.xreadgroup(GROUP, "original", {stream: ">"}, count=1)
    lock = bus._processing_event_key(GROUP, event.event_id)
    marker = bus._processed_event_key(GROUP, event.event_id)

    replacement = EventBus(redis_url=REDIS_URL, queue_prefix=bus.queue_prefix)
    await replacement.connect()
    try:
        async with aclosing(bus._yield_stream_results(original_rows, group=GROUP)) as original:
            assert await anext(original) == event
            first_token = await redis.get(lock)
            assert first_token is not None

            await redis.pexpire(lock, 10)

            async def lock_expired():
                return not await redis.exists(lock)

            await wait_until(lock_expired)
            _, rows, *_ = await replacement._redis.xautoclaim(
                stream, GROUP, "replacement", min_idle_time=0, count=1
            )
            assert len(rows) == 1
            incoming = replacement._yield_stream_results([(stream, rows)], group=GROUP)
            async with aclosing(incoming) as current:
                current_token = None
                if reacquired:
                    assert await anext(current) == event
                    current_token = await redis.get(lock)
                    assert current_token and current_token != first_token

                with pytest.raises(StopAsyncIteration):
                    await anext(original)

                assert await redis.get(marker) is None
                assert await redis.get(lock) == current_token
                state = await redis.xpending_range(stream, GROUP, "-", "+", count=1)
                assert [entry["consumer"] for entry in state] == ["replacement"]

                if not reacquired:
                    assert await anext(current) == event
                with pytest.raises(StopAsyncIteration):
                    await anext(current)

                assert await pending_is(bus, 0)
                assert await redis.get(marker) == "1"
                assert not await redis.exists(lock)
    finally:
        await replacement.disconnect()


async def test_processed_duplicate_is_acked_without_refreshing_or_crossing_groups(bus):
    redis = bus._redis
    stream = bus._get_stream_key(INPUT)
    event = Event.create(event_type=INPUT, source_agent="test", payload={})
    other_group = "other-consumer-group"
    await bus._ensure_consumer_group(stream, GROUP)
    await bus._ensure_consumer_group(stream, other_group)
    assert await bus.publish(event) is True
    assert await bus.publish(event) is True

    rows = await redis.xreadgroup(GROUP, "reader", {stream: ">"}, count=1)
    async with aclosing(bus._yield_stream_results(rows, group=GROUP)) as events:
        assert await anext(events) == event
        with pytest.raises(StopAsyncIteration):
            await anext(events)

    marker = bus._processed_event_key(GROUP, event.event_id)
    assert await redis.expire(marker, 30)
    duplicate_rows = await redis.xreadgroup(GROUP, "reader", {stream: ">"}, count=1)
    async with aclosing(bus._yield_stream_results(duplicate_rows, group=GROUP)) as events:
        with pytest.raises(StopAsyncIteration):
            await anext(events)
    assert 0 < await redis.ttl(marker) <= 30
    assert await pending_is(bus, 0)

    other_rows = await redis.xreadgroup(other_group, "reader", {stream: ">"}, count=2)
    async with aclosing(bus._yield_stream_results(other_rows, group=other_group)) as events:
        assert await anext(events) == event
        with pytest.raises(StopAsyncIteration):
            await anext(events)
    assert (await redis.xpending(stream, other_group))["pending"] == 0
    assert await redis.get(bus._processed_event_key(other_group, event.event_id)) == "1"
