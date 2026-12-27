"""SQLAlchemy adapter for Coordinator event outbox persistence."""

from shared.infra.outbox import SqlAlchemyOutboxStore

from ..core.outbox_ports import CoordinatorEventOutboxStore
from .database import DatabaseManager
from .repository import CoordinatorEventOutboxRepository


class SqlAlchemyCoordinatorEventOutboxStore(SqlAlchemyOutboxStore, CoordinatorEventOutboxStore):
    """SQLAlchemy-backed Coordinator event outbox store."""

    def __init__(self, db_manager: DatabaseManager):
        super().__init__(db_manager, CoordinatorEventOutboxRepository)
