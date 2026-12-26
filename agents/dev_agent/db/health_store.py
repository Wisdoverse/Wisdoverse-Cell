"""SQLAlchemy adapter for Dev Agent readiness checks."""

from shared.db.health import database_is_ready
from shared.utils.logger import get_logger

from ..core.health_ports import DevHealthStore
from .database import DatabaseManager

logger = get_logger("dev_agent.health_store")


class SqlAlchemyDevHealthStore(DevHealthStore):
    """SQLAlchemy-backed Dev Agent database health check."""

    def __init__(self, db_manager: DatabaseManager):
        self._db_manager = db_manager

    async def is_database_ready(self) -> bool:
        return await database_is_ready(self._db_manager, logger)
