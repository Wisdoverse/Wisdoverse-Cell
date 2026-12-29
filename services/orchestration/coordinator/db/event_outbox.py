"""Durable outbox for coordinator integration events."""

from shared.infra.outbox_columns import EventOutboxColumns

from .base import Base


class CoordinatorEventOutbox(EventOutboxColumns, Base):
    """Coordinator integration-event outbox row."""

    __tablename__ = "coordinator_event_outbox"
