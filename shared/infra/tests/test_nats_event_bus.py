"""
Tests for NATSEventBus, EventBusProtocol, and EventBus factory.
"""
import asyncio
import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from nats.js.errors import NotFoundError

from shared import config as _config_mod
from shared.infra import nats_event_bus as _infra_nats_mod
from shared.infra.event_bus import EventBusProtocol
from shared.infra.nats_event_bus import STREAM_NAME, SUBJECT_PREFIX, NATSEventBus
from shared.schemas.event import Event


@pytest.fixture
def bus():
    return NATSEventBus(nats_url="nats://localhost:4222", consumer_name="test-consumer")


@pytest.fixture
def connected_bus(bus):
    """Bus with mocked JetStream context, ready for publish/subscribe."""
    mock_js = AsyncMock()
    mock_nc = AsyncMock()
    mock_nc.is_connected = True
    bus._nc = mock_nc
    bus._js = mock_js
    return bus


# =============================================================================
# Protocol conformance
# =============================================================================

class TestEventBusProtocol:
    def test_nats_bus_satisfies_protocol(self):
        assert isinstance(NATSEventBus(nats_url="nats://localhost:4222"), EventBusProtocol)

    def test_redis_bus_satisfies_protocol(self):
        from shared.infra.event_bus import EventBus
        assert isinstance(EventBus(), EventBusProtocol)


# =============================================================================
# is_connected property
# =============================================================================

class TestIsConnected:
    def test_is_connected_false_when_not_connected(self, bus):
        assert bus.is_connected is False

    def test_is_connected_true_when_nc_connected(self, bus):
        mock_nc = MagicMock()
        mock_nc.is_connected = True
        bus._nc = mock_nc
        assert bus.is_connected is True

    def test_is_connected_false_when_nc_disconnected(self, bus):
        mock_nc = MagicMock()
        mock_nc.is_connected = False
        bus._nc = mock_nc
        assert bus.is_connected is False


# =============================================================================
# connect()
# =============================================================================

class TestNATSEventBusConnect:
    @pytest.mark.asyncio
    async def test_connect_creates_stream_when_not_found(self, bus):
        mock_nc = AsyncMock()
        mock_js = AsyncMock()
        mock_js.find_stream_info_by_subject.side_effect = NotFoundError
        mock_nc.jetstream = MagicMock(return_value=mock_js)

        with patch.object(_infra_nats_mod.nats, "connect", return_value=mock_nc):
            await bus.connect()

        mock_js.add_stream.assert_awaited_once()
        config = mock_js.add_stream.call_args[0][0]
        assert config.name == STREAM_NAME
        assert f"{SUBJECT_PREFIX}.>" in config.subjects
        assert config.num_replicas == 1
        assert config.max_age == 7 * 24 * 3600

    @pytest.mark.asyncio
    async def test_connect_uses_configured_stream_replicas(self):
        bus = NATSEventBus(
            nats_url="nats://localhost:4222",
            consumer_name="test-consumer",
            stream_replicas=3,
        )
        mock_nc = AsyncMock()
        mock_js = AsyncMock()
        mock_js.find_stream_info_by_subject.side_effect = NotFoundError
        mock_nc.jetstream = MagicMock(return_value=mock_js)

        with patch.object(_infra_nats_mod.nats, "connect", return_value=mock_nc):
            await bus.connect()

        config = mock_js.add_stream.call_args[0][0]
        assert config.num_replicas == 3

    @pytest.mark.asyncio
    async def test_connect_reuses_existing_stream(self, bus):
        mock_nc = AsyncMock()
        mock_js = AsyncMock()
        mock_js.find_stream_info_by_subject.return_value = MagicMock()
        mock_nc.jetstream = MagicMock(return_value=mock_js)

        with patch.object(_infra_nats_mod.nats, "connect", return_value=mock_nc):
            await bus.connect()

        mock_js.add_stream.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_connect_supports_newer_find_stream_name_api(self, bus):
        mock_nc = AsyncMock()
        mock_js = SimpleNamespace(
            find_stream_name_by_subject=AsyncMock(return_value=STREAM_NAME),
            add_stream=AsyncMock(),
        )
        mock_nc.jetstream = MagicMock(return_value=mock_js)

        with patch.object(_infra_nats_mod.nats, "connect", return_value=mock_nc):
            await bus.connect()

        mock_js.find_stream_name_by_subject.assert_awaited_once_with(
            f"{SUBJECT_PREFIX}.>"
        )
        mock_js.add_stream.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_connect_propagates_auth_error(self, bus):
        """Non-NotFoundError exceptions should propagate, not create stream."""
        mock_nc = AsyncMock()
        mock_js = AsyncMock()
        mock_js.find_stream_info_by_subject.side_effect = PermissionError("no auth")
        mock_nc.jetstream = MagicMock(return_value=mock_js)

        with patch.object(_infra_nats_mod.nats, "connect", return_value=mock_nc):
            with pytest.raises(PermissionError, match="no auth"):
                await bus.connect()

    @pytest.mark.asyncio
    async def test_connect_passes_multi_server_urls(self, bus):
        bus._nats_url = "nats://nats-1:4222,nats://nats-2:4222,nats://nats-3:4222"
        mock_nc = AsyncMock()
        mock_js = AsyncMock()
        mock_js.find_stream_info_by_subject.return_value = MagicMock()
        mock_nc.jetstream = MagicMock(return_value=mock_js)

        with patch.object(_infra_nats_mod.nats, "connect", return_value=mock_nc) as mock_connect:
            await bus.connect()

        call_kwargs = mock_connect.call_args
        assert len(call_kwargs.kwargs["servers"]) == 3

    @pytest.mark.asyncio
    async def test_connect_registers_lifecycle_callbacks(self, bus):
        mock_nc = AsyncMock()
        mock_js = AsyncMock()
        mock_js.find_stream_info_by_subject.return_value = MagicMock()
        mock_nc.jetstream = MagicMock(return_value=mock_js)

        with patch.object(_infra_nats_mod.nats, "connect", return_value=mock_nc) as mock_connect:
            await bus.connect()

        call_kwargs = mock_connect.call_args.kwargs
        assert call_kwargs["error_cb"] is not None
        assert call_kwargs["disconnected_cb"] is not None
        assert call_kwargs["reconnected_cb"] is not None
        assert call_kwargs["closed_cb"] is not None


# =============================================================================
# publish()
# =============================================================================

class TestNATSEventBusPublish:
    @pytest.mark.asyncio
    async def test_publish_serializes_event(self, connected_bus):
        mock_ack = MagicMock(seq=42)
        connected_bus._js.publish.return_value = mock_ack

        event = Event(
            event_id="evt_test123",
            event_type="requirement.confirmed",
            source_agent="test-agent",
            payload={"key": "value"},
            metadata={"trace_id": "trace-123"},
        )
        result = await connected_bus.publish(event)

        assert result is True
        connected_bus._js.publish.assert_awaited_once()
        call_args = connected_bus._js.publish.call_args
        assert call_args[0][0] == f"{SUBJECT_PREFIX}.requirement.confirmed"
        assert b"evt_test123" in call_args[0][1]
        assert call_args.kwargs["headers"] == {
            "Nats-Msg-Id": "evt_test123",
            "trace-id": "trace-123",
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error_type", [ConnectionError, RuntimeError, TimeoutError])
    @pytest.mark.parametrize(
        "error_message",
        ["synthetic JetStream failure", "synthetic JetStream failure\nwith detail"],
    )
    async def test_publish_returns_false_on_error(self, connected_bus, error_type, error_message):
        connected_bus._js.publish.side_effect = error_type(error_message)

        event = Event(
            event_id="evt_fail",
            event_type="requirement.confirmed",
            source_agent="test-agent",
            payload={"key": "value"},
        )
        with patch.object(_infra_nats_mod, "logger") as mock_logger:
            result = await connected_bus.publish(event)

        assert result is False
        mock_logger.error.assert_called_once_with(
            "nats_event_publish_failed",
            event_id=event.event_id,
            event_type=event.event_type,
            error_type=error_type.__name__,
        )

    @pytest.mark.asyncio
    async def test_publish_raises_when_not_connected(self, bus):
        event = Event(
            event_id="evt_noconn",
            event_type="requirement.confirmed",
            source_agent="test-agent",
            payload={},
        )
        with pytest.raises(RuntimeError, match="connect.*must be called"):
            await bus.publish(event)

    @pytest.mark.asyncio
    async def test_publish_returns_false_when_seq_zero(self, connected_bus):
        mock_ack = MagicMock(seq=0)
        connected_bus._js.publish.return_value = mock_ack

        event = Event(
            event_id="evt_dup",
            event_type="requirement.confirmed",
            source_agent="test-agent",
            payload={},
        )
        result = await connected_bus.publish(event)
        assert result is False


# =============================================================================
# subscribe()
# =============================================================================

class TestNATSEventBusSubscribe:
    @pytest.mark.asyncio
    async def test_cancelling_idle_fetch_unsubscribes_pull_inbox(self, connected_bus):
        fetching = asyncio.Event()

        async def idle_fetch(**kwargs):
            fetching.set()
            await asyncio.Event().wait()

        sub = AsyncMock()
        sub.fetch.side_effect = idle_fetch
        connected_bus._js.pull_subscribe.return_value = sub
        events = connected_bus.subscribe(["requirement.confirmed"])
        task = asyncio.create_task(anext(events))
        try:
            await asyncio.wait_for(fetching.wait(), timeout=1)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        sub.unsubscribe.assert_awaited_once()
        connected_bus._js.delete_consumer.assert_not_called()

    @pytest.mark.asyncio
    async def test_closing_at_yield_leaves_messages_unacked_and_unsubscribes(self, connected_bus):
        event = Event.create(
            event_type="requirement.confirmed", source_agent="test-agent", payload={}
        )
        msg = MagicMock(data=event.model_dump_json().encode())
        msg.ack = AsyncMock()
        msg.nak = AsyncMock()
        sub = AsyncMock()
        sub.fetch.return_value = [msg]
        connected_bus._js.pull_subscribe.return_value = sub

        events = connected_bus.subscribe([event.event_type])
        assert await anext(events) == event
        await events.aclose()

        sub.unsubscribe.assert_awaited_once()
        msg.ack.assert_not_awaited()
        msg.nak.assert_not_awaited()
        connected_bus._js.delete_consumer.assert_not_called()

    @pytest.mark.asyncio
    async def test_subscribe_yields_parsed_events(self, connected_bus):
        event = Event(
            event_id="evt_sub1",
            event_type="requirement.confirmed",
            source_agent="test-agent",
            payload={"data": "test"},
        )
        mock_msg = MagicMock()
        mock_msg.data = event.model_dump_json().encode()
        mock_msg.subject = f"{SUBJECT_PREFIX}.requirement.confirmed"
        mock_msg.ack = AsyncMock()

        mock_sub = AsyncMock()
        # First fetch returns messages, second raises CancelledError to exit
        mock_sub.fetch = AsyncMock(side_effect=[[mock_msg], asyncio.CancelledError()])
        connected_bus._js.pull_subscribe = AsyncMock(return_value=mock_sub)

        events = []
        with pytest.raises(asyncio.CancelledError):
            async for evt in connected_bus.subscribe(["requirement.confirmed"]):
                events.append(evt)

        assert len(events) == 1
        assert events[0].event_id == "evt_sub1"
        mock_msg.ack.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_subscribe_skips_duplicate_after_successful_processing(self, connected_bus):
        event = Event(
            event_id="evt_replayed_after_ack_loss",
            event_type="requirement.confirmed",
            source_agent="test-agent",
            payload={"data": "test"},
        )
        first_msg = MagicMock()
        first_msg.data = event.model_dump_json().encode()
        first_msg.subject = f"{SUBJECT_PREFIX}.requirement.confirmed"
        first_msg.ack = AsyncMock()

        replayed_msg = MagicMock()
        replayed_msg.data = event.model_dump_json().encode()
        replayed_msg.subject = f"{SUBJECT_PREFIX}.requirement.confirmed"
        replayed_msg.ack = AsyncMock()

        mock_sub = AsyncMock()
        mock_sub.fetch = AsyncMock(
            side_effect=[[first_msg, replayed_msg], asyncio.CancelledError()]
        )
        connected_bus._js.pull_subscribe = AsyncMock(return_value=mock_sub)

        events = []
        with pytest.raises(asyncio.CancelledError):
            async for evt in connected_bus.subscribe(["requirement.confirmed"]):
                events.append(evt)

        assert [event.event_id for event in events] == ["evt_replayed_after_ack_loss"]
        first_msg.ack.assert_awaited_once()
        replayed_msg.ack.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_subscribe_naks_on_parse_error(self, connected_bus):
        mock_msg = MagicMock()
        mock_msg.data = b"invalid json{{"
        mock_msg.subject = f"{SUBJECT_PREFIX}.requirement.confirmed"
        mock_msg.nak = AsyncMock()

        mock_sub = AsyncMock()
        mock_sub.fetch = AsyncMock(side_effect=[[mock_msg], asyncio.CancelledError()])
        connected_bus._js.pull_subscribe = AsyncMock(return_value=mock_sub)

        events = []
        with patch.object(_infra_nats_mod.logger, "error") as log_error:
            with pytest.raises(asyncio.CancelledError):
                async for evt in connected_bus.subscribe(["requirement.confirmed"]):
                    events.append(evt)

        assert len(events) == 0
        mock_msg.nak.assert_awaited_once()
        log_kwargs = log_error.call_args.kwargs
        assert "data_preview" not in log_kwargs
        assert log_kwargs["payload_bytes"] == len(mock_msg.data)
        assert log_kwargs["payload_sha256"] == hashlib.sha256(mock_msg.data).hexdigest()

    @pytest.mark.asyncio
    async def test_subscribe_continues_on_timeout(self, connected_bus):
        import nats.errors

        event = Event(
            event_id="evt_after_timeout",
            event_type="requirement.confirmed",
            source_agent="test-agent",
            payload={},
        )
        mock_msg = MagicMock()
        mock_msg.data = event.model_dump_json().encode()
        mock_msg.subject = f"{SUBJECT_PREFIX}.requirement.confirmed"
        mock_msg.ack = AsyncMock()

        mock_sub = AsyncMock()
        # Timeout first, then a message, then cancel
        mock_sub.fetch = AsyncMock(
            side_effect=[nats.errors.TimeoutError(), [mock_msg], asyncio.CancelledError()]
        )
        connected_bus._js.pull_subscribe = AsyncMock(return_value=mock_sub)

        events = []
        with pytest.raises(asyncio.CancelledError):
            async for evt in connected_bus.subscribe(["requirement.confirmed"]):
                events.append(evt)

        assert len(events) == 1
        assert events[0].event_id == "evt_after_timeout"

    @pytest.mark.asyncio
    async def test_subscribe_raises_when_not_connected(self, bus):
        with pytest.raises(RuntimeError, match="connect.*must be called"):
            async for _ in bus.subscribe(["requirement.confirmed"]):
                pass


# =============================================================================
# disconnect()
# =============================================================================


class TestNATSEventBusDisconnect:
    @pytest.mark.asyncio
    async def test_disconnect_closes_connection(self, bus):
        mock_nc = AsyncMock()
        mock_nc.is_closed = False
        bus._nc = mock_nc

        await bus.disconnect()

        mock_nc.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_disconnect_noop_when_already_closed(self, bus):
        mock_nc = AsyncMock()
        mock_nc.is_closed = True
        bus._nc = mock_nc

        await bus.disconnect()

        mock_nc.close.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_disconnect_noop_when_no_connection(self, bus):
        await bus.disconnect()  # Should not raise


# =============================================================================
# get_queue_length / get_all_queue_lengths
# =============================================================================

class TestNATSEventBusQueueLength:
    @pytest.mark.asyncio
    async def test_get_queue_length_returns_pending(self, connected_bus):
        mock_info = MagicMock(num_pending=15, num_ack_pending=3)
        connected_bus._js.consumer_info.return_value = mock_info

        result = await connected_bus.get_queue_length("requirement.confirmed")
        assert result == 15

    @pytest.mark.parametrize(
        ("num_pending", "num_ack_pending", "expected"),
        [(0, 0, 0), (5, 0, 0), (0, 3, 3), (5, 3, 3), (5, None, -1)],
    )
    @pytest.mark.asyncio
    async def test_get_pending_count_returns_ack_pending_for_configured_consumer(
        self, connected_bus, num_pending, num_ack_pending, expected
    ):
        connected_bus._js.consumer_info.return_value = MagicMock(
            num_pending=num_pending, num_ack_pending=num_ack_pending
        )

        result = await connected_bus.get_pending_count("unrelated.event", "other-group")

        assert result == expected
        connected_bus._js.consumer_info.assert_awaited_once_with(STREAM_NAME, "test-consumer")

    @pytest.mark.asyncio
    async def test_get_pending_count_returns_negative_on_lookup_error(self, connected_bus):
        connected_bus._js.consumer_info.side_effect = Exception("consumer not found")

        result = await connected_bus.get_pending_count("requirement.confirmed", "test-group")

        assert result == -1

    @pytest.mark.asyncio
    async def test_get_queue_length_returns_negative_on_error(self, connected_bus):
        connected_bus._js.consumer_info.side_effect = Exception("consumer not found")

        result = await connected_bus.get_queue_length("requirement.confirmed")
        assert result == -1

    @pytest.mark.asyncio
    async def test_get_queue_length_returns_negative_when_not_connected(self, bus):
        result = await bus.get_queue_length("requirement.confirmed")
        assert result == -1

    @pytest.mark.asyncio
    async def test_get_all_queue_lengths(self, connected_bus):
        mock_info = MagicMock(num_pending=10, num_ack_pending=4, num_redelivered=2)
        connected_bus._js.consumer_info.return_value = mock_info

        result = await connected_bus.get_all_queue_lengths()
        assert result == {"pending": 10, "redelivered": 2}

    @pytest.mark.asyncio
    async def test_get_all_queue_lengths_returns_empty_on_error(self, connected_bus):
        connected_bus._js.consumer_info.side_effect = Exception("fail")

        result = await connected_bus.get_all_queue_lengths()
        assert result == {}

    @pytest.mark.asyncio
    async def test_get_dead_letter_count_sets_zero_dlq_length(self, bus):
        with patch.object(_infra_nats_mod, "EVENT_DLQ_LENGTH") as dlq_length:
            result = await bus.get_dead_letter_count()

        assert result == 0
        dlq_length.set.assert_called_once_with(0)


# =============================================================================
# Factory
# =============================================================================


class TestEventBusFactory:
    def test_factory_creates_redis_by_default(self):
        from shared.infra.event_bus import EventBus, create_event_bus

        with patch.object(_config_mod, "settings") as mock_settings:
            mock_settings.event_bus_backend = "redis"
            mock_settings.redis_event_bus_url = "redis://localhost:6379/0"

            bus = create_event_bus()
            assert isinstance(bus, EventBus)

    def test_factory_creates_nats_when_configured(self):
        from shared.infra.event_bus import create_event_bus

        with patch.object(_config_mod, "settings") as mock_settings:
            mock_settings.event_bus_backend = "nats"
            mock_settings.nats_url = "nats://localhost:4222"
            mock_settings.nats_stream_replicas = 1
            mock_settings.event_bus_consumer_name = ""
            mock_settings.otel_service_name = "ai-core"

            bus = create_event_bus()
            assert isinstance(bus, NATSEventBus)
            assert bus._consumer_name == "ai-core"
            assert bus._stream_replicas == 1

    def test_factory_uses_configured_nats_consumer_name(self):
        from shared.infra.event_bus import create_event_bus

        with patch.object(_config_mod, "settings") as mock_settings:
            mock_settings.event_bus_backend = "nats"
            mock_settings.nats_url = "nats://localhost:4222"
            mock_settings.nats_stream_replicas = 3
            mock_settings.event_bus_consumer_name = "qa-agent"
            mock_settings.otel_service_name = "ai-core"

            bus = create_event_bus()
            assert isinstance(bus, NATSEventBus)
            assert bus._consumer_name == "qa-agent"
            assert bus._stream_replicas == 3

    def test_factory_override_backend_parameter(self):
        from shared.infra.event_bus import create_event_bus

        with patch.object(_config_mod, "settings") as mock_settings:
            mock_settings.event_bus_backend = "redis"
            mock_settings.nats_url = "nats://localhost:4222"
            mock_settings.nats_stream_replicas = 2
            mock_settings.event_bus_consumer_name = ""
            mock_settings.otel_service_name = "pjm-agent"

            bus = create_event_bus(backend="nats")
            assert isinstance(bus, NATSEventBus)
            assert bus._consumer_name == "pjm-agent"
            assert bus._stream_replicas == 2

    def test_factory_raises_on_unknown_backend(self):
        from shared.infra.event_bus import create_event_bus

        with patch.object(_config_mod, "settings") as mock_settings:
            mock_settings.event_bus_backend = "kafka"
            with pytest.raises(ValueError, match="Unknown EVENT_BUS_BACKEND"):
                create_event_bus()

    def test_factory_normalizes_case_and_whitespace(self):
        from shared.infra.event_bus import create_event_bus

        with patch.object(_config_mod, "settings") as mock_settings:
            mock_settings.nats_url = "nats://localhost:4222"
            mock_settings.nats_stream_replicas = 1
            mock_settings.event_bus_consumer_name = ""
            mock_settings.otel_service_name = "ai-core"

            bus = create_event_bus(backend=" NATS ")
            assert isinstance(bus, NATSEventBus)
