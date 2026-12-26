"""SQLAlchemy adapter for Evolution readiness checks."""

from shared.db.health import database_is_ready
from shared.evolution.db.database import EvolutionDatabaseManager
from shared.utils.logger import get_logger

from ..core.health_ports import EvolutionHealthStore

logger = get_logger("evolution_module.health_store")


class SqlAlchemyEvolutionHealthStore(EvolutionHealthStore):
    """SQLAlchemy-backed Evolution database health check."""

    def __init__(self, db_manager: EvolutionDatabaseManager):
        self._db_manager = db_manager

    async def is_database_ready(self) -> bool:
        return await database_is_ready(self._db_manager, logger)
