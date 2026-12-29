"""Unit tests for shared.infra.event_bus.EventBus (Redis Streams)."""

import asyncio
import hashlib
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from shared.infra import event_bus as _event_bus_mod


@pytest.fixture
def mock_redis():
    r = AsyncMock()
    r.xadd = AsyncMock(return_value="1234567890-0")
    r.xack = AsyncMock(return_value=1)
    r.xautoclaim = AsyncMock(return_value=("0-0", [], []))
    r.xgroup_create = AsyncMock()
    r.xreadgroup = AsyncMock(return_value=[])
    r.get = AsyncMock(return_value=None)
    r.set = AsyncMock(return_value=True)
    r.eval = AsyncMock(return_value=1)
    r.xlen = AsyncMock(return_value=0)
    r.xpending = AsyncMock(return_value={"pending": 0})
    r.xrevrange = AsyncMock(return_value=[])
    r.close = AsyncMock()
    return r


@pytest.fixture
def bus(mock_redis):
    with patch.object(_event_bus_mod, "create_event_bus"):
        from shared.infra.event_bus import EventBus

    b = EventBus(redis_url="redis://:secret@localhost:6379/0")
    b._redis = mock_redis  # skip actual connect
    return b


def _make_event():
    with patch.object(_event_bus_mod, "create_event_bus"):
        from shared.schemas.event import Event

    return Event.create(
        event_type="sync.completed",
        source_agent="test",
        payload={"k": "v"},
    )


def _async_scan(keys):
    async def _iterator(*args, **kwargs):
        for key in keys:
            yield key

    return _iterator


# ── _safe_url ────────────────────────────────────────────────────────

def test_safe_url_masks_password(bus):
    result = bus._safe_url("redis://:secret@host:6379/0")
    assert result == "redis://:***@host:6379/0"
    assert "secret" not in result


def test_safe_url_no_password(bus):
    url = "redis://host:6379/0"
    assert bus._safe_url(url) == url


# ── _get_stream_key ─────────────────────────────────────────────────

def test_get_stream_key(bus):
    """Stream key is always {prefix}:{event_type} — no group suffix."""
    result = bus._get_stream_key("sync.completed")
    assert result == "wisdoverse-cell:events:sync.completed"


# ── subscribe / pending replay ───────────────────────────────────────

@pytest.mark.asyncio
async def test_subscribe_claims_pending_up_to_limit_before_reading_new_messages(
    bus, mock_redis, monkeypatch
):
    monkeypatch.setattr(_event_bus_mod.settings, "event_bus_pending_claim_idle_ms", 60_000)
    monkeypatch.setattr(_event_bus_mod.settings, "event_bus_pending_claim_count", 2)
    monkeypatch.setattr(_event_bus_mod.settings, "event_handler_timeout_seconds", 10)
    first_pending = _make_event()
    second_pending = _make_event()
    new_event = _make_event()
    stream_key = bus._get_stream_key("sync.completed")

    mock_redis.xautoclaim.side_effect = [
        ("101-0", [("100-0", {"data": first_pending.model_dump_json()})], []),
        ("102-0", [("101-0", {"data": second_pending.model_dump_json()})], []),
    ]
    mock_redis.xreadgroup = AsyncMock(
        return_value=[(stream_key, [("103-0", {"data": new_event.model_dump_json()})])]
    )

    subscription = bus.subscribe(["sync.completed"], timeout=1, group="qa-agent")
    first = await anext(subscription)
    second = await anext(subscription)
    third = await anext(subscription)
    await subscription.aclose()

    assert [first, second, third] == [first_pending, second_pending, new_event]
    mock_redis.xreadgroup.assert_awaited_once()
    assert mock_redis.xreadgroup.await_args.kwargs["block"] is None
    consumer = mock_redis.xreadgroup.await_args.kwargs["consumername"]
    assert mock_redis.xautoclaim.await_args_list == [
        call(stream_key, "qa-agent", consumer, min_idle_time=60_000, start_id=start_id, count=1)
        for start_id in ("0-0", "101-0")
    ]
    completion = mock_redis.eval.await_args_list[0].args
    assert completion[0] == _event_bus_mod._ACK_WITH_PROCESSING_LOCK
    assert completion[-4:] == ("qa-agent", "100-0", 604_800, 1)
    mock_redis.xack.assert_not_awaited()


def test_pending_claim_idle_exceeds_handler_timeout(bus, monkeypatch):
    monkeypatch.setattr(_event_bus_mod.settings, "event_bus_pending_claim_idle_ms", 1_000)
    monkeypatch.setattr(_event_bus_mod.settings, "event_handler_timeout_seconds", 5)

    assert bus._pending_claim_idle_ms() == 6_000


def test_processing_lock_ttl_exceeds_handler_timeout(bus, monkeypatch):
    monkeypatch.setattr(_event_bus_mod.settings, "event_bus_processing_lock_ttl_seconds", 1)
    monkeypatch.setattr(_event_bus_mod.settings, "event_handler_timeout_seconds", 5)

    assert bus._processing_lock_ttl_seconds() == 65


@pytest.mark.asyncio
async def test_successful_event_is_atomically_marked_and_acked(bus, mock_redis):
    event = _make_event()
    stream_key = bus._get_stream_key("sync.completed")
    generator = bus._yield_stream_results(
        [(stream_key, [("100-0", {"data": event.model_dump_json()})])],
        group="qa-agent",
    )

    received = await anext(generator)
    assert received.event_id == event.event_id

    with pytest.raises(StopAsyncIteration):
        await anext(generator)

    processed_key = f"wisdoverse-cell:events:processed:qa-agent:{event.event_id}"
    processing_key = f"wisdoverse-cell:events:processing:qa-agent:{event.event_id}"
    _, token = mock_redis.set.await_args_list[0].args
    mock_redis.set.assert_awaited_once_with(processing_key, token, nx=True, ex=360)
    mock_redis.eval.assert_awaited_once_with(
        _event_bus_mod._ACK_WITH_PROCESSING_LOCK,
        3,
        processing_key,
        processed_key,
        stream_key,
        token,
        "qa-agent",
        "100-0",
        604_800,
        1,
    )
    mock_redis.xack.assert_not_awaited()


@pytest.mark.asyncio
async def test_subscribe_skips_processed_duplicate_and_acks(bus, mock_redis):
    stream_key = bus._get_stream_key("sync.completed")
    duplicate_event = _make_event()
    next_event = _make_event()
    mock_redis.get.side_effect = ["1", None]
    mock_redis.xreadgroup = AsyncMock(
        return_value=[
            (
                stream_key,
                [
                    ("100-0", {"data": duplicate_event.model_dump_json()}),
                    ("101-0", {"data": next_event.model_dump_json()}),
                ],
            )
        ]
    )

    subscription = bus.subscribe(["sync.completed"], timeout=1, group="qa-agent")
    received = await anext(subscription)
    await subscription.aclose()

    assert received.event_id == next_event.event_id
    assert mock_redis.eval.await_args_list[0].args[-3:] == ("100-0", 604_800, 0)
    mock_redis.xack.assert_not_awaited()
    assert all(call.kwargs["nx"] for call in mock_redis.set.await_args_list)


@pytest.mark.asyncio
async def test_subscribe_leaves_in_progress_duplicate_unacked(bus, mock_redis):
    stream_key = bus._get_stream_key("sync.completed")
    locked_event = _make_event()
    next_event = _make_event()
    mock_redis.set.side_effect = [False, True]
    mock_redis.xreadgroup = AsyncMock(
        return_value=[
            (
                stream_key,
                [
                    ("100-0", {"data": locked_event.model_dump_json()}),
                    ("101-0", {"data": next_event.model_dump_json()}),
                ],
            )
        ]
    )

    subscription = bus.subscribe(["sync.completed"], timeout=1, group="qa-agent")
    received = await anext(subscription)
    await subscription.aclose()

    assert received.event_id == next_event.event_id
    assert call(stream_key, "qa-agent", "100-0") not in mock_redis.xack.await_args_list


@pytest.mark.asyncio
async def test_subscribe_invalid_pending_message_goes_to_dlq(bus, mock_redis):
    stream_key = bus._get_stream_key("sync.completed")
    valid_event = _make_event()
    mock_redis.xautoclaim.side_effect = [
        ("0-0", [("100-0", {"data": "{bad-json"})], []),
        ("0-0", [], []),
    ]
    mock_redis.xreadgroup = AsyncMock(
        return_value=[(stream_key, [("101-0", {"data": valid_event.model_dump_json()})])]
    )

    subscription = bus.subscribe(["sync.completed"], timeout=1, group="qa-agent")
    received = await anext(subscription)
    await subscription.aclose()

    assert received.event_id == valid_event.event_id
    mock_redis.xack.assert_any_await(stream_key, "qa-agent", "100-0")
    dlq_call = mock_redis.xadd.call_args
    assert dlq_call.args[0] == "wisdoverse-cell:events:dlq.failed"


@pytest.mark.asyncio
async def test_failed_raw_dlq_write_leaves_input_unacked(bus, mock_redis):
    mock_redis.xadd.side_effect = ConnectionError("DLQ unavailable")
    stream_key = bus._get_stream_key("sync.completed")
    events = bus._yield_stream_results(
        [(stream_key, [("100-0", {"data": "{bad-json"})])],
        group="qa-agent",
    )

    with pytest.raises(ConnectionError, match="DLQ unavailable"):
        await anext(events)

    mock_redis.xack.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_completion_releases_lock_without_direct_ack(bus, mock_redis):
    mock_redis.eval.side_effect = [ConnectionError("completion unavailable"), 1]
    event = _make_event()
    stream_key = bus._get_stream_key(event.event_type)
    events = bus._yield_stream_results(
        [(stream_key, [("100-0", {"data": event.model_dump_json()})])],
        group="qa-agent",
    )

    assert await anext(events) == event
    with pytest.raises(ConnectionError, match="completion unavailable"):
        await anext(events)

    mock_redis.xack.assert_not_awaited()
    assert [command.args[0] for command in mock_redis.eval.await_args_list] == [
        _event_bus_mod._ACK_WITH_PROCESSING_LOCK,
        _event_bus_mod._RELEASE_PROCESSING_LOCK,
    ]


@pytest.mark.asyncio
async def test_subscribe_advances_empty_claim_page_without_blocking(bus, mock_redis):
    event = _make_event()
    mock_redis.xautoclaim.side_effect = [
        ("200-0", [], []),
        ("0-0", [("200-0", {"data": event.model_dump_json()})], []),
    ]

    subscription = bus.subscribe(["sync.completed"], group="qa-agent")
    assert await anext(subscription) == event
    await subscription.aclose()

    assert [claim.kwargs["start_id"] for claim in mock_redis.xautoclaim.await_args_list] == [
        "0-0", "200-0",
    ]
    mock_redis.xreadgroup.assert_awaited_once()
    assert mock_redis.xreadgroup.await_args.kwargs["block"] is None
    mock_redis.xack.assert_not_awaited()
    mock_redis.eval.assert_awaited_once()


@pytest.mark.asyncio
async def test_idle_subscription_propagates_cancellation(bus, mock_redis):
    entered_read = asyncio.Event()

    async def blocked_read(**kwargs):
        assert kwargs["block"] == 1000
        entered_read.set()
        await asyncio.Event().wait()

    mock_redis.xreadgroup.side_effect = blocked_read
    subscription = bus.subscribe(["sync.completed"], group="qa-agent")
    listener = asyncio.create_task(anext(subscription))
    try:
        await asyncio.wait_for(entered_read.wait(), timeout=1)
    finally:
        listener.cancel()
        with pytest.raises(asyncio.CancelledError):
            await listener


@pytest.mark.asyncio
async def test_subscribe_creates_default_group_when_group_not_supplied(bus, mock_redis):
    stream_key = bus._get_stream_key("sync.completed")
    event = _make_event()
    mock_redis.xautoclaim = AsyncMock(return_value=("0-0", [], []))
    mock_redis.xreadgroup = AsyncMock(
        return_value=[(stream_key, [("101-0", {"data": event.model_dump_json()})])]
    )

    subscription = bus.subscribe(["sync.completed"], timeout=1)
    received = await anext(subscription)
    await subscription.aclose()

    assert received.event_id == event.event_id
    mock_redis.xgroup_create.assert_awaited_once_with(
        stream_key,
        "default",
        id="0",
        mkstream=True,
    )
    assert mock_redis.xreadgroup.call_args.kwargs["groupname"] == "default"


# ── publish ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_publish_calls_xadd(bus, mock_redis):
    event = _make_event()

    result = await bus.publish(event)

    assert result is True
    mock_redis.xadd.assert_awaited_once()
    call_args = mock_redis.xadd.call_args
    # First arg is stream key
    assert call_args.args[0] == "wisdoverse-cell:events:sync.completed"
    # Second arg is field dict with "data" key
    assert "data" in call_args.args[1]


@pytest.mark.asyncio
async def test_publish_uses_approximate_maxlen(bus, mock_redis):
    event = _make_event()

    await bus.publish(event)

    call_kwargs = mock_redis.xadd.call_args.kwargs
    assert call_kwargs.get("approximate") is True
    assert "maxlen" in call_kwargs


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [ConnectionError, RuntimeError, TimeoutError])
@pytest.mark.parametrize(
    "error_message",
    ["synthetic Redis failure", "synthetic Redis failure\nwith detail"],
)
async def test_publish_returns_false_on_error(bus, mock_redis, error_type, error_message):
    mock_redis.xadd.side_effect = error_type(error_message)
    event = _make_event()

    with patch.object(_event_bus_mod, "logger") as mock_logger:
        result = await bus.publish(event)

    assert result is False
    mock_logger.error.assert_called_once_with(
        "event_publish_failed",
        event_id=event.event_id,
        event_type=event.event_type,
        error_type=error_type.__name__,
    )


# ── dead letter queue ────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_publish_dlq_writes_observable_failed_event(bus, mock_redis):
    with patch.object(_event_bus_mod, "create_event_bus"):
        from shared.schemas.event import Event

    event = Event.create(
        event_type="sync.completed",
        source_agent="test",
        payload={"k": "v"},
        trace_id="trace_dlq",
    )

    await bus.publish_dlq(event, "handler exploded", "analysis-module")

    mock_redis.xadd.assert_awaited_once()
    call_args = mock_redis.xadd.call_args
    assert call_args.args[0] == "wisdoverse-cell:events:dlq.failed"

    dlq_event = Event.model_validate_json(call_args.args[1]["data"])
    assert dlq_event.event_type == "dlq.failed"
    assert dlq_event.source_agent == "analysis-module"
    assert dlq_event.metadata.trace_id == "trace_dlq"
    assert dlq_event.payload["original_event_id"] == event.event_id
    assert dlq_event.payload["failed_by_agent"] == "analysis-module"
    assert dlq_event.payload["failure_stage"] == "handler"
    assert dlq_event.payload["error"] == "handler exploded"


@pytest.mark.asyncio
async def test_publish_dlq_updates_dead_letter_metrics(bus, mock_redis):
    event = _make_event()
    mock_redis.xlen = AsyncMock(return_value=7)

    with patch.object(_event_bus_mod, "EVENT_DLQ_MESSAGES_TOTAL") as dlq_total, \
         patch.object(_event_bus_mod, "EVENT_DLQ_LENGTH") as dlq_length, \
         patch.object(_event_bus_mod, "EVENT_QUEUE_LENGTH_BY_TYPE") as queue_length:
        dlq_counter = MagicMock()
        dlq_total.labels.return_value = dlq_counter
        queue_gauge = MagicMock()
        queue_length.labels.return_value = queue_gauge

        await bus.publish_dlq(event, "handler exploded", "analysis-module")

    dlq_total.labels.assert_called_once_with(
        failure_stage="handler",
        agent_id="analysis-module",
    )
    dlq_counter.inc.assert_called_once_with()
    dlq_length.set.assert_called_once_with(7)
    queue_length.labels.assert_called_once_with(event_type="dlq.failed")
    queue_gauge.set.assert_called_once_with(7)


@pytest.mark.asyncio
async def test_publish_raw_dlq_writes_validation_failure(bus, mock_redis):
    await bus.publish_raw_dlq(
        raw_event_data="{bad-json",
        error="validation failed",
        agent_id="requirement-manager",
    )

    call_args = mock_redis.xadd.call_args
    assert call_args.args[0] == "wisdoverse-cell:events:dlq.failed"

    from shared.schemas.event import Event

    dlq_event = Event.model_validate_json(call_args.args[1]["data"])
    assert dlq_event.payload["original_event_id"] is None
    assert dlq_event.payload["failure_stage"] == "validation"
    assert dlq_event.payload["original_payload"] == {
        "raw_event_data_bytes": len(b"{bad-json"),
        "raw_event_data_sha256": hashlib.sha256(b"{bad-json").hexdigest(),
    }


@pytest.mark.asyncio
async def test_publish_raw_dlq_updates_validation_metrics(bus, mock_redis):
    mock_redis.xlen = AsyncMock(return_value=3)

    with patch.object(_event_bus_mod, "EVENT_DLQ_MESSAGES_TOTAL") as dlq_total, \
         patch.object(_event_bus_mod, "EVENT_DLQ_LENGTH") as dlq_length, \
         patch.object(_event_bus_mod, "EVENT_QUEUE_LENGTH_BY_TYPE") as queue_length:
        dlq_counter = MagicMock()
        dlq_total.labels.return_value = dlq_counter
        queue_gauge = MagicMock()
        queue_length.labels.return_value = queue_gauge

        await bus.publish_raw_dlq(
            raw_event_data="{bad-json",
            error="validation failed",
            agent_id="requirement-manager",
        )

    dlq_total.labels.assert_called_once_with(
        failure_stage="validation",
        agent_id="requirement-manager",
    )
    dlq_counter.inc.assert_called_once_with()
    dlq_length.set.assert_called_once_with(3)
    queue_length.labels.assert_called_once_with(event_type="dlq.failed")
    queue_gauge.set.assert_called_once_with(3)


@pytest.mark.asyncio
async def test_get_dead_letter_count_uses_dlq_stream(bus, mock_redis):
    mock_redis.xlen = AsyncMock(return_value=2)

    result = await bus.get_dead_letter_count()

    assert result == 2
    mock_redis.xlen.assert_awaited_once_with("wisdoverse-cell:events:dlq.failed")


@pytest.mark.asyncio
async def test_get_dead_letter_count_updates_length_metrics(bus, mock_redis):
    mock_redis.xlen = AsyncMock(return_value=2)

    with patch.object(_event_bus_mod, "EVENT_DLQ_LENGTH") as dlq_length, \
         patch.object(_event_bus_mod, "EVENT_QUEUE_LENGTH_BY_TYPE") as queue_length:
        queue_gauge = MagicMock()
        queue_length.labels.return_value = queue_gauge

        result = await bus.get_dead_letter_count()

    assert result == 2
    dlq_length.set.assert_called_once_with(2)
    queue_length.labels.assert_called_once_with(event_type="dlq.failed")
    queue_gauge.set.assert_called_once_with(2)


@pytest.mark.asyncio
async def test_get_all_queue_lengths_ignores_idempotency_keys(bus, mock_redis):
    mock_redis.scan_iter = _async_scan(
        [
            "wisdoverse-cell:events:sync.completed",
            "wisdoverse-cell:events:processed:qa-agent:evt_1",
            "wisdoverse-cell:events:processing:qa-agent:evt_2",
        ]
    )
    mock_redis.xlen = AsyncMock(return_value=3)

    result = await bus.get_all_queue_lengths()

    assert result == {"sync.completed": 3}
    mock_redis.xlen.assert_awaited_once_with("wisdoverse-cell:events:sync.completed")


@pytest.mark.asyncio
async def test_get_all_queue_lengths_updates_per_stream_metrics(bus, mock_redis):
    mock_redis.scan_iter = _async_scan(
        [
            "wisdoverse-cell:events:sync.completed",
            "wisdoverse-cell:events:dlq.failed",
        ]
    )
    mock_redis.xlen = AsyncMock(side_effect=[5, 2])

    with patch.object(_event_bus_mod, "EVENT_DLQ_LENGTH") as dlq_length, \
         patch.object(_event_bus_mod, "EVENT_QUEUE_LENGTH_BY_TYPE") as queue_length:
        queue_gauge = MagicMock()
        queue_length.labels.return_value = queue_gauge

        result = await bus.get_all_queue_lengths()

    assert result == {"sync.completed": 5, "dlq.failed": 2}
    assert queue_length.labels.call_args_list == [
        call(event_type="sync.completed"),
        call(event_type="dlq.failed"),
    ]
    assert queue_gauge.set.call_args_list == [call(5), call(2)]
    dlq_length.set.assert_called_once_with(2)


@pytest.mark.asyncio
async def test_list_dead_letters_returns_recent_events(bus, mock_redis):
    event = _make_event()
    await bus.publish_dlq(event, "timeout", "qa-agent")
    dlq_data = mock_redis.xadd.call_args.args[1]["data"]
    mock_redis.xrevrange = AsyncMock(return_value=[("123-0", {"data": dlq_data})])

    events = await bus.list_dead_letters(limit=25)

    assert len(events) == 1
    assert events[0].event_type == "dlq.failed"
    assert events[0].payload["failed_by_agent"] == "qa-agent"
    mock_redis.xrevrange.assert_awaited_once_with(
        "wisdoverse-cell:events:dlq.failed",
        count=25,
    )


# ── disconnect ───────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_disconnect_closes_redis(bus, mock_redis):
    await bus.disconnect()

    mock_redis.close.assert_awaited_once()
    assert bus._redis is None


# ── connect ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_connect_uses_masked_url_in_log():
    with patch.object(_event_bus_mod, "create_event_bus"):
        from shared.infra.event_bus import EventBus

    with patch.object(_event_bus_mod, "redis") as mock_redis_mod, \
         patch.object(_event_bus_mod, "logger") as mock_logger:
        mock_redis_mod.from_url = MagicMock(return_value=AsyncMock())
        b = EventBus(redis_url="redis://:supersecret@myhost:6379/0")
        await b.connect()

        mock_logger.info.assert_called_once()
        call_kwargs = mock_logger.info.call_args.kwargs
        assert "supersecret" not in call_kwargs.get("redis_url", "")
        assert "***" in call_kwargs.get("redis_url", "")
