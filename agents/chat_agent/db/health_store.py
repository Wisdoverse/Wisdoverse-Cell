"""SQLAlchemy adapter for chat-agent readiness checks."""

from shared.db.health import database_is_ready
from shared.utils.logger import get_logger

from ..core.health_ports import ChatAgentHealthStore
from .database import DatabaseManager

logger = get_logger("chat_agent.health_store")


class SqlAlchemyChatAgentHealthStore(ChatAgentHealthStore):
    """SQLAlchemy-backed chat-agent database health check."""

    def __init__(self, db_manager: DatabaseManager):
        self._db_manager = db_manager

    async def is_database_ready(self) -> bool:
        return await database_is_ready(self._db_manager, logger)
