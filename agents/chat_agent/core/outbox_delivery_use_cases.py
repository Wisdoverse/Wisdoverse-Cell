"""Application use cases for Chat Agent outbox delivery."""

from logging import WARNING

from shared.core.event_publisher import EventPublisher as ChatAgentOutboxEventPublisherPort
from shared.outbox_delivery import OutboxDeliveryUseCase
from shared.outbox_delivery import OutboxEventBusPort as ChatAgentOutboxEventBusPort
from shared.schemas.event import Event
from shared.utils.logger import get_logger

__all__ = [
    "ChatAgentOutboxDeliveryUseCase",
    "ChatAgentOutboxEventBusPort",
    "ChatAgentOutboxEventPublisherPort",
]


class ChatAgentOutboxDeliveryUseCase(OutboxDeliveryUseCase):
    """Deliver Chat Agent integration events through the durable outbox."""

    _logger = get_logger("chat_agent.outbox_delivery")
    _log_prefix = "chat_agent_outbox"
    _runtime = "chat-agent"
    _publish_failure_level = WARNING

    async def publish_event_via_outbox(self, event: Event) -> bool:
        await self._outbox_store.add(event)
        return await self.publish_staged_event(event)
