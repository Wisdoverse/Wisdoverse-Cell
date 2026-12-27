"""Deliver staged events and record their outbox receipts."""

from collections.abc import Iterable, Sequence
from logging import ERROR
from typing import Any, Protocol

from structlog import BoundLogger

from shared.core.event_publisher import EventPublisher
from shared.observability.outbox import record_outbox_pending_age
from shared.schemas.event import Event, event_from_outbox_row

_PUBLISH_FAILED = "event_bus_publish_failed"
_PUBLISH_REJECTED = "event_bus_publish_returned_false"


class OutboxEventBusPort(Protocol):
    async def connect(self) -> None:
        """Ensure the EventBus is ready to publish."""


class OutboxDeliveryStore(Protocol):
    async def add(self, event: Event) -> None: ...

    async def list_pending(self, limit: int = 100) -> Sequence[object]: ...

    async def mark_published(self, event_id: str) -> None: ...

    async def mark_failed(self, event_id: str, error: str) -> None: ...


class OutboxDeliveryUseCase:
    """Deliver events through a runtime's outbox store."""

    _logger: BoundLogger
    _log_prefix: str
    _runtime: str
    _publish_failure_level = ERROR

    def __init__(
        self,
        *,
        outbox_store: OutboxDeliveryStore,
        event_bus: OutboxEventBusPort,
        event_publisher: EventPublisher,
    ) -> None:
        self._outbox_store = outbox_store
        self._event_bus = event_bus
        self._event_publisher = event_publisher

    async def publish_pending_events(self, limit: int = 100) -> dict[str, int]:
        rows = await self._outbox_store.list_pending(limit=limit)
        record_outbox_pending_age(self._runtime, rows)
        result = await self._publish_staged_events(self.event_from_outbox(row) for row in rows)
        self._logger.info(f"{self._log_prefix}_dispatch_completed", **result)
        return result

    async def _publish_staged_events(self, events: Iterable[Event]) -> dict[str, int]:
        published = 0
        failed = 0
        for event in events:
            if await self.publish_staged_event(event):
                published += 1
            else:
                failed += 1
        return {"total": published + failed, "published": published, "failed": failed}

    async def publish_event_via_outbox(self, event: Event) -> bool:
        """Accept a runtime result once its outbox write commits."""
        await self._outbox_store.add(event)
        await self.publish_staged_event(event)
        return True

    def event_from_outbox(self, row: Any) -> Event:
        """Rebuild an event from its outbox row."""
        return event_from_outbox_row(row)

    async def publish_staged_event(self, event: Event) -> bool:
        """Publish an event that the runtime already staged."""
        reason = _PUBLISH_REJECTED
        error_type = None
        try:
            await self._event_bus.connect()
            if await self._event_publisher.publish(event):
                await self.mark_event_published(event)
                return True
        except Exception as exc:
            reason = _PUBLISH_FAILED
            error_type = type(exc).__name__
            await self.mark_event_failed(event, exc)
        else:
            await self._record_failure(event, reason)

        self._logger.log(
            self._publish_failure_level,
            f"{self._log_prefix}_publish_failed",
            event_id=event.event_id,
            event_type=event.event_type,
            error=reason,
            error_type=error_type,
        )
        return False

    async def mark_event_published(self, event: Event) -> None:
        """Record broker acceptance on a best-effort basis."""
        try:
            await self._outbox_store.mark_published(event.event_id)
        except Exception as exc:
            self._logger.warning(
                f"{self._log_prefix}_mark_published_failed",
                event_id=event.event_id,
                event_type=event.event_type,
                error_type=type(exc).__name__,
            )

    async def mark_event_failed(self, event: Event, error: Exception) -> None:
        """Record a transport failure on a best-effort basis."""
        await self._record_failure(event, _PUBLISH_FAILED, type(error).__name__)

    async def _record_failure(
        self, event: Event, reason: str, publish_error_type: str | None = None
    ) -> None:
        try:
            await self._outbox_store.mark_failed(event.event_id, reason)
        except Exception as exc:
            self._logger.warning(
                f"{self._log_prefix}_mark_failed_failed",
                event_id=event.event_id,
                event_type=event.event_type,
                publish_error=reason,
                publish_error_type=publish_error_type,
                error_type=type(exc).__name__,
            )
