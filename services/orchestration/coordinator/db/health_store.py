"""SQLAlchemy adapter for Coordinator readiness checks."""

from shared.db.health import database_is_ready
from shared.utils.logger import get_logger

from ..core.health_ports import CoordinatorHealthStore
from .database import DatabaseManager

logger = get_logger("coordinator.health_store")


class SqlAlchemyCoordinatorHealthStore(CoordinatorHealthStore):
    """SQLAlchemy-backed Coordinator database health check."""

    def __init__(self, db_manager: DatabaseManager):
        self._db_manager = db_manager

    async def is_database_ready(self) -> bool:
        return await database_is_ready(
            self._db_manager,
            logger,
            failure_event="coordinator_health_check_db_failed",
        )
