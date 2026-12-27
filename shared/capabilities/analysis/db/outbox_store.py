"""SQLAlchemy adapter for Analysis event outbox persistence."""

from shared.infra.outbox import SqlAlchemyOutboxStore

from ..core.outbox_ports import AnalysisEventOutboxStore
from .database import DatabaseManager
from .repository import AnalysisEventOutboxRepository


class SqlAlchemyAnalysisEventOutboxStore(SqlAlchemyOutboxStore, AnalysisEventOutboxStore):
    """SQLAlchemy-backed Analysis event outbox store."""

    def __init__(self, db_manager: DatabaseManager):
        super().__init__(db_manager, AnalysisEventOutboxRepository)
