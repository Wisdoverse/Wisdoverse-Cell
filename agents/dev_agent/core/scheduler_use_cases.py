"""Application use cases for Dev Agent scheduled operations."""
from __future__ import annotations

from datetime import timedelta

from pydantic import ValidationError

from .domain.lifecycle.task_lifecycle import COMPLETED, FAILED, TaskStatus
from .domain.native_delivery import NativeDispatch
from .repositories import DevTaskRecord, DevTaskRepositoryPort


def workflow_poll_interval(elapsed: timedelta) -> timedelta | None:
    """Return the minimum external workflow poll interval for elapsed runtime."""
    if elapsed < timedelta(minutes=10):
        return timedelta(seconds=30)
    if elapsed < timedelta(hours=2):
        return timedelta(minutes=2)
    if elapsed < timedelta(hours=6):
        return timedelta(minutes=5)
    return None


class DevSchedulerUseCase:
    """Application boundary for scheduled Dev Agent maintenance tasks."""

    def poll_interval(self, elapsed: timedelta) -> timedelta | None:
        return workflow_poll_interval(elapsed)

    def native_poll_status(self, task: DevTaskRecord, workflow: dict) -> TaskStatus | None:
        """Classify terminal status for the current confirmed native dispatch."""
        try:
            checkpoint = NativeDispatch.model_validate(task.native_dispatch)
        except ValidationError:
            return None
        if (
            workflow.get("id") != task.workflow_id or checkpoint.phase != "started"
            or checkpoint.workflow_id != task.workflow_id or checkpoint.attempt != task.retry_count
        ):
            return None
        state = workflow.get("status")
        if state in ("failed", "cancelled"):
            return FAILED
        return COMPLETED if state == "completed" else None

    async def expire_stale_pending(
        self,
        tasks: DevTaskRepositoryPort,
        *,
        hours: int = 24,
    ) -> int:
        return await tasks.expire_stale_pending(hours=hours)
