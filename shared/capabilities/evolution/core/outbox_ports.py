"""Ports for evolution capability event outbox persistence."""

from typing import Protocol

from shared.core.outbox_ports import EventOutboxStore


class EvolutionEventOutboxStore(EventOutboxStore, Protocol):
    """Persistence port for Evolution integration-event outbox operations."""
