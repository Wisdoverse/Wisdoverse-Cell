"""Application use cases for Sync outbox delivery."""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from shared.core import EventPublisher
from shared.observability.outbox import record_outbox_pending_age
from shared.schemas.event import Event, event_from_outbox_row
from shared.utils.logger import get_logger

from .sync_ports import FeishuBitableSyncStore, OpenProjectSyncStore, SyncEventOutboxStore

logger = get_logger("sync_module.outbox_delivery")


async def publish_staged_sync_events(
    events: Iterable[Event],
    store: OpenProjectSyncStore | FeishuBitableSyncStore,
    publisher: EventPublisher | None,
) -> None:
    """Publish committed sync events and record their receipts on a best-effort basis."""
    if publisher is None:
        return

    for event in events:
        error_type = None
        try:
            failure_reason = None if await publisher.publish(event) else "sync_event_publish_rejected"
        except Exception as exc:
            failure_reason = "sync_event_publish_failed"
            error_type = type(exc).__name__

        try:
            if failure_reason is None:
                await store.mark_event_published(event.event_id)
            else:
                await store.mark_event_failed(event.event_id, failure_reason)
        except Exception as exc:
            logger.warning(
                "sync_outbox_mark_published_failed"
                if failure_reason is None
                else "sync_outbox_mark_failed_failed",
                event_id=event.event_id,
                event_type=event.event_type,
                error_type=type(exc).__name__,
            )

        if failure_reason is not None:
            logger.error(
                failure_reason,
                event_id=event.event_id,
                event_type=event.event_type,
                error_type=error_type,
            )


class SyncOutboxDeliveryUseCase:
    """Deliver Sync integration events through the durable outbox."""

    def __init__(
        self,
        *,
        outbox_store: SyncEventOutboxStore,
        event_publisher: EventPublisher,
    ) -> None:
        self._outbox_store = outbox_store
        self._event_publisher = event_publisher

    async def publish_pending_events(self, limit: int = 100) -> dict[str, int]:
        rows = await self._outbox_store.list_pending(limit=limit)
        record_outbox_pending_age("sync-module", rows)

        published = 0
        failed = 0
        for row in rows:
            event = self.event_from_outbox(row)
            try:
                await self.publish_staged_event(event)
                published += 1
            except Exception:
                failed += 1

        logger.info(
            "sync_outbox_dispatch_completed",
            total=len(rows),
            published=published,
            failed=failed,
        )
        return {"total": len(rows), "published": published, "failed": failed}

    async def stage_event(self, event: Event) -> None:
        await self._outbox_store.add(event)

    async def publish_event_via_outbox(self, event: Event) -> None:
        await self.stage_event(event)
        await self.publish_staged_event(event)

    def event_from_outbox(self, row: Any) -> Event:
        """Rebuild an immutable Event from a Sync outbox row."""
        return event_from_outbox_row(row)

    async def publish_staged_event(self, event: Event) -> None:
        """Publish a Sync event already persisted in the outbox."""
        try:
            accepted = await self._event_publisher.publish(event)
        except Exception:
            await self.mark_event_failed(event, "sync_event_publish_failed")
            raise
        if not accepted:
            reason = "event_bus_publish_returned_false"
            await self.mark_event_failed(event, reason)
            raise RuntimeError(reason)
        await self.mark_event_published(event)

    async def mark_event_published(self, event: Event) -> None:
        """Best-effort mark for a successfully published outbox event."""
        try:
            await self._outbox_store.mark_published(event.event_id)
        except Exception as exc:
            logger.warning(
                "sync_outbox_mark_published_failed",
                event_id=event.event_id,
                event_type=event.event_type,
                error_type=type(exc).__name__,
            )

    async def mark_event_failed(self, event: Event, reason: str) -> None:
        """Best-effort failure recording for an outbox event publish attempt."""
        try:
            await self._outbox_store.mark_failed(event.event_id, reason)
        except Exception as exc:
            logger.warning(
                "sync_outbox_mark_failed_failed",
                event_id=event.event_id,
                event_type=event.event_type,
                error_type=type(exc).__name__,
            )
