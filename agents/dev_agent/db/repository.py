"""Repository layer for dev_agent."""
import inspect
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from shared.core.identifiers import DevTaskId, WorkPackageId
from shared.core.ids import generate_id
from shared.schemas.event import Event
from shared.utils.logger import get_logger

from ..core.domain.lifecycle.task_lifecycle import (
    ACTIVE_STATUSES,
    AWAITING_APPROVAL,
    EXPIRED,
    FAILED,
    IN_PROGRESS_STATUSES,
    PENDING,
    PLANNING,
    TaskStatus,
)
from ..core.domain.task import InvalidTaskTransitionError, Task
from ..core.domain.task_values import RiskLevel, risk_level_value
from ..core.repositories import AmbiguousWorkflowLogError
from ..models.dev import DevAgentEventOutbox, DevAgentTask, DevAgentWorkflowLog

logger = get_logger("dev_agent.repository")


class DevTaskRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def create_task(
        self,
        wp_id: WorkPackageId,
        task_title: str,
        risk_level: RiskLevel | str = RiskLevel.MEDIUM,
        *,
        native_child: dict | None = None,
    ) -> DevAgentTask | None:
        """Create task atomically. Returns None if wp_id already exists (idempotent)."""
        stmt = pg_insert(DevAgentTask).values(
            id=generate_id("dev"),
            wp_id=int(wp_id),
            task_title=task_title,
            risk_level=risk_level_value(risk_level),
            **({"native_child": native_child} if native_child is not None else {}),
        ).on_conflict_do_nothing(index_elements=["wp_id"])
        result = await self.session.execute(stmt)
        await self.session.flush()
        if result.rowcount == 0:
            return None  # Already exists
        return await self.get_by_wp_id(wp_id)

    async def get_by_wp_id(self, wp_id: WorkPackageId) -> DevAgentTask | None:
        result = await self.session.execute(
            select(DevAgentTask).where(DevAgentTask.wp_id == int(wp_id))
        )
        return result.scalar_one_or_none()

    async def get_by_wp_ids(self, wp_ids: list[int]) -> list[DevAgentTask]:
        return list(await self.session.scalars(select(DevAgentTask).where(DevAgentTask.wp_id.in_(wp_ids))))

    async def get_by_id(self, task_id: DevTaskId) -> DevAgentTask | None:
        result = await self.session.execute(
            select(DevAgentTask).where(DevAgentTask.id == str(task_id))
        )
        return result.scalar_one_or_none()

    async def lock_by_id(self, task_id: DevTaskId) -> DevAgentTask | None:
        result = await self.session.execute(
            select(DevAgentTask).where(DevAgentTask.id == str(task_id)).with_for_update()
        )
        return result.scalar_one_or_none()

    async def lock_by_mr_iid(self, project_id: int, mr_iid: int) -> DevAgentTask | None:
        result = await self.session.execute(
            select(DevAgentTask).where(
                DevAgentTask.gitlab_project_id == project_id,
                DevAgentTask.mr_iid == mr_iid,
            ).with_for_update()
        )
        return result.scalar_one_or_none()

    async def lock_by_qa_trigger(self, trigger_id: str) -> DevAgentTask | None:
        result = await self.session.execute(
            select(DevAgentTask).where(
                DevAgentTask.qa_handoff["qa_trigger_event_id"].as_string() == trigger_id,
            ).with_for_update()
        )
        return result.scalar_one_or_none()

    async def save_qa_handoff(self, task_id: DevTaskId, handoff: dict) -> None:
        await self.session.execute(
            update(DevAgentTask).where(DevAgentTask.id == str(task_id)).values(qa_handoff=handoff)
        )

    async def save_native_dispatch(self, task_id: DevTaskId, dispatch: dict) -> None:
        await self.session.execute(
            update(DevAgentTask).where(DevAgentTask.id == str(task_id)).values(
                native_dispatch=dispatch, updated_at=datetime.now(UTC),
            )
        )

    async def list_native_dispatch_tasks(self, limit: int) -> list[DevAgentTask]:
        checkpoint = DevAgentTask.native_dispatch
        result = await self.session.execute(
            select(DevAgentTask)
            .where(
                DevAgentTask.status.in_((PLANNING, AWAITING_APPROVAL)),
                checkpoint["phase"].as_string().in_(("ready", "created", "starting")),
                checkpoint["attempt"].as_integer() == DevAgentTask.retry_count,
            )
            .order_by(DevAgentTask.updated_at, DevAgentTask.id)
            .limit(limit)
        )
        return list(result.scalars().all())

    async def update_status(
        self,
        task_id: DevTaskId,
        new_status: TaskStatus,
        **kwargs,
    ) -> bool:
        task = await self.get_by_id(task_id)
        if not task:
            logger.error("update_status_task_not_found", task_id=task_id, target_status=new_status)
            return False
        try:
            aggregate = Task(task_id=task_id, status=task.status)
            aggregate.transition_to(new_status)
            aggregate.pull_events()
        except (InvalidTaskTransitionError, ValueError) as exc:
            logger.error(
                "invalid_status_transition",
                task_id=task_id,
                from_status=task.status,
                to_status=new_status,
                error=str(exc),
            )
            return False
        task.status = str(aggregate.status)
        task.updated_at = datetime.now(UTC)
        for key, value in kwargs.items():
            if hasattr(task, key):
                setattr(task, key, value)
        await self.session.flush()
        return True

    async def mark_polled(
        self, task_id: DevTaskId, *, polled_at: datetime, expected_status: TaskStatus | None = None,
    ) -> bool:
        query = update(DevAgentTask).where(DevAgentTask.id == str(task_id))
        if expected_status is not None:
            query = query.where(DevAgentTask.status == expected_status)
        updated = await self.session.scalar(
            query.values(last_polled_at=polled_at, updated_at=polled_at).returning(DevAgentTask.id)
        )
        if updated is None and expected_status is None:
            logger.error("mark_polled_task_not_found", task_id=task_id)
        return updated is not None

    async def list_active_tasks(self) -> list[DevAgentTask]:
        result = await self.session.execute(
            select(DevAgentTask).where(
                DevAgentTask.status.in_(ACTIVE_STATUSES)
            )
        )
        return list(result.scalars().all())

    async def list_pending_tasks(self, limit: int = 5) -> list[DevAgentTask]:
        result = await self.session.execute(
            select(DevAgentTask)
            .where(DevAgentTask.status == str(PENDING))
            .order_by(func.coalesce(DevAgentTask.last_polled_at, DevAgentTask.created_at), DevAgentTask.id)
            .limit(limit)
        )
        return list(result.scalars().all())

    async def list_native_rework_tasks(self, limit: int) -> list[DevAgentTask]:
        result = await self.session.execute(
            select(DevAgentTask)
            .where(
                DevAgentTask.status == PLANNING,
                DevAgentTask.native_child.is_not(None),
                DevAgentTask.native_dispatch["phase"].as_string() == "started",
                DevAgentTask.native_dispatch["attempt"].as_integer() == DevAgentTask.retry_count - 1,
            )
            .order_by(DevAgentTask.updated_at)
            .limit(limit)
        )
        return list(result.scalars().all())

    async def list_failed_tasks(self, limit: int = 50) -> list[DevAgentTask]:
        result = await self.session.execute(
            select(DevAgentTask)
            .where(DevAgentTask.status == str(FAILED))
            .order_by(DevAgentTask.updated_at.desc())
            .limit(limit)
        )
        return list(result.scalars().all())

    async def list_planning_tasks(self, limit: int = 5) -> list[DevAgentTask]:
        """List tasks in 'planning' status (for retry re-entry via reconcile)."""
        result = await self.session.execute(
            select(DevAgentTask)
            .where(DevAgentTask.status == str(PLANNING))
            .order_by(DevAgentTask.created_at)
            .limit(limit)
        )
        return list(result.scalars().all())

    async def count_active_workflows(self) -> int:
        result = await self.session.execute(
            select(func.count(DevAgentTask.id)).where(
                DevAgentTask.status.in_(IN_PROGRESS_STATUSES)
            )
        )
        return result.scalar_one()

    async def expire_stale_pending(self, hours: int = 24) -> int:
        cutoff = datetime.now(UTC) - timedelta(hours=hours)
        result = await self.session.execute(
            select(DevAgentTask)
            .where(DevAgentTask.status == str(PENDING))
            .where(DevAgentTask.created_at < cutoff)
        )
        stale_tasks = list(result.scalars().all())
        expired = 0
        now = datetime.now(UTC)
        for task in stale_tasks:
            try:
                aggregate = Task(task_id=task.id, status=task.status)
                aggregate.transition_to(EXPIRED)
                aggregate.pull_events()
            except (InvalidTaskTransitionError, ValueError) as exc:
                logger.error(
                    "expire_stale_pending_transition_failed",
                    task_id=task.id,
                    from_status=task.status,
                    to_status=EXPIRED,
                    error=str(exc),
                )
                continue
            task.status = str(aggregate.status)
            task.updated_at = now
            expired += 1
        await self.session.flush()
        return expired


class DevWorkflowLogRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def create_log(self, task_id: DevTaskId, **kwargs) -> DevAgentWorkflowLog:
        log = DevAgentWorkflowLog(
            id=generate_id("dwl"), task_id=str(task_id), **kwargs
        )
        self.session.add(log)
        await self.session.flush()
        return log

    async def get_original_intake(self, task_id: DevTaskId) -> dict | None:
        value = DevAgentWorkflowLog.workflow_json
        return await self._read_history(task_id, value, value.has_key("task_input"), latest=False)

    async def get_latest_plan(self, task_id: DevTaskId) -> dict | None:
        value = DevAgentWorkflowLog.workflow_json
        return await self._read_history(task_id, value, value.has_key("nodes"), latest=True)

    async def get_legacy_trace_id(self, task_id: DevTaskId) -> str | None:
        trace = DevAgentWorkflowLog.workflow_json["metadata"]["trace_id"]
        return await self._read_history(
            task_id, trace.astext, (func.jsonb_typeof(trace) == "string") & (trace.astext != ""),
            latest=True,
        )

    async def _read_history(self, task_id: DevTaskId, value, predicate, *, latest: bool):
        created_at = DevAgentWorkflowLog.created_at
        extremum = func.max if latest else func.min
        history = (
            select(value.label("payload"), created_at, extremum(created_at).over().label("ordered_at"))
            .where(DevAgentWorkflowLog.task_id == str(task_id), predicate)
            .subquery()
        )
        # A tied or undated record cannot prove which payload came first or last.
        candidates = (await self.session.scalars(
            select(history.c.payload).where(
                or_(history.c.created_at.is_(None), history.c.created_at == history.c.ordered_at)
            )
        )).all()
        if not candidates:
            return None
        if any(data != candidates[0] for data in candidates[1:]):
            raise AmbiguousWorkflowLogError("Conflicting Dev workflow logs")
        return candidates[0]


class DevEventOutboxRepository:
    """Dev integration-event outbox data access."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def add(self, event: Event) -> DevAgentEventOutbox:
        """Store an integration event in the local transaction outbox."""
        payload = event.model_dump(mode="json")
        row = DevAgentEventOutbox(
            event_id=event.event_id,
            event_type=event.event_type,
            source_agent=event.source_agent,
            payload=payload["payload"],
            schema_version=event.schema_version,
            trace_id=payload["metadata"].get("trace_id"),
            correlation_id=payload["metadata"].get("correlation_id"),
            retry_count=payload["metadata"].get("retry_count", 0),
            status="pending",
            attempts=0,
        )
        add_result = self.session.add(row)
        if inspect.isawaitable(add_result):
            await add_result
        flush_result = self.session.flush()
        if inspect.isawaitable(flush_result):
            await flush_result
        return row

    async def list_pending(self, limit: int = 100) -> list[DevAgentEventOutbox]:
        """List pending events for retry dispatch."""
        result = await self.session.execute(
            select(DevAgentEventOutbox)
            .where(DevAgentEventOutbox.status == "pending")
            .order_by(DevAgentEventOutbox.created_at, DevAgentEventOutbox.event_id)
            .limit(limit)
        )
        return list(result.scalars().all())

    async def mark_published(self, event_id: str) -> None:
        """Mark an outbox row as published."""
        await self.session.execute(
            update(DevAgentEventOutbox)
            .where(
                DevAgentEventOutbox.event_id == event_id,
                DevAgentEventOutbox.status == "pending",
            )
            .values(
                status="published",
                attempts=DevAgentEventOutbox.attempts + 1,
                published_at=datetime.now(UTC),
                last_error=None,
            )
        )

    async def mark_failed(self, event_id: str, error: str) -> None:
        """Record a publish failure without removing the pending event."""
        await self.session.execute(
            update(DevAgentEventOutbox)
            .where(
                DevAgentEventOutbox.event_id == event_id,
                DevAgentEventOutbox.status == "pending",
            )
            .values(
                attempts=DevAgentEventOutbox.attempts + 1,
                last_error=error[:1000],
            )
        )
