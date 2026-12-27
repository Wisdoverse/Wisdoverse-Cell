"""SQLAlchemy adapter for control-plane audit event persistence."""
from __future__ import annotations

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from .domain.audit_event import AuditEvent as AuditEventAggregate
from .domain.physical_retention import idempotency_digest
from .domain_event_outbox import (
    audit_event_carries_domain_event,
    outbox_event_from_audit_event,
)
from .domain_records import audit_event_record
from .event_outbox_store import SqlAlchemyControlPlaneEventOutboxStore
from .models import AuditEvent
from .operator_auth import current_operator
from .retention_models import AuditRetentionTombstoneTable
from .store_utils import model_values
from .tables import AuditEventTable


class SqlAlchemyControlPlaneAuditEventStore:
    """Session-scoped control-plane audit event store."""

    def __init__(self, session: AsyncSession):
        self._session = session

    async def append_audit_event(self, event: AuditEvent) -> AuditEvent:
        principal = current_operator()
        if principal is not None and event.actor_type in {"user", "operator"}:
            event = event.model_copy(update={"actor_id": principal.actor_id})
        aggregate = AuditEventAggregate.for_append(event)
        event = aggregate.record

        if event.idempotency_key:
            compact = await self._get_retained_audit(event.company_id, event.idempotency_key)
            if compact is not None:
                return compact
            existing = await self._get_audit_by_idempotency(
                event.company_id, event.idempotency_key
            )
            if existing is not None:
                return audit_event_record(existing)
            # A purge may have committed while the SELECT waited on its row lock.
            compact = await self._get_retained_audit(event.company_id, event.idempotency_key)
            if compact is not None:
                return compact

        values = model_values(event)
        row = AuditEventTable(**values)
        if audit_event_carries_domain_event(event):
            # Reject an invalid receipt before its audit can claim the idempotency key.
            receipt = outbox_event_from_audit_event(event)
            if self._session.get_bind().dialect.name == "postgresql":
                receipt_insert = SqlAlchemyControlPlaneEventOutboxStore.receipt_insert(receipt)
                statement = (
                    insert(AuditEventTable.__table__)
                    .values(values)
                    .add_cte(receipt_insert.cte())
                )
                # Flush pending foreign key targets even when autoflush is off.
                await self._session.flush()
                await self._session.execute(statement)
                return audit_event_record(row)
            SqlAlchemyControlPlaneEventOutboxStore(self._session).stage(receipt)
        self._session.add(row)
        await self._session.flush()
        return audit_event_record(row)

    async def list_audit_events(
        self,
        *,
        company_id: str,
        trace_id: str | None = None,
        run_id: str | None = None,
        work_item_id: str | None = None,
        target_type: str | None = None,
        target_id: str | None = None,
        limit: int = 100,
    ) -> list[AuditEvent]:
        query = select(AuditEventTable).where(AuditEventTable.company_id == company_id)
        if trace_id:
            query = query.where(AuditEventTable.trace_id == trace_id)
        query = query.order_by(AuditEventTable.created_at.desc())
        if run_id:
            query = query.where(AuditEventTable.run_id == run_id).order_by(
                AuditEventTable.audit_event_id.desc()
            )
        if work_item_id:
            query = query.where(AuditEventTable.work_item_id == work_item_id)
        if target_type:
            query = query.where(AuditEventTable.target_type == target_type)
        if target_id:
            query = query.where(AuditEventTable.target_id == target_id)
        result = await self._session.execute(query.limit(limit))
        return [audit_event_record(row) for row in result.scalars().all()]

    async def _get_audit_by_idempotency(
        self, company_id: str, idempotency_key: str
    ) -> AuditEventTable | None:
        result = await self._session.execute(
            select(AuditEventTable).where(
                AuditEventTable.company_id == company_id,
                AuditEventTable.idempotency_key == idempotency_key,
            ).with_for_update()
        )
        return result.scalar_one_or_none()

    async def _get_retained_audit(self, company_id: str, key: str) -> AuditEvent | None:
        row = await self._session.scalar(select(AuditRetentionTombstoneTable).where(
            AuditRetentionTombstoneTable.company_id == company_id,
            AuditRetentionTombstoneTable.idempotency_hash == idempotency_digest(company_id, key)))
        if row is None:
            return None
        return AuditEvent.model_validate(row.receipt).model_copy(update={"idempotency_key": key})
