from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agents.dev_agent.core.event_use_cases import DevEventUseCase
from agents.dev_agent.models.schemas import RiskLevel, SanitizedTask
from shared.schemas.event import Event, EventTypes


class _SessionContext:
    def __init__(self, uow):
        self.uow = uow

    async def __aenter__(self):
        return self.uow

    async def __aexit__(self, exc_type, exc, tb):
        if not self.uow.completed:
            await self.uow.rollback()
        return False


class _Factory:
    def create_event(
        self,
        event_type: str,
        payload: dict,
        trace_id: str | None = None,
    ) -> Event:
        return Event.create(
            event_type=event_type,
            source_agent="dev-agent",
            payload=payload,
            trace_id=trace_id,
        )


class _Sanitizer:
    def sanitize(self, task_input):
        return SanitizedTask(**task_input.model_dump())


class _RiskAssessor:
    def __init__(self, risk: RiskLevel = RiskLevel.MEDIUM):
        self._risk = risk

    def assess(self, task: SanitizedTask) -> RiskLevel:
        return self._risk


class _UnitOfWork:
    def __init__(self, repo, log_repo):
        self.tasks = repo
        self.workflow_logs = log_repo
        self.completed = False
        self.commit = AsyncMock(side_effect=self._commit)
        self.rollback = AsyncMock(side_effect=self._rollback)

    async def _commit(self) -> None:
        self.completed = True

    async def _rollback(self) -> None:
        self.completed = True


def _use_case(
    *,
    risk: RiskLevel = RiskLevel.MEDIUM,
    has_db=True,
    session=None,
    repo=None,
    log_repo=None,
    task_processor=None,
) -> tuple[DevEventUseCase, SimpleNamespace]:
    repo = repo or AsyncMock()
    log_repo = log_repo or AsyncMock()
    uow = session or _UnitOfWork(repo, log_repo)
    task_processor = task_processor or AsyncMock(return_value=[])

    context = SimpleNamespace(
        uow=uow,
        repo=repo,
        log_repo=log_repo,
        task_processor=task_processor,
    )
    use_case = DevEventUseCase(
        sanitizer=_Sanitizer(),
        risk_assessor=_RiskAssessor(risk),
        has_db=lambda: has_db,
        uow_factory=lambda: _SessionContext(uow),
        task_processor=task_processor,
        event_factory=_Factory(),
    )
    return use_case, context


@pytest.mark.asyncio
async def test_unknown_event_returns_no_events() -> None:
    use_case, _ = _use_case()

    result = await use_case.handle(
        Event.create(
            event_type="unknown.event",
            source_agent="test",
            payload={},
        )
    )

    assert result == []


@pytest.mark.asyncio
async def test_tasks_ready_rejects_critical_task_without_database() -> None:
    use_case, context = _use_case(risk=RiskLevel.CRITICAL, has_db=False)

    result = await use_case.handle(
        Event.create(
            event_type=EventTypes.PM_TASKS_READY_FOR_DEV,
            source_agent="pjm-agent",
            payload={
                "wp_id": 1,
                "tasks": [
                    {
                        "id": 11,
                        "title": "Database migration",
                        "description": "Run alembic migration",
                        "estimated_hours": 2,
                    }
                ],
            },
            trace_id="trace-dev",
        )
    )

    assert len(result) == 1
    assert result[0].event_type == EventTypes.DEV_TASK_FAILED
    assert result[0].source_agent == "dev-agent"
    assert result[0].metadata.trace_id == "trace-dev"
    assert result[0].payload["wp_id"] == 11
    assert "CRITICAL risk" in result[0].payload["error"]
    context.task_processor.assert_not_awaited()


@pytest.mark.asyncio
async def test_tasks_ready_processes_sanitized_tasks_and_commits() -> None:
    task_event = Event.create(
        event_type=EventTypes.DEV_WORKFLOW_CREATED,
        source_agent="dev-agent",
        payload={"task_id": "dev-123"},
        trace_id="trace-dev",
    )
    processor = AsyncMock(return_value=[task_event])
    use_case, context = _use_case(task_processor=processor)

    result = await use_case.handle(
        Event.create(
            event_type=EventTypes.PM_TASKS_READY_FOR_DEV,
            source_agent="pjm-agent",
            payload={
                "wp_id": 100,
                "tasks": [
                    {
                        "id": 123,
                        "title": "Implement endpoint",
                        "description": "Add route",
                        "estimated_hours": 3,
                    }
                ],
            },
            trace_id="trace-dev",
        )
    )

    assert result == [task_event]
    context.uow.commit.assert_awaited_once()
    context.uow.rollback.assert_not_awaited()
    processor.assert_awaited_once()
    sanitized = processor.await_args.args[0]
    assert sanitized.wp_id == 123
    assert processor.await_args.args[1] == RiskLevel.MEDIUM
    assert processor.await_args.args[2] is context.repo
    assert processor.await_args.args[3] is context.log_repo
    assert processor.await_args.kwargs["trace_id"] == "trace-dev"


@pytest.mark.parametrize("verdict", ["PASS", "FAIL", "ERROR"])
@pytest.mark.parametrize("trigger", ["event", "manual"])
@pytest.mark.asyncio
async def test_unverified_qa_completion_cannot_update_a_reviewing_task(verdict, trigger) -> None:
    repo = AsyncMock()
    repo.get_by_mr_iid.return_value = SimpleNamespace(id="dev-1", status="reviewing", mr_iid=7)
    use_case, context = _use_case(repo=repo)

    result = await use_case.handle(
        Event.create(
            event_type=EventTypes.QA_ACCEPTANCE_COMPLETED,
            source_agent="qa-agent",
            payload={
                "run_id": "run_legacy",
                "agent_name": "dev-agent",
                "mr_iid": 7,
                "gitlab_project_id": 42,
                "commit_sha": "a" * 40,
                "trigger": trigger,
                "summary": {"l0_gate": verdict},
            },
            trace_id="trace-qa",
        )
    )

    assert result == []
    repo.get_by_mr_iid.assert_not_awaited()
    repo.update_status.assert_not_awaited()
    context.uow.commit.assert_not_awaited()
    context.uow.rollback.assert_not_awaited()
