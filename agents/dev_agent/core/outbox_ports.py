"""Ports for Dev event outbox persistence."""

from typing import Protocol

from shared.core.outbox_ports import EventOutboxStore


class DevEventOutboxStore(EventOutboxStore, Protocol):
    """Persistence port for Dev integration-event outbox operations."""
