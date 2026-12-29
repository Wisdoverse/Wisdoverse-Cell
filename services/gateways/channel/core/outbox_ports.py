"""Ports for channel gateway event outbox persistence."""

from typing import Protocol

from shared.core.outbox_ports import EventOutboxStore


class ChannelGatewayEventOutboxStore(EventOutboxStore, Protocol):
    """Persistence port for channel gateway integration-event outbox operations."""
