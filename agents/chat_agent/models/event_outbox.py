"""Durable outbox for chat-agent integration events (DDD-016 Step 2)."""

from shared.infra.outbox_columns import EventOutboxColumns

from .base import Base


class ChatAgentEventOutbox(EventOutboxColumns, Base):
    """Chat Agent integration-event outbox row."""

    __tablename__ = "chat_agent_event_outbox"
