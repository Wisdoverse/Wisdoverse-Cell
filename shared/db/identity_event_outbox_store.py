"""SQLAlchemy adapter for identity event outbox persistence."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.core.identity_ports import IdentityEventOutboxStore
from shared.infra.outbox import outbox_event_fields, outbox_failure_update, outbox_publish_update
from shared.models.identity_event_outbox import IdentityEventOutbox
from shared.schemas.event import Event


class SqlAlchemyIdentityEventOutboxStore(IdentityEventOutboxStore):
    """Session-scoped SQLAlchemy-backed identity event outbox store."""

    def __init__(self, session: AsyncSession):
        self._session = session

    async def add(self, event: Event) -> None:
        """Store an integration event in the local transaction outbox."""
        row = IdentityEventOutbox(
            **outbox_event_fields(event),
            status="pending",
            attempts=0,
            created_at=event.timestamp,
        )
        self._session.add(row)
        await self._session.flush()

    async def list_pending(self, limit: int = 100) -> list[IdentityEventOutbox]:
        """List pending events for retry dispatch."""
        result = await self._session.execute(
            select(IdentityEventOutbox)
            .where(IdentityEventOutbox.status == "pending")
            .order_by(
                IdentityEventOutbox.created_at,
                IdentityEventOutbox.event_id,
            )
            .limit(limit)
        )
        return list(result.scalars().all())

    async def mark_published(self, event_id: str) -> None:
        """Mark an outbox row as published."""
        await self._session.execute(outbox_publish_update(IdentityEventOutbox, event_id))

    async def mark_failed(self, event_id: str, error: str) -> None:
        """Record a publish failure without removing the pending event."""
        await self._session.execute(outbox_failure_update(IdentityEventOutbox, event_id, error))


__all__ = ["SqlAlchemyIdentityEventOutboxStore"]
