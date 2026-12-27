"""Application use cases for Channel Gateway outbox delivery."""

from shared.core.event_publisher import EventPublisher as ChannelGatewayOutboxEventPublisherPort
from shared.outbox_delivery import OutboxDeliveryUseCase
from shared.outbox_delivery import OutboxEventBusPort as ChannelGatewayOutboxEventBusPort
from shared.schemas.event import Event
from shared.utils.logger import get_logger

__all__ = [
    "ChannelGatewayOutboxDeliveryUseCase",
    "ChannelGatewayOutboxEventBusPort",
    "ChannelGatewayOutboxEventPublisherPort",
]


class ChannelGatewayOutboxDeliveryUseCase(OutboxDeliveryUseCase):
    """Deliver Channel Gateway integration events through the durable outbox."""

    _logger = get_logger("channel_gateway.outbox_delivery")
    _log_prefix = "channel_outbox"
    _runtime = "channel-gateway"

    async def stage_event(self, event: Event) -> None:
        await self._outbox_store.add(event)

    async def publish_event_via_outbox(self, event: Event) -> bool:
        try:
            await self.stage_event(event)
        except Exception as exc:
            self._logger.error(
                "channel_outbox_stage_failed",
                event_id=event.event_id,
                event_type=event.event_type,
                error_type=type(exc).__name__,
            )
            return False
        return await self.publish_staged_event(event)
