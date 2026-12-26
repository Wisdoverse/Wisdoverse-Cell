"""Verify serial listener recovery against disposable JetStream."""

import asyncio
import os
from collections import Counter
from contextlib import AsyncExitStack, aclosing, suppress
from uuid import uuid4

import pytest
from nats.js.api import AckPolicy, ConsumerConfig, DeliverPolicy

from shared.app.runtime import AgentRuntime
from shared.infra.nats_event_bus import STREAM_NAME, SUBJECT_PREFIX, NATSEventBus
from shared.schemas.agent import BaseAgent
from shared.schemas.event import Event

NATS_URL = os.environ.get("TEST_NATS_URL", "")
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not NATS_URL, reason="TEST_NATS_URL must provide disposable JetStream"),
]


class RecordingAgent(BaseAgent):
    def __init__(self, bus, consumer, event_type, sibling_count):
        super().__init__(consumer, "Recording Agent", subscribed_events=[event_type])
        self._event_bus = bus
        self.handled = []
        self.healthy_count = sibling_count
        self.healthy_handled = asyncio.Event()

    async def handle_event(self, event):
        self.handled.append(event.event_id)
        if event.payload["fail"]:
            raise RuntimeError("handler failed")
        self.healthy_count -= 1
        if self.healthy_count == 0:
            self.healthy_handled.set()
        return []

    async def handle_request(self, request):
        return {}


@pytest.mark.parametrize("sibling_count", [1, 3])
async def test_failed_head_cannot_exhaust_deliveries_of_healthy_siblings(sibling_count):
    unique_id = uuid4().hex
    durable = f"recovery-{unique_id}"
    event_type = f"test.recovery.{unique_id}"
    subject = f"{SUBJECT_PREFIX}.{event_type}"
    bus = NATSEventBus(NATS_URL, consumer_name=durable)
    await asyncio.wait_for(bus.connect(), timeout=10)
    try:
        # Bind to an existing durable with a short redelivery interval.
        await bus._js.add_consumer(
            STREAM_NAME,
            config=ConsumerConfig(
                durable_name=durable,
                filter_subject=subject,
                ack_policy=AckPolicy.EXPLICIT,
                ack_wait=0.25,
                max_deliver=3,
            ),
        )
        try:
            events = [
                Event.create(event_type=event_type, source_agent="test", payload={"fail": index == 0})
                for index in range(sibling_count + 1)
            ]
            for event in events:
                assert await bus.publish(event) is True
            agent = RecordingAgent(bus, durable, event_type, sibling_count)
            runtime = AgentRuntime(agent)
            runtime.start_event_loop()
            try:
                await asyncio.wait_for(agent.healthy_handled.wait(), timeout=12)
                assert agent.handled == [events[0].event_id] * 3 + [
                    event.event_id for event in events[1:]
                ]
                info = await bus._js.consumer_info(STREAM_NAME, durable)
                assert info.config.max_deliver == 3
                assert info.config.ack_wait == 0.25
            finally:
                await asyncio.wait_for(runtime.shutdown(), timeout=2)
        finally:
            await bus._js.delete_consumer(STREAM_NAME, durable)
            await bus._js.purge_stream(STREAM_NAME, subject=subject)
    finally:
        await bus.disconnect()


async def test_interrupted_delivery_preserves_siblings_and_ack_counts():
    unique_id = uuid4().hex
    durable = f"recovery-{unique_id}"
    event_type = f"test.recovery.{unique_id}"
    subject = f"{SUBJECT_PREFIX}.{event_type}"
    original = NATSEventBus(NATS_URL, consumer_name=durable)
    replacement = NATSEventBus(NATS_URL, consumer_name=durable)
    events = [Event.create(event_type=event_type, source_agent="test", payload={}) for _ in range(4)]

    async with AsyncExitStack() as cleanup:
        cleanup.push_async_callback(original.disconnect)
        cleanup.push_async_callback(replacement.disconnect)
        async with asyncio.timeout(10):
            await original.connect()
            await replacement.connect()
        jetstream = replacement._js
        cleanup.push_async_callback(jetstream.purge_stream, STREAM_NAME, subject=subject)
        for event in events:
            assert await original.publish(event) is True
        assert await original.get_pending_count(event_type, durable) == -1
        await jetstream.add_consumer(
            STREAM_NAME,
            config=ConsumerConfig(
                durable_name=durable,
                filter_subject=subject,
                ack_policy=AckPolicy.EXPLICIT,
                deliver_policy=DeliverPolicy.ALL,
                ack_wait=2,
                max_deliver=3,
            ),
        )
        cleanup.push_async_callback(jetstream.delete_consumer, STREAM_NAME, durable)

        async def wait_for_counts(ack_pending, backlog):
            async with asyncio.timeout(10):
                while True:
                    info = await jetstream.consumer_info(STREAM_NAME, durable)
                    if (info.num_ack_pending, info.num_pending) == (ack_pending, backlog):
                        return info
                    await asyncio.sleep(0.02)

        # Record public counts before asserting them so the broker recovery also runs on the base.
        pending_counts = {}
        await wait_for_counts(0, 4)
        pending_counts["before delivery"] = await original.get_pending_count(event_type, durable)
        assert await original.get_queue_length(event_type) == 4

        async with aclosing(original.subscribe([event_type])) as subscriber:
            for event in events[:2]:
                assert await asyncio.wait_for(anext(subscriber), timeout=5) == event
        interrupted = await wait_for_counts(1, 2)
        assert interrupted.ack_floor.consumer_seq == 1
        pending_counts["after interruption"] = await original.get_pending_count(event_type, durable)
        assert await original.get_queue_length(event_type) == 2

        await original.disconnect()
        pending_counts["after disconnect"] = await replacement.get_pending_count(event_type, durable)
        assert await replacement.get_queue_length(event_type) == 2

        recovered_ids = []

        async def drain():
            async with aclosing(replacement.subscribe([event_type])) as subscriber:
                async for event in subscriber:
                    recovered_ids.append(event.event_id)

        reader = asyncio.create_task(drain())
        try:
            recovered = await wait_for_counts(0, 0)
        finally:
            reader.cancel()
            with suppress(asyncio.CancelledError):
                await reader

        assert Counter(recovered_ids) == Counter(event.event_id for event in events[1:])
        assert recovered.ack_floor.stream_seq == recovered.delivered.stream_seq
        assert recovered.delivered.consumer_seq == len(events) + 1
        pending_counts["after recovery"] = await replacement.get_pending_count(event_type, durable)
        assert await replacement.get_queue_length(event_type) == 0
        assert pending_counts == {
            "before delivery": 0,
            "after interruption": 1,
            "after disconnect": 1,
            "after recovery": 0,
        }
