import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.exc import IntegrityError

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
from shared.schemas.agent import RetryableEventError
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
    delivery_source=None,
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
        delivery_source=delivery_source,
        notifier=notifier,
        run_store=run_store,
        publish_staged_events=publish_staged,
        record_metrics=record_metrics,
        run_id_factory=run_id_factory,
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


@pytest.mark.parametrize("duration_json", ["NaN", "Infinity", "-Infinity", "-0.5", "1e309"])
@pytest.mark.parametrize("trigger_id", [None, "evt_qa_duration"])
@pytest.mark.asyncio
async def test_invalid_runner_duration_retries_without_persisting_or_emitting(
    duration_json, trigger_id,
) -> None:
    runner = AsyncMock()
    runner.run_json.side_effect = [
        {**_report(), "duration_seconds": json.loads(duration_json)},
        {**_report(), "duration_seconds": 0.25},
    ]
    use_case, context = _use_case(runner=runner)
    request = _request(agent_name="pjm-agent", trigger="event" if trigger_id else "api")

    with pytest.raises(RetryableEventError, match="invalid duration"):
        await use_case.run_acceptance(request, trigger_event_id=trigger_id)

    assert context.uow_factory.calls == 0
    context.report_store.save_execution_result.assert_not_awaited()
    context.publish_staged.assert_not_awaited()
    context.notifier.notify_all.assert_not_awaited()
    context.record_metrics.assert_not_called()
    assert context.uow.outbox.staged == []

    recovered = await use_case.run_acceptance(request, trigger_event_id=trigger_id)
    assert recovered.success and recovered.duration_seconds == 0.25
    assert context.runner.run_json.await_count == 2
    assert context.uow_factory.calls == 1
    context.report_store.save_execution_result.assert_awaited_once()
    saved = context.report_store.save_execution_result.await_args
    assert saved.args[1].duration_seconds == 0.25
    assert saved.kwargs["trigger_event_id"] == trigger_id
    context.uow.commit.assert_awaited_once()
    [event] = context.uow.outbox.staged
    assert event.event_type == EventTypes.QA_ACCEPTANCE_COMPLETED
    assert event.payload["duration_seconds"] == 0.25
    json.dumps(event.payload, allow_nan=False)
    context.publish_staged.assert_awaited_once()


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


@pytest.mark.parametrize(
    "error", [IntegrityError(None, None, Exception("duplicate")), OSError("commit response lost")]
)
@pytest.mark.asyncio
async def test_persist_failure_returns_committed_run_when_readable(error) -> None:
    run_store = AsyncMock()
    run_store.get_by_trigger_event_id = AsyncMock(
        side_effect=[None, _run_record(id="run_existing")]
    )
    report_store = AsyncMock()
    report_store.save_execution_result = AsyncMock(side_effect=error)
    use_case, context = _use_case(run_store=run_store, report_store=report_store)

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

@pytest.mark.parametrize(
    ("trigger_event_id", "readback"),
    [
        ("evt_no_concurrent_winner", None),
        ("evt_unavailable_store", OSError("private readback detail")),
        (None, None),
    ],
)
@pytest.mark.asyncio
async def test_integrity_failure_without_readable_winner_propagates(trigger_event_id, readback) -> None:
    error = IntegrityError(None, None, Exception("private database detail"))
    report_store = AsyncMock()
    report_store.save_execution_result.side_effect = error
    use_case, context = _use_case(report_store=report_store)
    context.run_store.get_by_trigger_event_id.side_effect = [None, readback]

    with pytest.raises(QAPersistenceError, match="QA run could not be persisted") as raised:
        await use_case.run_acceptance(_request(), trigger_event_id=trigger_event_id)

    assert raised.value.__cause__ is error
    context.uow.rollback.assert_awaited_once()
    context.uow.commit.assert_not_awaited()
    context.publish_staged.assert_not_awaited()
    context.notifier.notify_all.assert_not_awaited()


@pytest.mark.asyncio
async def test_initial_receipt_read_failure_requests_redelivery_before_source_reads() -> None:
    use_case, context = _use_case()
    context.run_store.get_by_trigger_event_id.side_effect = OSError("private database detail")

    with pytest.raises(QAPersistenceError, match="QA run receipt could not be read"):
        await use_case.run_acceptance(_request(), trigger_event_id="evt_read_before_work")

    context.runner.run_json.assert_not_awaited()
    context.runner.run_delivery_source.assert_not_awaited()
    context.report_store.save_execution_result.assert_not_awaited()
    context.publish_staged.assert_not_awaited()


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


def _real_source(server):
    from agents.qa_agent.adapters.gitlab_source import GitLabDeliverySource
    from shared.integrations.gitlab import GitLabClient

    return GitLabDeliverySource(GitLabClient(api_url=server.url, project_id="42", token="synthetic"))


@pytest.mark.asyncio
async def test_unsealable_verified_duration_preserves_unverified_error(gitlab_source_server):
    from agents.qa_agent.core.acceptance_runner import AcceptanceRunnerService

    fixture = gitlab_source_server
    real_runner = AcceptanceRunnerService()

    async def report_with_invalid_duration(source):
        report = await real_runner.run_delivery_source(source)
        assert report["summary"]["l0_gate"] == "PASS", report.get("error")
        report["duration_seconds"] = json.loads("Infinity")
        return report

    runner = AsyncMock()
    runner.run_delivery_source.side_effect = report_with_invalid_duration
    use_case, context = _use_case(runner=runner, delivery_source=_real_source(fixture))
    request = _request(
        agent_name="dev-agent", trigger="event", source_agent="dev-agent",
        gitlab_project_id=42, mr_iid=1, commit_sha=fixture.passing,
    )

    result = await use_case.run_acceptance(request, trigger_event_id="evt_invalid_verified_duration")

    assert not result.success and result.summary.l0_gate == "ERROR"
    assert result.duration_seconds == 0
    assert "source_evidence" not in result.raw_report
    context.uow.commit.assert_awaited_once()
    [event] = context.uow.outbox.staged
    assert event.payload["duration_seconds"] == 0
    assert "source_evidence" not in event.payload
    json.dumps(result.raw_report, allow_nan=False)
    json.dumps(event.payload, allow_nan=False)


@pytest.mark.asyncio
async def test_verified_gitlab_heads_run_exact_l0_and_replay(gitlab_source_server):
    from agents.qa_agent.core.acceptance_runner import AcceptanceRunnerService
    from shared.schemas.event_payloads import QAAcceptanceCompletedPayload, QAGateFailedPayload

    fixture = gitlab_source_server
    use_case, context = _use_case(runner=AcceptanceRunnerService(), delivery_source=_real_source(fixture))
    common = {"agent_name": "dev-agent", "trigger": "event", "source_agent": "dev-agent", "gitlab_project_id": 42}
    request = _request(**common, mr_iid=1, commit_sha=fixture.passing)

    passing = await use_case.run_acceptance(request, trigger_event_id="evt_passing")
    assert passing.summary.l0_gate == "PASS", passing.error
    assert passing.raw_report["source_changed_paths"] == [fixture.source_path]
    expected_paths = [
        fixture.source_path,
        "agents/dev_agent/helpers.py",
        "agents/dev_agent/helpers/parser.py",
        "agents/dev_agent/tests/__init__.py",
    ]
    assert passing.raw_report["checked_files"] == expected_paths
    assert [entry["path"] for entry in passing.raw_report["source_manifest"]] == expected_paths
    [event] = context.uow.outbox.staged
    bound = QAAcceptanceCompletedPayload.model_validate(event.payload)
    assert bound.commit_sha == fixture.passing
    assert bound.level == "l0"
    assert bound.source_evidence.files_checked == len(expected_paths)
    assert bound.source_evidence.runtime_target == "agents/dev_agent"
    assert bound.source_evidence.qa_trigger_event_id == "evt_passing"
    assert bound.source_evidence.model_dump() == passing.raw_report["source_evidence"]
    assert "source_manifest" not in event.payload
    assert len(bound.source_evidence.report_sha256) == 64
    [saved_request, _] = context.report_store.save_execution_result.await_args.args
    assert saved_request.commit_sha == fixture.passing
    assert saved_request.files_changed == [fixture.source_path]
    assert saved_request.level == "l0"

    failing = await use_case.run_acceptance(
        _request(**common, mr_iid=2, commit_sha=fixture.failing),
        trigger_event_id="evt_failing",
    )
    assert failing.summary.l0_gate == "FAIL"
    assert failing.raw_report["source_evidence"]["manifest_sha256"] != passing.raw_report["source_evidence"]["manifest_sha256"]
    assert [f.file for f in failing.findings if f.is_blocking] == [fixture.source_path]
    failed = QAGateFailedPayload.model_validate(context.uow.outbox.staged[-1].payload)
    assert failed.source_evidence.head_sha == fixture.failing
    assert any(query.get("ref") == [fixture.base] for _, query in fixture.requests)
    assert any(query.get("ref") == [fixture.passing] for _, query in fixture.requests)
    assert any(query.get("ref") == [fixture.failing] for _, query in fixture.requests)

    stored = _run_record(
        gitlab_project_id=42, mr_iid=1, commit_sha=fixture.passing,
        raw_report=passing.raw_report, files_changed=[fixture.source_path],
    )
    context.run_store.get_by_trigger_event_id.return_value = stored
    previous_http_reads = len(fixture.requests)
    replay = await use_case.run_acceptance(request, trigger_event_id="evt_passing")
    assert replay.summary.l0_gate == "PASS"
    assert len(fixture.requests) == previous_http_reads
    assert context.publish_staged.await_count == 2

    replay_mismatch = await use_case.run_acceptance(
        request.model_copy(update={"commit_sha": fixture.failing}), trigger_event_id="evt_passing"
    )
    assert replay_mismatch.summary.l0_gate == "ERROR"
    stored.raw_report = {**stored.raw_report, "source_manifest": []}
    tampered = await use_case.run_acceptance(request, trigger_event_id="evt_passing")
    assert tampered.summary.l0_gate == "ERROR"
    assert len(fixture.requests) == previous_http_reads


@pytest.mark.parametrize(
    ("case", "retryable"),
    [
        ("missing-refs", True),
        ("missing-base", True),
        ("missing-head", True),
        ("missing-diff-head", True),
        ("late-unavailable", True),
        ("connection-closed", True),
        ("http-408", True),
        ("http-429", True),
        ("http-503", True),
        ("malformed-refs", False),
        ("malformed-base", False),
        ("head-mismatch-missing-base", False),
        ("mismatch-missing-base", False),
        ("fork-missing-base", False),
        ("closed-missing-base", False),
        ("late-mismatch", False),
        ("http-403", False),
        ("outside", False),
        ("mismatch", False),
        ("head-mismatch", False),
        ("fork", False),
        ("incomplete", False),
        ("redirect", False),
        ("unknown", False),
        ("advisory", False),
        ("dev-without-sha", False),
        ("unconfigured-project", False),
        ("no-trigger", False),
    ],
)
@pytest.mark.asyncio
async def test_delivery_scope_errors_have_no_verified_terminal_receipt(
    gitlab_source_server, case, retryable,
):
    from shared.schemas.event_payloads import QAAcceptanceCompletedPayload

    fixture = gitlab_source_server
    fixture.fault["kind"] = case
    use_case, context = _use_case(delivery_source=_real_source(fixture))
    request = _request(
        agent_name="missing-runtime" if case == "unknown" else "dev-agent",
        trigger="event", source_agent="dev-agent",
        gitlab_project_id=43 if case == "unconfigured-project" else 42,
        mr_iid=3 if case == "outside" else 1,
        commit_sha={
            "outside": fixture.outside,
            "mismatch": fixture.failing,
            "mismatch-missing-base": fixture.failing,
            "dev-without-sha": None,
        }.get(case, fixture.passing),
        level="l1" if case == "advisory" else "all",
    )
    result = await use_case.run_acceptance(
        request, trigger_event_id=None if case == "no-trigger" else "evt_scope"
    )

    assert result.summary.l0_gate == "ERROR"
    assert "source_evidence" not in result.raw_report
    assert result.raw_report.get("source_retryable", False) is retryable
    [event] = context.uow.outbox.staged
    payload = QAAcceptanceCompletedPayload.model_validate(event.payload)
    assert {"commit_sha", "mr_iid", "gitlab_project_id"}.isdisjoint(event.payload)
    assert payload.source_evidence is None
    assert payload.source_retryable is retryable
    assert payload.qa_trigger_event_id == ("evt_scope" if retryable else None)
    assert all(path != "/outside" for path, _ in fixture.requests)
    context.runner.run_delivery_source.assert_not_awaited()


@pytest.mark.parametrize("trigger", ["manual", "event"])
@pytest.mark.asyncio
async def test_inspection_verifies_head_without_dev_binding(gitlab_source_server, trigger):
    from agents.qa_agent.core.acceptance_runner import AcceptanceRunnerService

    fixture = gitlab_source_server
    use_case, context = _use_case(runner=AcceptanceRunnerService(), delivery_source=_real_source(fixture))

    result = await use_case.run_acceptance(
        _request(
            agent_name="dev-agent", trigger=trigger, mr_iid=1, gitlab_project_id=42,
            source_agent="ci" if trigger == "event" else None, requested_by="dev-agent",
        ),
        trigger_event_id="evt_ci" if trigger == "event" else None,
    )

    assert result.summary.l0_gate == "PASS", result.error
    evidence = result.raw_report["source_evidence"]
    assert evidence["head_sha"] == fixture.passing
    assert evidence["qa_trigger_event_id"] is None
    [event] = context.uow.outbox.staged
    assert {"commit_sha", "mr_iid", "gitlab_project_id"}.isdisjoint(event.payload)
    assert event.payload["source_evidence"]["mr_iid"] == 1


@pytest.mark.asyncio
async def test_delivery_receipt_requires_only_known_static_checks(gitlab_source_server):
    fixture = gitlab_source_server
    use_case, context = _use_case(delivery_source=_real_source(fixture))
    context.runner.run_delivery_source.return_value = {
        **_report(),
        "checked_files": [fixture.source_path, "agents/dev_agent/tests/__init__.py"],
        "results": [{"level": "L0", "check": "unknown", "status": "PASS"}],
    }

    result = await use_case.run_acceptance(
        _request(agent_name="dev-agent", trigger="manual", mr_iid=1, gitlab_project_id=42)
    )

    assert result.summary.l0_gate == "ERROR"
    assert "static runner" in result.error
    assert "source_evidence" not in result.raw_report
    assert "source_retryable" not in result.raw_report
