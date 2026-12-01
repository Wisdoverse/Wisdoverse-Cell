from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from agents.qa_agent.core.acceptance_execution_use_cases import (
    QAAcceptanceExecutionUseCase,
    QAPersistenceError,
    build_acceptance_events,
    derive_severity,
)
from agents.qa_agent.models.schemas import (
    AcceptanceExecutionResult,
    AcceptanceSummary,
    QARunRequest,
)
from shared.core.identifiers import AcceptanceRunId
from shared.core.qa_acceptance import is_qa_acceptance_passed
from shared.schemas.event import EventTypes


class _FakeAcceptanceOutbox:
    def __init__(self):
        self.staged: list = []

    async def stage(self, event):
        self.staged.append(event)


class _FakeAcceptanceUnitOfWork:
    def __init__(self, report_store):
        self.reports = report_store
        self.outbox = _FakeAcceptanceOutbox()
        self.completed = False
        self.commit = AsyncMock(side_effect=self._commit)
        self.rollback = AsyncMock(side_effect=self._rollback)

    async def _commit(self):
        self.completed = True

    async def _rollback(self):
        self.completed = True


class _FakeAcceptanceUnitOfWorkContext:
    def __init__(self, uow):
        self.uow = uow

    async def __aenter__(self):
        return self.uow

    async def __aexit__(self, exc_type, exc, tb):
        if not self.uow.completed:
            await self.uow.rollback()
        return False


class _FakeAcceptanceUnitOfWorkFactory:
    def __init__(self, report_store):
        self.uow = _FakeAcceptanceUnitOfWork(report_store)
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return _FakeAcceptanceUnitOfWorkContext(self.uow)


def _report(l0_gate: str = "PASS") -> dict:
    return {
        "summary": {
            "l0_gate": l0_gate,
            "l1_check": "WARN" if l0_gate == "FAIL" else "PASS",
            "l2_report": "INFO",
            "total_checks": 2,
            "l0_failures": 1 if l0_gate == "FAIL" else 0,
            "l1_warnings": 1 if l0_gate == "FAIL" else 0,
        },
        "results": [
            {
                "level": "L0",
                "category": "security",
                "check": "secrets",
                "status": "FAIL",
            }
        ]
        if l0_gate == "FAIL"
        else [],
        "duration_seconds": 3.0,
        "target": "agents/dev_agent",
        "markdown": "## Acceptance Report",
        "exit_code": 1 if l0_gate == "FAIL" else 0,
    }


def _request(**overrides) -> QARunRequest:
    defaults = {
        "agent_name": "dev_agent",
        "trigger": "api",
        "requested_by": "tester",
    }
    defaults.update(overrides)
    return QARunRequest(**defaults)


def _run_record(**overrides):
    defaults = {
        "id": "run_1",
        "agent_name": "dev_agent",
        "commit_sha": None,
        "mr_iid": None,
        "gitlab_project_id": None,
        "branch": None,
        "trigger": "api",
        "level": "all",
        "files_changed": [],
        "l0_status": "PASS",
        "l1_status": "PASS",
        "l2_status": "INFO",
        "total_checks": 2,
        "l0_failure_count": 0,
        "l1_warning_count": 0,
        "duration_seconds": 3.0,
        "runner_exit_code": 0,
        "raw_report": {"results": []},
        "report_markdown": None,
        "notification_summary": {"eventbus": {"sent": True}},
        "created_at": None,
        "completed_at": None,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _use_case(
    *,
    runner=None,
    notifier=None,
    run_store=None,
    report_store=None,
    publish_staged=None,
    record_metrics=None,
    run_id_factory=None,
    duplicate_error_types: tuple[type[BaseException], ...] = (),
) -> tuple[QAAcceptanceExecutionUseCase, SimpleNamespace]:
    if runner is None:
        runner = AsyncMock()
        runner.run_json = AsyncMock(return_value=_report())
    if notifier is None:
        notifier = AsyncMock()
        notifier.notify_all = AsyncMock(return_value={"eventbus": {"sent": True}})
    if run_store is None:
        run_store = AsyncMock()
        run_store.get_by_trigger_event_id = AsyncMock(return_value=None)
        run_store.update_notification_summary = AsyncMock(return_value=True)
    if report_store is None:
        report_store = AsyncMock()

        def _save_result(*args, **kwargs):
            return _run_record(id=kwargs["run_id"])

        report_store.save_execution_result = AsyncMock(side_effect=_save_result)
    uow_factory = _FakeAcceptanceUnitOfWorkFactory(report_store)
    if publish_staged is None:
        publish_staged = AsyncMock(
            return_value={"sent": True, "published": 1, "failed": 0}
        )
    if record_metrics is None:
        record_metrics = MagicMock()
    if run_id_factory is None:

        def _fixed_run_id() -> AcceptanceRunId:
            return AcceptanceRunId("run_1")

        run_id_factory = _fixed_run_id

    context = SimpleNamespace(
        runner=runner,
        notifier=notifier,
        run_store=run_store,
        report_store=report_store,
        uow_factory=uow_factory,
        uow=uow_factory.uow,
        publish_staged=publish_staged,
        record_metrics=record_metrics,
    )
    use_case = QAAcceptanceExecutionUseCase(
        uow_factory=uow_factory,
        runner=runner,
        notifier=notifier,
        run_store=run_store,
        publish_staged_events=publish_staged,
        record_metrics=record_metrics,
        run_id_factory=run_id_factory,
        duplicate_persist_error_types=duplicate_error_types,
    )
    return use_case, context


@pytest.mark.asyncio
async def test_run_acceptance_persists_stages_publishes_and_notifies() -> None:
    runner = AsyncMock()
    runner.run_json = AsyncMock(return_value=_report("FAIL"))
    use_case, context = _use_case(runner=runner)

    result = await use_case.run_acceptance(
        _request(diff_ref="HEAD~1"),
        trace_id="trace-qa",
        trigger_event_id="evt_qa",
    )

    assert result.run_id == "run_1"
    assert result.summary.l0_gate == "FAIL"
    assert result.report_markdown == result.raw_report["markdown"]
    runner.run_json.assert_awaited_once_with("dev_agent", level="all", diff_ref="HEAD~1")
    context.run_store.get_by_trigger_event_id.assert_awaited_once_with("evt_qa")
    context.report_store.save_execution_result.assert_awaited_once()
    save_kwargs = context.report_store.save_execution_result.await_args.kwargs
    assert save_kwargs["run_id"] == AcceptanceRunId("run_1")
    assert save_kwargs["completed_at"] is not None
    context.uow.commit.assert_awaited_once()
    context.uow.rollback.assert_not_awaited()
    staged_events = context.uow.outbox.staged
    assert [event.event_type for event in staged_events] == [
        EventTypes.QA_ACCEPTANCE_COMPLETED,
        EventTypes.QA_GATE_FAILED,
    ]
    assert staged_events[0].payload["target"] == "agents/dev_agent"
    assert staged_events[0].payload["report_markdown"] == result.report_markdown
    context.publish_staged.assert_awaited_once_with(staged_events, run_id="run_1")
    context.notifier.notify_all.assert_awaited_once()
    assert context.notifier.notify_all.await_args.kwargs["eventbus_summary"] == {
        "sent": True,
        "published": 1,
        "failed": 0,
    }
    context.run_store.update_notification_summary.assert_awaited_once()
    context.record_metrics.assert_called_once()


@pytest.mark.parametrize(
    "metadata",
    [
        {},
        {"mr_iid": 12, "gitlab_project_id": 34},
        {"mr_iid": 12, "gitlab_project_id": 34, "commit_sha": "a" * 40, "diff_ref": "HEAD"},
        {"commit_sha": "b" * 40},
        {"files_changed": ["shared/capabilities/sync/__init__.py"]},
    ],
)
@pytest.mark.asyncio
async def test_unverified_delivery_reports_nonpassing_completion_for_dev(metadata) -> None:
    use_case, context = _use_case()

    result = await use_case.run_acceptance(
        _request(agent_name="dev-agent", trigger="event", source_agent="dev-agent", **metadata),
        trigger_event_id="evt_dev_qa",
    )

    context.runner.run_json.assert_not_awaited()
    assert result.success is False
    assert result.summary.l0_gate == "ERROR"
    assert "immutable source" in result.error
    assert result.error in result.report_markdown
    [event] = context.uow.outbox.staged
    assert event.event_type == EventTypes.QA_ACCEPTANCE_COMPLETED
    assert not is_qa_acceptance_passed(event.payload["summary"])
    assert event.payload["findings"][0]["check"] == "source_binding"
    assert {"commit_sha", "mr_iid", "gitlab_project_id"}.isdisjoint(event.payload)
    saved_request = context.report_store.save_execution_result.await_args.args[0]
    assert saved_request.model_dump(include=set(metadata)) == metadata
    assert event.payload["report_markdown"] == result.report_markdown
    assert context.notifier.notify_all.await_args.kwargs["report_markdown"] is None


@pytest.mark.asyncio
async def test_replayed_event_returns_existing_run_without_side_effects() -> None:
    run_store = AsyncMock()
    run_store.get_by_trigger_event_id = AsyncMock(return_value=_run_record())
    use_case, context = _use_case(run_store=run_store)

    result = await use_case.run_acceptance(
        _request(),
        trigger_event_id="evt_replayed",
    )

    assert result.run_id == "run_1"
    assert context.uow_factory.calls == 0
    context.runner.run_json.assert_not_awaited()
    context.report_store.save_execution_result.assert_not_awaited()
    context.notifier.notify_all.assert_not_awaited()


@pytest.mark.parametrize("verdict", ["PASS", "FAIL"])
@pytest.mark.parametrize(
    ("record_mr", "request_fields"),
    [
        (None, {"mr_iid": 12}),
        (12, {}),
        (None, {"trigger": "event", "source_agent": "dev-agent"}),
    ],
)
@pytest.mark.asyncio
async def test_replayed_unbound_historical_verdict_cannot_decide_delivery(
    verdict, record_mr, request_fields,
) -> None:
    historical = _run_record(mr_iid=record_mr, l0_status=verdict)
    run_store = AsyncMock()
    run_store.get_by_trigger_event_id = AsyncMock(return_value=historical)
    use_case, context = _use_case(run_store=run_store)
    request = _request(**request_fields)

    result = await use_case.run_acceptance(request, trigger_event_id="evt_old_delivery")

    assert result.run_id == historical.id
    assert not result.success
    assert result.summary.l0_gate == "ERROR"
    assert result.raw_report["target"] == ""
    assert "immutable source" in result.report_markdown
    assert historical.l0_status == verdict
    context.runner.run_json.assert_not_awaited()
    context.report_store.save_execution_result.assert_not_awaited()
    context.publish_staged.assert_not_awaited()
    context.notifier.notify_all.assert_not_awaited()


@pytest.mark.asyncio
async def test_duplicate_persist_race_returns_existing_run() -> None:
    class DuplicatePersistError(Exception):
        pass

    run_store = AsyncMock()
    run_store.get_by_trigger_event_id = AsyncMock(
        side_effect=[None, _run_record(id="run_existing")]
    )
    report_store = AsyncMock()
    report_store.save_execution_result = AsyncMock(
        side_effect=DuplicatePersistError("duplicate")
    )
    use_case, context = _use_case(
        run_store=run_store,
        report_store=report_store,
        duplicate_error_types=(DuplicatePersistError,),
    )

    result = await use_case.run_acceptance(
        _request(),
        trigger_event_id="evt_race",
    )

    assert result.run_id == "run_existing"
    assert run_store.get_by_trigger_event_id.await_count == 2
    context.uow.commit.assert_not_awaited()
    context.uow.rollback.assert_awaited_once()
    context.notifier.notify_all.assert_not_awaited()
    context.publish_staged.assert_not_awaited()



@pytest.mark.parametrize("trigger_event_id", ["evt_no_concurrent_winner", None])
@pytest.mark.asyncio
async def test_integrity_failure_without_existing_run_propagates(trigger_event_id) -> None:
    class DuplicatePersistError(Exception):
        pass

    error = DuplicatePersistError("private database detail")
    report_store = AsyncMock()
    report_store.save_execution_result.side_effect = error
    use_case, context = _use_case(
        report_store=report_store,
        duplicate_error_types=(DuplicatePersistError,),
    )

    with pytest.raises(QAPersistenceError, match="QA run could not be persisted") as raised:
        await use_case.run_acceptance(_request(), trigger_event_id=trigger_event_id)

    assert raised.value.__cause__ is error
    context.uow.rollback.assert_awaited_once()
    context.uow.commit.assert_not_awaited()
    context.publish_staged.assert_not_awaited()
    context.notifier.notify_all.assert_not_awaited()


def test_build_acceptance_events_adds_gate_failed_for_l0_failures() -> None:
    report = _report("FAIL")
    result = AcceptanceExecutionResult(
        success=False,
        exit_code=1,
        summary=AcceptanceSummary(
            l0_gate="FAIL",
            l1_check="WARN",
            l2_report="INFO",
            total_checks=2,
            l0_failures=1,
            l1_warnings=1,
        ),
        duration_seconds=3.0,
    )

    events = build_acceptance_events(
        run_id="run_1",
        request=_request(mr_iid=12, gitlab_project_id=34),
        result=result,
        summary=report["summary"],
        findings=report["results"],
        report_markdown="## Report",
        trace_id="trace-qa",
    )

    assert [event.event_type for event in events] == [
        EventTypes.QA_ACCEPTANCE_COMPLETED,
        EventTypes.QA_GATE_FAILED,
    ]
    assert events[0].metadata.trace_id == "trace-qa"
    assert all(
        {"commit_sha", "mr_iid", "gitlab_project_id"}.isdisjoint(event.payload)
        for event in events
    )
    assert events[1].payload["blocking_findings"] == report["results"]


def test_derive_severity_maps_runner_findings() -> None:
    assert derive_severity({"level": "L0", "status": "FAIL"}) == "critical"
    assert derive_severity({"level": "L1", "status": "WARN"}) == "medium"
    assert derive_severity({"level": "L2", "status": "INFO"}) == "info"
    assert derive_severity({"level": "L0", "status": "PASS"}) == "low"
