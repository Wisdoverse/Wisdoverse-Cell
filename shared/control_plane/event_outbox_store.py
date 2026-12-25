"""SQLAlchemy adapter for Control Plane event outbox persistence."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.infra.outbox import outbox_failure_update, outbox_publish_update
from shared.schemas.event import Event

from .event_outbox_ports import ControlPlaneEventOutboxStore
from .tables import ControlPlaneEventOutboxTable


class SqlAlchemyControlPlaneEventOutboxStore(ControlPlaneEventOutboxStore):
    """Session-scoped Control Plane integration-event outbox store."""

    def __init__(self, session: AsyncSession):
        self._session = session

    async def add(self, event: Event) -> None:
        """Store an integration event in the local transaction outbox."""
        payload = event.model_dump(mode="json")
        row = ControlPlaneEventOutboxTable(
            event_id=event.event_id,
            event_type=event.event_type,
            source_agent=event.source_agent,
            payload=payload["payload"],
            schema_version=event.schema_version,
            trace_id=payload["metadata"].get("trace_id"),
            correlation_id=payload["metadata"].get("correlation_id"),
            retry_count=payload["metadata"].get("retry_count", 0),
            status="pending",
            attempts=0,
            created_at=event.timestamp,
        )
        self._session.add(row)
        await self._session.flush()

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
