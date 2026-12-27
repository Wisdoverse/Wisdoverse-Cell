"""SQLAlchemy adapter for chat-agent event outbox persistence."""

from shared.infra.outbox import SqlAlchemyOutboxStore

from ..core.event_ports import ChatAgentEventOutboxStore
from .database import DatabaseManager
from .repository import ChatAgentEventOutboxRepository


class SqlAlchemyChatAgentEventOutboxStore(SqlAlchemyOutboxStore, ChatAgentEventOutboxStore):
    """SQLAlchemy-backed chat-agent event outbox store."""

    def __init__(self, db_manager: DatabaseManager):
        super().__init__(db_manager, ChatAgentEventOutboxRepository)
