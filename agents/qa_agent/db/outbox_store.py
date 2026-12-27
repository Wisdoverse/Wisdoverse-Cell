"""SQLAlchemy adapter for QA event outbox persistence."""

from shared.infra.outbox import SqlAlchemyOutboxStore
from shared.schemas.event import Event

from ..core.outbox_ports import QAEventOutboxStore
from .database import DatabaseManager
from .repository import QAEventOutboxRepository


class SqlAlchemyQAEventOutboxStore(SqlAlchemyOutboxStore, QAEventOutboxStore):
    """SQLAlchemy-backed QA event outbox store."""

    def __init__(self, db_manager: DatabaseManager):
        super().__init__(db_manager, QAEventOutboxRepository)

    async def add(self, event: Event) -> None:
        async with self._db_manager.session() as session:
            await self.stage(session, event)

    async def stage(self, session: object, event: Event) -> None:
        outbox = QAEventOutboxRepository(session)
        await outbox.add(event)
