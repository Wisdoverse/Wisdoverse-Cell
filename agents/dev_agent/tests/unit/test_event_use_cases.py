from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agents.dev_agent.core.domain.qa_handoff import DevQAHandoff
from agents.dev_agent.core.event_use_cases import DevEventUseCase
from agents.dev_agent.models.schemas import RiskLevel, SanitizedTask
from shared.core.ids import generate_id, generate_ulid
from shared.schemas.agent import RetryableEventError
from shared.schemas.event import Event, EventTypes

_QA_TRIGGER = generate_id("evt")
_HEAD = "a" * 40
_CALLBACK = {
    "run_id": generate_ulid(),
    "agent_name": "dev-agent",
    "gitlab_project_id": 42,
    "mr_iid": 7,
    "commit_sha": _HEAD,
    "trigger": "event",
    "summary": {"l0_gate": "PASS"},
    "source_evidence": {
        "gitlab_project_id": 42,
        "mr_iid": 7,
        "head_sha": _HEAD,
        "qa_trigger_event_id": _QA_TRIGGER,
        "runtime_target": "agents/dev_agent",
        "report_sha256": "b" * 64,
        "manifest_sha256": "c" * 64,
        "files_checked": 1,
        "scope": "runtime-python-l0",
    },
}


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
        self.outbox = AsyncMock()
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
    collector=None,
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
        collector=collector,
        task_processor=task_processor,
        publish_staged_events=AsyncMock(),
    )
    use_case = DevEventUseCase(
        sanitizer=_Sanitizer(),
        risk_assessor=_RiskAssessor(risk),
        has_db=lambda: has_db,
        uow_factory=lambda: _SessionContext(uow),
        result_collector_factory=lambda _repo, _log_repo: collector,
        task_processor=task_processor,
        event_factory=_Factory(),
        publish_staged_events=context.publish_staged_events,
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


@pytest.mark.asyncio
async def test_qa_result_stages_before_commit_and_eagerly_publishes_after_commit() -> None:
    handoff = DevQAHandoff(
        workflow_id="wf-dev-1",
        wp_id=1,
        gitlab_project_id=42,
        mr_iid=7,
        head_sha=_HEAD,
        qa_trigger_event_id=_QA_TRIGGER,
        agent_name="dev-agent",
        runtime_target="agents/dev_agent",
    )
    task = SimpleNamespace(
        id="dev-1", status="reviewing", mr_iid=7, workflow_id="wf-dev-1", wp_id=1,
        gitlab_project_id=42, qa_handoff=handoff.model_dump(),
    )
    repo = AsyncMock()
    repo.lock_by_mr_iid = AsyncMock(return_value=task)
    result_event = Event.create(
        event_type=EventTypes.DEV_TASK_COMPLETED,
        source_agent="dev-agent",
        payload={"task_id": "dev-1"},
    )
    collector = AsyncMock()
    collector.handle_qa_result = AsyncMock(return_value=[result_event])
    collector.verify_qa_result.return_value = handoff
    use_case, context = _use_case(repo=repo, collector=collector)

    async def add_before_commit(event):
        assert event is result_event
        assert not context.uow.completed

    async def publish_after_commit(events):
        assert events == [result_event]
        assert context.uow.completed
        context.uow.commit.assert_awaited_once()

    context.uow.outbox.add.side_effect = add_before_commit
    context.publish_staged_events.side_effect = publish_after_commit

    result = await use_case.handle(
        Event.create(
            event_type=EventTypes.QA_ACCEPTANCE_COMPLETED,
            source_agent="qa-agent",
            payload=_CALLBACK,
            trace_id="trace-qa",
        )
    )

    assert result == []
    repo.lock_by_mr_iid.assert_awaited_once_with(42, 7)
    collector.verify_qa_result.assert_awaited_once_with(task, handoff)
    accepted = repo.save_qa_handoff.await_args.args[1]["accepted_result"]
    assert accepted["run_id"] == _CALLBACK["run_id"]
    context.uow.outbox.add.assert_awaited_once_with(result_event)
    context.publish_staged_events.assert_awaited_once_with([result_event])
    collector.notify_qa_result.assert_awaited_once_with(task, [result_event])
    collector.handle_qa_result.assert_awaited_once_with(
        task,
        _CALLBACK,
    )
    context.uow.commit.assert_awaited_once()
    context.uow.rollback.assert_not_awaited()


@pytest.mark.asyncio
async def test_qa_result_missing_mr_iid_returns_no_events() -> None:
    repo = AsyncMock()
    use_case, context = _use_case(repo=repo)

    result = await use_case.handle(
        Event.create(
            event_type=EventTypes.QA_ACCEPTANCE_COMPLETED,
            source_agent="qa-agent",
            payload={},
        )
    )

    assert result == []
    repo.lock_by_mr_iid.assert_not_awaited()
    context.uow.commit.assert_not_awaited()
    context.uow.rollback.assert_not_awaited()


@pytest.mark.parametrize("verdict", ["PASS", "FAIL", "ERROR"])
@pytest.mark.parametrize("trigger", ["event", "manual"])
@pytest.mark.parametrize("has_db", [True, False])
@pytest.mark.asyncio
async def test_unverified_qa_completion_cannot_update_a_reviewing_task(verdict, trigger, has_db) -> None:
    repo = AsyncMock()
    repo.lock_by_mr_iid.return_value = SimpleNamespace(id="dev-1", status="reviewing", mr_iid=7)
    use_case, context = _use_case(repo=repo, has_db=has_db)
    payload = {
        key: value for key, value in _CALLBACK.items()
        if key != "source_evidence"
    }
    payload.update(trigger=trigger, summary={"l0_gate": verdict})

    assert await use_case.handle(Event.create(
        event_type=EventTypes.QA_ACCEPTANCE_COMPLETED,
        source_agent="qa-agent",
        payload=payload,
        trace_id="trace-qa",
    )) == []

    repo.lock_by_mr_iid.assert_not_awaited()
    repo.update_status.assert_not_awaited()
    context.uow.commit.assert_not_awaited()
    context.uow.rollback.assert_not_awaited()


@pytest.mark.parametrize("payload", [
    _CALLBACK,
    {
        "run_id": generate_ulid(), "agent_name": "dev-agent", "trigger": "event",
        "summary": {"l0_gate": "ERROR"}, "source_retryable": True, "qa_trigger_event_id": _QA_TRIGGER,
    },
])
@pytest.mark.asyncio
async def test_correlated_callback_requests_redelivery_until_database_is_initialized(payload) -> None:
    use_case, context = _use_case(has_db=False)
    event = Event.create(
        event_type=EventTypes.QA_ACCEPTANCE_COMPLETED,
        source_agent="qa-agent",
        payload=payload,
    )

    with pytest.raises(RetryableEventError, match="Dev could not persist the QA result"):
        await use_case.handle(event)

    context.uow.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_qa_result_ignores_wrong_task_status() -> None:
    repo = AsyncMock()
    repo.lock_by_mr_iid = AsyncMock(
        return_value=SimpleNamespace(id="dev-1", status="executing")
    )
    collector = AsyncMock()
    use_case, context = _use_case(repo=repo, collector=collector)

    result = await use_case.handle(
        Event.create(
            event_type=EventTypes.QA_ACCEPTANCE_COMPLETED,
            source_agent="qa-agent",
            payload=_CALLBACK,
        )
    )

    assert result == []
    collector.handle_qa_result.assert_not_awaited()
    collector.notify_qa_result.assert_not_awaited()
    context.uow.outbox.add.assert_not_awaited()
    context.uow.commit.assert_not_awaited()
    context.uow.rollback.assert_awaited_once()
