from shared.infra.outbox_columns import EventOutboxColumns

from .base import Base


class ChannelGatewayEventOutbox(EventOutboxColumns, Base):
    """Durable outbox for channel gateway integration events."""

    __tablename__ = "channel_gateway_event_outbox"
