"""Application use cases for Evolution outbox delivery."""

from shared.core.event_publisher import EventPublisher as EvolutionOutboxEventPublisherPort
from shared.outbox_delivery import OutboxDeliveryUseCase
from shared.outbox_delivery import OutboxEventBusPort as EvolutionOutboxEventBusPort
from shared.utils.logger import get_logger

__all__ = [
    "EvolutionOutboxDeliveryUseCase",
    "EvolutionOutboxEventBusPort",
    "EvolutionOutboxEventPublisherPort",
]


class EvolutionOutboxDeliveryUseCase(OutboxDeliveryUseCase):
    """Deliver Evolution integration events through the durable outbox."""

    _logger = get_logger("evolution_module.outbox_delivery")
    _log_prefix = "evolution_outbox"
    _runtime = "evolution-module"
