"""SQLAlchemy adapter for Dev workflow logs."""

from shared.core.identifiers import DevTaskId

from ..core.repositories import DevWorkflowLogRepositoryPort, DevWorkflowLogSnapshot
from .repository import DevWorkflowLogRepository


class SqlAlchemyDevWorkflowLogStore(DevWorkflowLogRepositoryPort):
    """Session-scoped workflow log store."""

    def __init__(self, session):
        self._repo = DevWorkflowLogRepository(session)

    async def create_log(self, task_id: DevTaskId, **kwargs):
        return DevWorkflowLogSnapshot.from_record(
            await self._repo.create_log(DevTaskId(str(task_id)), **kwargs)
        )

    async def get_original_intake(self, task_id: DevTaskId) -> DevWorkflowLogSnapshot | None:
        data = await self._repo.get_original_intake(task_id)
        return DevWorkflowLogSnapshot(data) if data is not None else None

    async def get_latest_plan(self, task_id: DevTaskId) -> DevWorkflowLogSnapshot | None:
        data = await self._repo.get_latest_plan(task_id)
        return DevWorkflowLogSnapshot(data) if data is not None else None

    async def get_trace_id(self, task_id: DevTaskId) -> str | None:
        intake = await self.get_original_intake(task_id)
        if intake is not None:
            return intake.trace_id
        return await self._repo.get_legacy_trace_id(task_id)
