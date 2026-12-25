from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agents.dev_agent.core.domain.qa_handoff import DevQAHandoff
from agents.dev_agent.core.event_use_cases import DevEventUseCase
from agents.dev_agent.core.input_sanitizer import InputSanitizer
from agents.dev_agent.core.risk_assessor import TaskRiskAssessor
from agents.dev_agent.models.schemas import RiskLevel
from shared.core.ids import generate_id, generate_ulid
from shared.schemas.agent import RetryableEventError
from shared.schemas.event import Event, EventMetadata, EventTypes
from shared.schemas.native_delivery import native_task_hash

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


_REQUIREMENT_CONTEXT = {
    "company_id": "company-test",
    "requirement_id": "requirement-test",
    "requirement_hash": "a" * 64,
    "goal_id": "goal-test",
    "work_item_id": "work-item-test",
    "handoff_event_id": generate_id("evt"),
    "trace_id": "trace-dev",
}
_NATIVE_CONTEXT = {
    **_REQUIREMENT_CONTEXT,
    "native_intake": {"control_plane_run_id": "run-test", "native_request_hash": "b" * 64},
    "project_id": 5,
    "wbs_approval_id": "approval-test",
    "delivery_run_id": "delivery-test",
}
_MAX_CHILD_ID = 2_147_483_647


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
    has_db=True,
    session=None,
    repo=None,
    log_repo=None,
    collector=None,
    task_processor=None,
    native_authority=None,
) -> tuple[DevEventUseCase, SimpleNamespace]:
    repo = repo or AsyncMock()
    log_repo = log_repo or AsyncMock()
    uow = session or _UnitOfWork(repo, log_repo)
    task_processor = task_processor or AsyncMock(return_value=[])

    context = SimpleNamespace(
        uow=uow,
        uow_factory=Mock(return_value=_SessionContext(uow)),
        native_authority=native_authority,
        repo=repo,
        log_repo=log_repo,
        collector=collector,
        task_processor=task_processor,
        publish_staged_events=AsyncMock(),
    )
    use_case = DevEventUseCase(
        sanitizer=InputSanitizer(),
        risk_assessor=TaskRiskAssessor(),
        has_db=lambda: has_db,
        uow_factory=context.uow_factory,
        result_collector_factory=lambda _repo, _log_repo: collector,
        task_processor=task_processor,
        event_factory=_Factory(),
        publish_staged_events=context.publish_staged_events,
        native_enabled=native_authority is not None,
        native_authority=native_authority,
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
    use_case, context = _use_case(has_db=False)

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


@pytest.mark.parametrize("delivery_context", [{}, _REQUIREMENT_CONTEXT], ids=["empty", "requirement"])
@pytest.mark.asyncio
async def test_tasks_ready_processes_sanitized_tasks_and_commits(delivery_context) -> None:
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
                "delivery_context": delivery_context,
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


def _task(child_id=11, **fields):
    return {"id": child_id, "title": "Add report", **fields}


def _handoff(payload, *, source="pjm-agent", version="1.0"):
    return Event(
        event_type=EventTypes.PM_TASKS_READY_FOR_DEV,
        source_agent=source,
        schema_version=version,
        payload=payload,
        metadata=EventMetadata(trace_id="trace-dev"),
    )


def _assert_batch_unstarted(context):
    context.native_authority.assert_not_awaited()
    context.uow_factory.assert_not_called()
    context.task_processor.assert_not_awaited()


@pytest.mark.parametrize("source, version", [
    ("coordinator", "1.0"),
    ("requirement-manager", "1.0"),
    ("pjm-agent", "2.0"),
])
@pytest.mark.asyncio
async def test_tasks_ready_requires_pjm_schema_v1(source, version) -> None:
    use_case, context = _use_case(native_authority=AsyncMock(return_value=True))
    event = _handoff({"wp_id": 100, "tasks": [_task()]}, source=source, version=version)

    assert await use_case.handle(event) == []
    _assert_batch_unstarted(context)


@pytest.mark.parametrize("delivery_context", [
    pytest.param(None, id="null"),
    pytest.param([], id="list"),
    pytest.param("requirement", id="string"),
    pytest.param({"native_intake": None}, id="partial-intake"),
    pytest.param({"project_id": 5}, id="partial-project"),
    pytest.param({"wbs_approval_id": "approval-test"}, id="partial-approval"),
    pytest.param({"delivery_run_id": "delivery-test"}, id="partial-release"),
])
@pytest.mark.asyncio
async def test_tasks_ready_rejects_bad_delivery_context(delivery_context) -> None:
    use_case, context = _use_case(native_authority=AsyncMock(return_value=True))
    event = _handoff({"wp_id": 100, "tasks": [_task()], "delivery_context": delivery_context})

    assert await use_case.handle(event) == []
    _assert_batch_unstarted(context)


@pytest.mark.parametrize("delivery_context", [{}, _NATIVE_CONTEXT], ids=["legacy", "native"])
@pytest.mark.parametrize("invalid_task", [
    pytest.param({"title": "Missing ID"}, id="missing-id"),
    pytest.param(_task(), id="duplicate-id"),
    pytest.param(_task(100), id="parent-id"),
    pytest.param(_task(0), id="zero-id"),
    pytest.param(_task(-1), id="negative-id"),
    pytest.param(_task(True), id="bool-id"),
    pytest.param(_task("12"), id="string-id"),
    pytest.param(_task(_MAX_CHILD_ID + 1), id="overflow-id"),
    pytest.param({"id": 12}, id="missing-title"),
    pytest.param(_task(12, title=" \t", description="Add report"), id="blank-title"),
    pytest.param(_task(12, title="x" * 201), id="long-title"),
    pytest.param(_task(12, description="x" * 5001), id="long-description"),
    pytest.param(_task(12, estimated_hours="2"), id="string-hours"),
    pytest.param(_task(12, related_files=[4]), id="non-string-file"),
    pytest.param("task", id="non-object-task"),
])
@pytest.mark.asyncio
async def test_tasks_ready_rejects_entire_malformed_batch(delivery_context, invalid_task) -> None:
    use_case, context = _use_case(native_authority=AsyncMock(return_value=True))
    event = _handoff({
        "wp_id": 100,
        "tasks": [_task(), invalid_task],
        "delivery_context": delivery_context,
    })

    assert await use_case.handle(event) == []
    _assert_batch_unstarted(context)


@pytest.mark.parametrize("payload", [
    pytest.param({"tasks": [_task()]}, id="missing-parent"),
    pytest.param({"wp_id": True, "tasks": [_task()]}, id="bool-parent"),
    pytest.param({"wp_id": "100", "tasks": [_task()]}, id="string-parent"),
    pytest.param({"wp_id": 0, "tasks": [_task()]}, id="zero-parent"),
    pytest.param({"wp_id": _MAX_CHILD_ID + 1, "tasks": [_task()]}, id="overflow-parent"),
    pytest.param({"wp_id": 100}, id="missing-roster"),
    pytest.param({"wp_id": 100, "tasks": []}, id="empty-roster"),
    pytest.param({"wp_id": 100, "tasks": None}, id="null-roster"),
    pytest.param({"wp_id": 100, "tasks": _task()}, id="object-roster"),
    pytest.param({"wp_id": 900, "tasks": [_task(i) for i in range(1, 102)]}, id="large-roster"),
])
@pytest.mark.asyncio
async def test_tasks_ready_requires_bounded_parent_and_roster(payload) -> None:
    use_case, context = _use_case(native_authority=AsyncMock(return_value=True))

    assert await use_case.handle(_handoff(payload)) == []
    _assert_batch_unstarted(context)


@pytest.mark.asyncio
async def test_tasks_ready_accepts_inclusive_child_and_batch_limits() -> None:
    use_case, context = _use_case()
    ids = [*range(1, 100), _MAX_CHILD_ID]
    event = _handoff({"wp_id": 100, "tasks": [_task(i) for i in ids]})

    assert await use_case.handle(event) == []
    assert [call.args[0].wp_id for call in context.task_processor.await_args_list] == ids
    context.uow.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_tasks_ready_filters_sanitizer_rejections() -> None:
    use_case, context = _use_case()
    event = _handoff({"wp_id": 100, "tasks": [_task(11, title="Add report |"), _task(12)]})

    assert await use_case.handle(event) == []
    context.task_processor.assert_awaited_once()
    assert context.task_processor.await_args.args[0].wp_id == 12
    context.uow.commit.assert_awaited_once()


@pytest.mark.parametrize("allowed", [True, False], ids=["authorized", "denied"])
@pytest.mark.asyncio
async def test_native_tasks_ready_checks_authority_with_exact_task_hash(allowed) -> None:
    use_case, context = _use_case(native_authority=AsyncMock(return_value=allowed))
    task = _task()
    event = _handoff({"wp_id": 100, "tasks": [task], "delivery_context": _NATIVE_CONTEXT})
    expected_hash = native_task_hash(task)

    assert await use_case.handle(event) == []
    context.native_authority.assert_awaited_once()
    assert context.native_authority.await_args.args[0].model_dump() == {
        "delivery_context": _NATIVE_CONTEXT,
        "parent_wp_id": 100,
        "dev_handoff_event_id": event.event_id,
        "child_wp_id": 11,
        "task_hash": expected_hash,
    }
    if allowed:
        context.task_processor.assert_awaited_once()
        assert context.task_processor.await_args.args[0].estimated_hours == 8
        assert context.task_processor.await_args.kwargs["native_task_hash"] == expected_hash
        context.uow.commit.assert_awaited_once()
    else:
        context.uow_factory.assert_not_called()
        context.task_processor.assert_not_awaited()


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
