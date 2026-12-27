"""SQLAlchemy adapter for Evolution event outbox persistence."""

from shared.evolution.db.database import EvolutionDatabaseManager
from shared.evolution.db.repository import EvolutionEventOutboxRepository
from shared.infra.outbox import SqlAlchemyOutboxStore

from ..core.outbox_ports import EvolutionEventOutboxStore


class SqlAlchemyEvolutionEventOutboxStore(SqlAlchemyOutboxStore, EvolutionEventOutboxStore):
    """SQLAlchemy-backed Evolution event outbox store."""

    def __init__(self, db_manager: EvolutionDatabaseManager):
        super().__init__(db_manager, EvolutionEventOutboxRepository)
