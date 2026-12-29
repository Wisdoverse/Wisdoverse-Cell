"""Ports for coordinator event outbox persistence."""

from typing import Protocol

from shared.core.outbox_ports import EventOutboxStore


class CoordinatorEventOutboxStore(EventOutboxStore, Protocol):
    """Persistence port for Coordinator integration-event outbox operations."""
