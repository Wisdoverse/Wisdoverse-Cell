"""Ports for analysis capability event outbox persistence."""

from typing import Protocol

from shared.core.outbox_ports import EventOutboxStore


class AnalysisEventOutboxStore(EventOutboxStore, Protocol):
    """Persistence port for Analysis integration-event outbox operations."""
