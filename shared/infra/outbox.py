"""Store integration events and their delivery receipts."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Generic, TypeVar, cast

from sqlalchemy import Update, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.schemas.event import Event

if TYPE_CHECKING:
    from shared.db.base_database import BaseDatabaseManager

OutboxRow = TypeVar("OutboxRow")


def outbox_event_fields(event: Event) -> dict[str, Any]:
    """Map an integration event to its outbox fields."""
    payload = event.model_dump(mode="json")
    return {
        "event_id": event.event_id,
        "event_type": event.event_type,
        "source_agent": event.source_agent,
        "payload": payload["payload"],
        "schema_version": event.schema_version,
        "trace_id": payload["metadata"].get("trace_id"),
        "correlation_id": payload["metadata"].get("correlation_id"),
        "retry_count": payload["metadata"].get("retry_count", 0),
    }


def _pending_outbox_update(model: type[Any], event_id: str) -> Update:
    return (
        update(model)
        .where(model.event_id == event_id, model.status == "pending")
        .values(attempts=model.attempts + 1)
    )


def outbox_publish_update(model: type[Any], event_id: str) -> Update:
    return _pending_outbox_update(model, event_id).values(
        status="published",
        published_at=datetime.now(UTC),
        last_error=None,
    )


def outbox_failure_update(model: type[Any], event_id: str, error: str) -> Update:
    return _pending_outbox_update(model, event_id).values(last_error=error[:1000])


class SqlAlchemyOutboxRepository(Generic[OutboxRow]):
    """Use a runtime's outbox model within the caller's transaction."""

    model: type[Any]

    def __init__(self, session: AsyncSession):
        self.session = session

    async def add(self, event: Event) -> OutboxRow:
        """Store an event and flush it in the current transaction."""
        row: OutboxRow = self.model(**outbox_event_fields(event), status="pending", attempts=0)
        # Some session doubles implement add as an async method.
        add = cast(Callable[[OutboxRow], Awaitable[None] | None], self.session.add)
        add_result = add(row)
        if inspect.isawaitable(add_result):
            await add_result
        flush_result = self.session.flush()
        if inspect.isawaitable(flush_result):
            await flush_result
        return row

    async def list_pending(self, limit: int = 100) -> list[OutboxRow]:
        """Return the oldest pending events first, breaking ties by event ID."""
        model = self.model
        result = await self.session.execute(
            select(model)
            .where(model.status == "pending")
            .order_by(model.created_at, model.event_id)
            .limit(limit)
        )
        return list(result.scalars().all())

    async def mark_published(self, event_id: str) -> None:
        """Mark an outbox row as published."""
        await self.session.execute(outbox_publish_update(self.model, event_id))

    async def mark_failed(self, event_id: str, error: str) -> None:
        """Record a publish failure without removing the pending event."""
        await self.session.execute(outbox_failure_update(self.model, event_id, error))


class SqlAlchemyOutboxStore:
    """Open a runtime-owned database session for each outbox operation."""

    def __init__(
        self,
        db_manager: BaseDatabaseManager,
        repository: type[SqlAlchemyOutboxRepository[Any]],
    ):
        self._db_manager = db_manager
        self._repository = repository

    async def add(self, event: Event) -> None:
        async with self._db_manager.session() as session:
            await self._repository(session).add(event)

    async def list_pending(self, limit: int = 100) -> list[object]:
        async with self._db_manager.session() as session:
            return await self._repository(session).list_pending(limit=limit)

    async def mark_published(self, event_id: str) -> None:
        async with self._db_manager.session() as session:
            await self._repository(session).mark_published(event_id)

    async def mark_failed(self, event_id: str, error: str) -> None:
        async with self._db_manager.session() as session:
            await self._repository(session).mark_failed(event_id, error)
