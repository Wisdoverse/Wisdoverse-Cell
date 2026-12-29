from typing import Protocol

from shared.core.outbox_ports import EventOutboxStore


class GatewayEventPublisherPort(Protocol):
    """Port for publishing gateway-owned integration events."""

    async def publish_sync_trigger(self, *, scope: str) -> bool:
        """Publish a sync trigger command through the gateway boundary."""
        ...


class ChatAgentEventOutboxStore(EventOutboxStore, Protocol):
    """Persistence port for user-interaction integration-event outbox operations."""
