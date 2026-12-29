"""Durable outbox for analysis capability integration events."""

from shared.infra.outbox_columns import EventOutboxColumns

from .base import Base


class AnalysisEventOutbox(EventOutboxColumns, Base):
    """Analysis integration-event outbox row."""

    __tablename__ = "analysis_agent_event_outbox"
