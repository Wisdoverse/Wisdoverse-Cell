"""SQLAlchemy adapter for Control Plane event outbox persistence."""

from __future__ import annotations

from typing import Any

from sqlalchemy import Insert, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.infra.outbox import outbox_event_fields, outbox_failure_update, outbox_publish_update
from shared.schemas.event import Event

from .event_outbox_ports import ControlPlaneEventOutboxStore
from .tables import ControlPlaneEventOutboxTable


def _receipt_values(event: Event) -> dict[str, Any]:
    return {
        **outbox_event_fields(event),
        "status": "pending",
        "attempts": 0,
        "created_at": event.timestamp,
    }


class SqlAlchemyControlPlaneEventOutboxStore(ControlPlaneEventOutboxStore):
    """Session-scoped Control Plane integration-event outbox store."""

    def __init__(self, session: AsyncSession):
        self._session = session

    async def add(self, event: Event) -> None:
        """Store an integration event in the local transaction outbox."""
        self.stage(event)
        await self._session.flush()

    def stage(self, event: Event) -> None:
        """Prepare the receipt for the caller's next flush."""
        self._session.add(ControlPlaneEventOutboxTable(**_receipt_values(event)))

    @staticmethod
    def receipt_insert(event: Event) -> Insert:
        """Build a Core insert for a paired PostgreSQL write."""
        return insert(ControlPlaneEventOutboxTable.__table__).values(_receipt_values(event))

    async def list_pending(self, limit: int = 100) -> list[ControlPlaneEventOutboxTable]:
        """List pending events for retry dispatch."""
        result = await self._session.execute(
            select(ControlPlaneEventOutboxTable)
            .where(ControlPlaneEventOutboxTable.status == "pending")
            .order_by(
                ControlPlaneEventOutboxTable.created_at,
                ControlPlaneEventOutboxTable.event_id,
            )
            .limit(limit)
        )
        return list(result.scalars().all())

    async def mark_published(self, event_id: str) -> None:
        """Mark an outbox row as published."""
        await self._session.execute(outbox_publish_update(ControlPlaneEventOutboxTable, event_id))

    async def mark_failed(self, event_id: str, error: str) -> None:
        """Record a publish failure without removing the pending event."""
        await self._session.execute(
            outbox_failure_update(ControlPlaneEventOutboxTable, event_id, error)
        )


__all__ = ["SqlAlchemyControlPlaneEventOutboxStore"]
