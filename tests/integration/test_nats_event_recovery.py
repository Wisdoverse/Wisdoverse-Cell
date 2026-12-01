"""Verify serial listener recovery against disposable JetStream."""

import asyncio
import os
from uuid import uuid4

import pytest
from nats.js.api import AckPolicy, ConsumerConfig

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
