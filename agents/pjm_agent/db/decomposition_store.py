"""SQLAlchemy adapter for PJM decomposition persistence."""

from contextlib import asynccontextmanager
from typing import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession

from shared.core.identifiers import OpenProjectProjectId, WorkPackageId
from shared.schemas.event import Event

from ..core.decomposition_ports import PJMDecompositionStore, PJMDecompositionTransaction
from ..core.domain.lifecycle.decomposition_lifecycle import DecompositionStatus
from .database import DatabaseManager
from .repository import DecompositionRepository, PJMEventOutboxRepository


class _SqlAlchemyPJMDecompositionTransaction(PJMDecompositionTransaction):
    """SQLAlchemy-backed transaction-scoped decomposition operations."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._decompositions = DecompositionRepository(session)
        self._outbox = PJMEventOutboxRepository(session)
        self.completed = False

    async def create(
        self,
        wp_id: WorkPackageId,
        project_id: OpenProjectProjectId,
        decompose_result: dict,
        assignee_id: int | None = None,
    ):
        return await self._decompositions.create(
            wp_id=wp_id,
            project_id=project_id,
            decompose_result=decompose_result,
            assignee_id=assignee_id,
        )

    async def get_by_wp_id(self, wp_id: WorkPackageId, *, for_update: bool = False):
        return await self._decompositions.get_by_wp_id(wp_id, for_update=for_update)

    async def update_status(
        self,
        wp_id: WorkPackageId,
        status: DecompositionStatus,
        approved_by: str | None = None,
        *,
        decompose_result: dict | None = None,
    ) -> bool:
        return await self._decompositions.update_status(
            wp_id=wp_id,
            status=status,
            approved_by=approved_by,
            decompose_result=decompose_result,
        )

    async def delete_by_wp_id(self, wp_id: WorkPackageId) -> bool:
        return await self._decompositions.delete_by_wp_id(wp_id)

    async def get_published_event(self, event_id: str) -> Event | None:
        return await self._outbox.get_published_event(event_id)

    async def stage_event(self, event: Event) -> None:
        await self._outbox.add(event)

    async def commit(self) -> None:
        await self._session.commit()
        self.completed = True

    async def rollback(self) -> None:
        await self._session.rollback()
        self.completed = True


class SqlAlchemyPJMDecompositionStore(PJMDecompositionStore):
    """SQLAlchemy-backed decomposition workflow store."""

    def __init__(self, db_manager: DatabaseManager):
        self._db_manager = db_manager

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[PJMDecompositionTransaction]:
        async with self._db_manager.async_session() as session:
            transaction = _SqlAlchemyPJMDecompositionTransaction(session)
            try:
                yield transaction
            except Exception:
                if not transaction.completed:
                    await transaction.rollback()
                raise
            finally:
                if not transaction.completed:
                    await transaction.rollback()

    async def list_stale_pending(
        self,
        *,
        older_than_hours: int = 24,
    ):
        async with self._db_manager.session() as session:
            repo = DecompositionRepository(session)
            return await repo.get_stale_pending(older_than_hours=older_than_hours)
