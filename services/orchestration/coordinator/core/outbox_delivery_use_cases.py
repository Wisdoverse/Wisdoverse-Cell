"""Application use cases for Coordinator outbox delivery."""

from shared.core.event_publisher import EventPublisher as CoordinatorOutboxEventPublisherPort
from shared.outbox_delivery import OutboxDeliveryUseCase
from shared.outbox_delivery import OutboxEventBusPort as CoordinatorOutboxEventBusPort
from shared.utils.logger import get_logger

__all__ = [
    "CoordinatorOutboxDeliveryUseCase",
    "CoordinatorOutboxEventBusPort",
    "CoordinatorOutboxEventPublisherPort",
]


class CoordinatorOutboxDeliveryUseCase(OutboxDeliveryUseCase):
    """Deliver Coordinator integration events through the durable outbox."""

    _logger = get_logger("coordinator.outbox_delivery")
    _log_prefix = "coordinator_outbox"
    _runtime = "coordinator"
