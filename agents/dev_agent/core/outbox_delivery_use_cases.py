"""Application use cases for Dev outbox delivery."""

from shared.core.event_publisher import EventPublisher as DevOutboxEventPublisherPort
from shared.outbox_delivery import OutboxDeliveryUseCase
from shared.outbox_delivery import OutboxEventBusPort as DevOutboxEventBusPort
from shared.schemas.event import Event
from shared.utils.logger import get_logger

__all__ = [
    "DevOutboxDeliveryUseCase",
    "DevOutboxEventBusPort",
    "DevOutboxEventPublisherPort",
]


class DevOutboxDeliveryUseCase(OutboxDeliveryUseCase):
    """Deliver Dev integration events through the durable outbox."""

    _logger = get_logger("dev_agent.outbox_delivery")
    _log_prefix = "dev_outbox"
    _runtime = "dev-agent"

    async def publish_staged_events(self, events: list[Event]) -> dict[str, int]:
        return await self._publish_staged_events(events)
