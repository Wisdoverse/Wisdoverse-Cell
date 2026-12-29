"""Sync outbox unit tests."""

from asyncio import CancelledError
from datetime import UTC, datetime
from functools import partial
from itertools import product
from unittest.mock import AsyncMock, MagicMock

import pytest
from structlog import wrap_logger
from structlog.processors import format_exc_info
from structlog.testing import LogCapture

from shared.capabilities.sync.core import application_facade, outbox_delivery_use_cases
from shared.capabilities.sync.core.sync_ports import SyncEventOutboxStore
from shared.capabilities.sync.db.repository import SyncEventOutboxRepository
from shared.capabilities.sync.models import (
    SyncEventOutbox,
    SyncFeishuBitableEventOutbox,
    SyncOpenProjectEventOutbox,
)
from shared.capabilities.sync.service.agent import SyncModule
from shared.schemas.event import Event, EventTypes


def test_sync_outboxes_keep_separate_tables_and_columns():
    tables = (
        SyncEventOutbox.__table__,
        SyncOpenProjectEventOutbox.__table__,
        SyncFeishuBitableEventOutbox.__table__,
    )
    assert [table.name for table in tables] == [
        "sync_agent_event_outbox",
        "sync_openproject_event_outbox",
        "sync_feishu_bitable_event_outbox",
    ]
    for table in tables:
        assert table.c.keys() == tables[0].c.keys()
        assert all(column.table is table for column in table.c)


@pytest.fixture
def outbox_logs(monkeypatch):
    capture = LogCapture()
    logger = wrap_logger(None, processors=[format_exc_info, capture])
    monkeypatch.setattr(application_facade, "logger", logger)
    monkeypatch.setattr(outbox_delivery_use_cases, "logger", logger)
    return capture.entries


def _outbox_row(**overrides):
    defaults = {
        "event_id": "evt_sync_01",
        "event_type": EventTypes.SYNC_COMPLETED,
        "source_agent": "sync-module",
        "payload": {"scope": "openproject", "synced_count": 1, "errors": []},
        "schema_version": "1.0",
        "trace_id": None,
        "correlation_id": None,
        "retry_count": 0,
        "created_at": datetime.now(UTC),
    }
    defaults.update(overrides)
    return MagicMock(spec=SyncEventOutbox, **defaults)


class FakeSyncEventOutboxStore(SyncEventOutboxStore):
    def __init__(self, rows=None):
        self.rows = rows or []
        self.added: list[Event] = []
        self.published: list[str] = []
        self.failed: list[tuple[str, str]] = []
        self.last_limit: int | None = None

    async def add(self, event: Event) -> None:
        self.added.append(event)

    async def list_pending(self, limit: int = 100) -> list[object]:
        self.last_limit = limit
        return self.rows

    async def mark_published(self, event_id: str) -> None:
        self.published.append(event_id)

    async def mark_failed(self, event_id: str, error: str) -> None:
        self.failed.append((event_id, error))


@pytest.mark.asyncio
async def test_sync_outbox_repository_add_preserves_event_contract():
    session = MagicMock()
    session.flush = AsyncMock()
    repo = SyncEventOutboxRepository(session)
    event = Event.create(
        event_type=EventTypes.SYNC_COMPLETED,
        source_agent="sync-module",
        payload={"scope": "openproject", "synced_count": 1, "errors": []},
        trace_id="trace-sync",
    )

    row = await repo.add(event)

    session.add.assert_called_once_with(row)
    session.flush.assert_awaited_once()
    assert row.event_id == event.event_id
    assert row.event_type == EventTypes.SYNC_COMPLETED
    assert row.source_agent == "sync-module"
    assert row.payload["scope"] == "openproject"
    assert row.trace_id == "trace-sync"
    assert row.status == "pending"


@pytest.mark.asyncio
async def test_publish_pending_sync_events_marks_success():
    bus = MagicMock()
    bus.publish = AsyncMock(return_value=True)
    publisher = MagicMock()
    publisher.publish = AsyncMock(return_value=True)
    outbox_store = FakeSyncEventOutboxStore(rows=[_outbox_row()])
    agent = SyncModule(
        db=AsyncMock(),
        bus=bus,
        event_publisher=publisher,
        outbox_store=outbox_store,
    )

    result = await agent.publish_pending_sync_events(limit=5)

    assert outbox_store.last_limit == 5
    publisher.publish.assert_awaited_once()
    bus.publish.assert_not_awaited()
    event = publisher.publish.await_args.args[0]
    assert event.event_id == "evt_sync_01"
    assert event.event_type == EventTypes.SYNC_COMPLETED
    assert event.payload["scope"] == "openproject"
    assert outbox_store.published == [event.event_id]
    assert outbox_store.failed == []
    assert result == {"total": 1, "published": 1, "failed": 0}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("publish_result", "failure_reason"),
    [
        pytest.param(False, "event_bus_publish_returned_false", id="rejected"),
        pytest.param(
            RuntimeError("provider publish detail"), "sync_event_publish_failed", id="raised"
        ),
    ],
)
async def test_runtime_result_is_accepted_after_staging_when_broker_is_down(
    publish_result, failure_reason, outbox_logs
):
    publisher = MagicMock()
    publisher.publish = AsyncMock(side_effect=[publish_result])
    outbox_store = FakeSyncEventOutboxStore()
    agent = SyncModule(
        db=AsyncMock(),
        bus=MagicMock(),
        event_publisher=publisher,
        outbox_store=outbox_store,
    )
    event = Event.create(
        event_type=EventTypes.SYNC_FAILED,
        source_agent="sync-module",
        payload={"scope": "invalid", "error": "invalid scope"},
    )

    assert await agent.publish_event_via_outbox(event) is True

    assert outbox_store.added == [event]
    assert outbox_store.published == []
    assert outbox_store.failed == [(event.event_id, failure_reason)]
    assert "provider publish detail" not in repr(outbox_logs)


@pytest.mark.asyncio
async def test_publish_pending_sync_events_marks_failure_and_continues(outbox_logs):
    bus = MagicMock()
    bus.publish = AsyncMock(return_value=True)
    publisher = MagicMock()
    publisher.publish = AsyncMock(
        side_effect=[RuntimeError("provider publish detail"), False, True]
    )

    failed_row = _outbox_row(event_id="evt_failed")
    rejected_row = _outbox_row(event_id="evt_rejected")
    ok_row = _outbox_row(event_id="evt_ok")
    outbox_store = FakeSyncEventOutboxStore(rows=[failed_row, rejected_row, ok_row])
    agent = SyncModule(
        db=AsyncMock(),
        bus=bus,
        event_publisher=publisher,
        outbox_store=outbox_store,
    )

    result = await agent.publish_pending_sync_events(limit=3)

    assert publisher.publish.await_count == 3
    bus.publish.assert_not_awaited()
    assert outbox_store.failed == [
        ("evt_failed", "sync_event_publish_failed"),
        ("evt_rejected", "event_bus_publish_returned_false"),
    ]
    assert outbox_store.published == ["evt_ok"]
    assert result == {"total": 3, "published": 1, "failed": 2}
    assert "provider publish detail" not in repr(outbox_logs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcomes", product(("accepted", "rejected", "raised"), repeat=2), ids="-".join
)
@pytest.mark.parametrize(
    "receipts", product(("recorded", "write-failed"), repeat=2), ids="-".join
)
async def test_publish_pending_sync_events_preserves_counts_when_receipt_writes_fail(
    outcomes, receipts, monkeypatch, outbox_logs
):
    event_ids = ["evt_first", "evt_second"]
    publish_results = {
        "accepted": True,
        "rejected": False,
        "raised": RuntimeError("provider publish detail"),
    }
    publisher = MagicMock()
    publisher.publish = AsyncMock(side_effect=[publish_results[outcome] for outcome in outcomes])
    outbox_store = FakeSyncEventOutboxStore(
        rows=[_outbox_row(event_id=event_id) for event_id in event_ids]
    )
    receipts_by_id = dict(zip(event_ids, receipts, strict=True))
    receipt_attempts = []

    async def record_receipt(kind, event_id, *reason):
        receipt_attempts.append((event_id, kind, *reason))
        if receipts_by_id[event_id] == "write-failed":
            raise RuntimeError(f"{kind} receipt detail")

    monkeypatch.setattr(outbox_store, "mark_failed", partial(record_receipt, "failed"))
    monkeypatch.setattr(outbox_store, "mark_published", partial(record_receipt, "published"))
    agent = SyncModule(
        db=AsyncMock(),
        bus=MagicMock(),
        event_publisher=publisher,
        outbox_store=outbox_store,
    )

    result = await agent.publish_pending_sync_events()

    assert [attempt.args[0].event_id for attempt in publisher.publish.await_args_list] == event_ids
    published = outcomes.count("accepted")
    assert result == {"total": 2, "published": published, "failed": 2 - published}
    expected_receipt = {
        "accepted": ("published",),
        "rejected": ("failed", "event_bus_publish_returned_false"),
        "raised": ("failed", "sync_event_publish_failed"),
    }
    assert receipt_attempts == [
        (event_id, *expected_receipt[outcome])
        for event_id, outcome in zip(event_ids, outcomes, strict=True)
    ]
    assert [entry["event_id"] for entry in outbox_logs if entry["log_level"] == "warning"] == [
        event_id for event_id in event_ids if receipts_by_id[event_id] == "write-failed"
    ]
    logged = repr(outbox_logs)
    assert "provider publish detail" not in logged
    assert "failed receipt detail" not in logged
    assert "published receipt detail" not in logged


@pytest.mark.asyncio
async def test_publish_sync_event_via_outbox_reraises_original_publisher_exception():
    error = RuntimeError("provider publish detail")
    publisher = MagicMock()
    publisher.publish = AsyncMock(side_effect=error)
    outbox_store = FakeSyncEventOutboxStore()
    agent = SyncModule(
        db=AsyncMock(),
        bus=MagicMock(),
        event_publisher=publisher,
        outbox_store=outbox_store,
    )
    event = Event.create(
        event_type=EventTypes.SYNC_COMPLETED,
        source_agent="sync-module",
        payload={"scope": "openproject", "synced_count": 1, "errors": []},
    )

    with pytest.raises(RuntimeError) as raised:
        await agent.publish_sync_event_via_outbox(event)

    assert raised.value is error
    assert outbox_store.added == [event]
    assert outbox_store.published == []
    assert outbox_store.failed == [(event.event_id, "sync_event_publish_failed")]


@pytest.mark.asyncio
async def test_publish_pending_sync_events_propagates_cancellation():
    cancelled = CancelledError()
    publisher = MagicMock()
    publisher.publish = AsyncMock(side_effect=[cancelled, True])
    outbox_store = FakeSyncEventOutboxStore(
        rows=[_outbox_row(), _outbox_row(event_id="evt_next")]
    )
    agent = SyncModule(
        db=AsyncMock(),
        bus=MagicMock(),
        event_publisher=publisher,
        outbox_store=outbox_store,
    )

    with pytest.raises(CancelledError) as raised:
        await agent.publish_pending_sync_events()

    assert raised.value is cancelled
    publisher.publish.assert_awaited_once()
    assert outbox_store.published == []
    assert outbox_store.failed == []


@pytest.mark.asyncio
async def test_sync_lifecycle_event_is_staged_before_publish():
    bus = MagicMock()
    bus.publish = AsyncMock(return_value=True)
    publisher = MagicMock()
    publisher.publish = AsyncMock(return_value=True)
    outbox_store = FakeSyncEventOutboxStore()
    agent = SyncModule(
        db=AsyncMock(),
        bus=bus,
        event_publisher=publisher,
        outbox_store=outbox_store,
    )

    event = Event.create(
        event_type=EventTypes.SYNC_STARTED,
        source_agent="sync-module",
        payload={"scope": "openproject", "triggered_by": "test"},
    )

    await agent._publish_sync_event_via_outbox(event)

    assert outbox_store.added == [event]
    publisher.publish.assert_awaited_once_with(event)
    bus.publish.assert_not_awaited()
    assert outbox_store.published == [event.event_id]
    assert outbox_store.failed == []
