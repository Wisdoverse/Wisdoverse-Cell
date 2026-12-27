"""Application use cases for Analysis outbox delivery."""

from shared.core.event_publisher import EventPublisher as AnalysisOutboxEventPublisherPort
from shared.outbox_delivery import OutboxDeliveryUseCase
from shared.outbox_delivery import OutboxEventBusPort as AnalysisOutboxEventBusPort
from shared.utils.logger import get_logger

__all__ = [
    "AnalysisOutboxDeliveryUseCase",
    "AnalysisOutboxEventBusPort",
    "AnalysisOutboxEventPublisherPort",
]


class AnalysisOutboxDeliveryUseCase(OutboxDeliveryUseCase):
    """Deliver Analysis integration events through the durable outbox."""

    _logger = get_logger("analysis_module.outbox_delivery")
    _log_prefix = "analysis_outbox"
    _runtime = "analysis-module"
