"""SQLAlchemy adapter for Dev task persistence."""

from sqlalchemy.ext.asyncio import AsyncSession

from shared.core.identifiers import DevTaskId, WorkPackageId

from ..core.domain.lifecycle.task_lifecycle import TaskStatus
from ..core.domain.task_values import RiskLevel, risk_level_value
from ..core.repositories import DevTaskRepositoryPort, DevTaskSnapshot
from .repository import DevTaskRepository


class SqlAlchemyDevTaskStore(DevTaskRepositoryPort):
    """SQLAlchemy-backed Dev task store."""

    def __init__(self, session: AsyncSession):
        self._tasks = DevTaskRepository(session)

    async def create_task(
        self,
        wp_id: WorkPackageId,
        task_title: str,
        risk_level: RiskLevel | str = RiskLevel.MEDIUM,
        *,
        native_child: dict | None = None,
    ):
        row = await self._tasks.create_task(
            wp_id=WorkPackageId(int(wp_id)),
            task_title=task_title,
            risk_level=risk_level_value(risk_level),
            **({"native_child": native_child} if native_child is not None else {}),
        )
        return _task_snapshot(row)

    async def get_by_wp_id(self, wp_id: WorkPackageId):
        return _task_snapshot(await self._tasks.get_by_wp_id(WorkPackageId(int(wp_id))))

    async def get_by_wp_ids(self, wp_ids: list[int]) -> list[DevTaskSnapshot]:
        return _task_snapshots(await self._tasks.get_by_wp_ids(wp_ids))

    async def get_by_id(self, task_id: DevTaskId):
        return _task_snapshot(await self._tasks.get_by_id(DevTaskId(str(task_id))))

    async def lock_by_id(self, task_id: DevTaskId) -> DevTaskSnapshot | None:
        return _task_snapshot(await self._tasks.lock_by_id(task_id))

    async def lock_by_mr_iid(self, project_id: int, mr_iid: int) -> DevTaskSnapshot | None:
        return _task_snapshot(await self._tasks.lock_by_mr_iid(project_id, mr_iid))

    async def lock_by_qa_trigger(self, trigger_id: str) -> DevTaskSnapshot | None:
        return _task_snapshot(await self._tasks.lock_by_qa_trigger(trigger_id))

    async def save_qa_handoff(self, task_id: DevTaskId, handoff: dict) -> None:
        await self._tasks.save_qa_handoff(task_id, handoff)

    async def save_native_dispatch(self, task_id: DevTaskId, dispatch: dict) -> None:
        await self._tasks.save_native_dispatch(task_id, dispatch)

    async def list_native_dispatch_tasks(self, limit: int = 20):
        return _task_snapshots(await self._tasks.list_native_dispatch_tasks(limit))

    async def update_status(
        self,
        task_id: DevTaskId,
        new_status: TaskStatus,
        **kwargs,
    ) -> bool:
        return await self._tasks.update_status(
            DevTaskId(str(task_id)),
            TaskStatus(str(new_status)),
            **kwargs,
        )

    async def mark_polled(self, task_id: DevTaskId, *, polled_at, expected_status: TaskStatus | None = None) -> bool:
        return await self._tasks.mark_polled(
            DevTaskId(str(task_id)),
            polled_at=polled_at, expected_status=expected_status,
        )

    async def list_active_tasks(self):
        return _task_snapshots(await self._tasks.list_active_tasks())

    async def list_pending_tasks(self, limit: int = 5):
        return _task_snapshots(await self._tasks.list_pending_tasks(limit=limit))

    async def list_planning_tasks(self, limit: int = 5):
        return _task_snapshots(await self._tasks.list_planning_tasks(limit=limit))

    async def list_native_rework_tasks(self, limit: int = 20):
        return _task_snapshots(await self._tasks.list_native_rework_tasks(limit))

    async def list_failed_tasks(self, limit: int = 50):
        return _task_snapshots(await self._tasks.list_failed_tasks(limit=limit))

    async def count_active_workflows(self) -> int:
        return await self._tasks.count_active_workflows()

    async def expire_stale_pending(self, hours: int = 24) -> int:
        return await self._tasks.expire_stale_pending(hours=hours)


def _task_snapshot(record) -> DevTaskSnapshot | None:
    if record is None:
        return None
    return DevTaskSnapshot.from_record(record)


def _task_snapshots(records) -> list[DevTaskSnapshot]:
    return [DevTaskSnapshot.from_record(record) for record in records]
