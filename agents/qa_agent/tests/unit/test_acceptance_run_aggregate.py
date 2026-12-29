"""Tests for the QA AcceptanceRun aggregate."""

from collections import UserDict
from contextlib import nullcontext
from copy import deepcopy
from datetime import UTC, datetime
from itertools import product

import pytest

from agents.qa_agent.core.domain.acceptance_run import (
    AcceptanceRun,
    AcceptanceRunCompleted,
    AcceptanceRunStatus,
    InvalidAcceptanceRunError,
)
from agents.qa_agent.core.domain.acceptance_verdict import InvalidAcceptanceVerdictError
from agents.qa_agent.core.domain.acceptance_vocabulary import (
    GATE_FAIL,
    GATE_PASS,
    L1_PASS,
    L1_WARN,
    L2_INFO,
)
from shared.core.identifiers import AcceptanceRunId


def _summary(*, failing: bool = False) -> dict:
    return {
        "l0_gate": GATE_FAIL if failing else GATE_PASS,
        "l1_check": L1_WARN if failing else L1_PASS,
        "l2_report": L2_INFO,
        "total_checks": 2,
        "l0_failures": 1 if failing else 0,
        "l1_warnings": 1 if failing else 0,
    }


def _findings() -> list[dict]:
    return [
        {
            "level": "L0",
            "category": "security",
            "check": "secrets",
            "status": "FAIL",
        },
        {
            "level": "L1",
            "category": "style",
            "check": "lint",
            "status": "WARN",
        },
    ]


def test_acceptance_run_completion_raises_domain_event() -> None:
    completed_at = datetime(2026, 5, 23, tzinfo=UTC)

    run = AcceptanceRun.request(
        run_id=AcceptanceRunId("qarun_test"),
        agent_name="dev_agent",
        commit_sha="abc123",
        mr_iid=12,
        gitlab_project_id=34,
        trigger="api",
        level="all",
        target="shared/capabilities/sync",
        requested_at=completed_at,
    )
    assert run.status is AcceptanceRunStatus.REQUESTED

    run.start(started_at=completed_at)
    assert run.status is AcceptanceRunStatus.RUNNING

    run.record_completion(
        summary=_summary(failing=True),
        findings=_findings(),
        duration_seconds=3.0,
        report_markdown="## Report",
        completed_at=completed_at,
    )

    assert run.status is AcceptanceRunStatus.COMPLETED
    assert run.is_blocking is True
    events = run.pull_events()
    assert len(events) == 1
    event = events[0]
    assert isinstance(event, AcceptanceRunCompleted)
    assert event.run_id == AcceptanceRunId("qarun_test")
    assert event.target == "shared/capabilities/sync"
    assert event.verdict.is_blocking is True
    assert event.blocking_findings == [_findings()[0]]
    assert event.completed_at == completed_at
    assert run.pull_events() == []


def test_acceptance_run_completion_factory_uses_lifecycle() -> None:
    completed_at = datetime(2026, 5, 23, tzinfo=UTC)

    run = AcceptanceRun.complete(
        run_id=AcceptanceRunId("qarun_factory"),
        agent_name="dev_agent",
        commit_sha=None,
        mr_iid=None,
        gitlab_project_id=None,
        trigger="api",
        level="all",
        summary=_summary(),
        findings=[],
        duration_seconds=1.0,
        report_markdown=None,
        completed_at=completed_at,
    )

    assert run.status is AcceptanceRunStatus.COMPLETED
    assert run.requested_at == completed_at
    assert run.started_at == completed_at
    assert run.completed_at == completed_at
    assert isinstance(run.pull_events()[0], AcceptanceRunCompleted)


def test_acceptance_run_rejects_invalid_transitions() -> None:
    run = AcceptanceRun.request(
        run_id=AcceptanceRunId("qarun_transitions"),
        agent_name="dev_agent",
        commit_sha=None,
        mr_iid=None,
        gitlab_project_id=None,
        trigger="api",
        level="all",
    )

    with pytest.raises(InvalidAcceptanceRunError):
        run.record_completion(
            summary=_summary(),
            findings=[],
            duration_seconds=1.0,
            report_markdown=None,
        )

    run.start()
    run.record_completion(
        summary=_summary(),
        findings=[],
        duration_seconds=1.0,
        report_markdown=None,
    )
    with pytest.raises(InvalidAcceptanceRunError):
        run.start()


def test_acceptance_run_completion_rejects_invalid_counts() -> None:
    summary = _summary(failing=True)
    summary["total_checks"] = 1

    with pytest.raises(InvalidAcceptanceRunError):
        AcceptanceRun.complete(
            run_id=AcceptanceRunId("qarun_invalid"),
            agent_name="dev_agent",
            commit_sha=None,
            mr_iid=None,
            gitlab_project_id=None,
            trigger="api",
            level="all",
            summary=summary,
            findings=_findings(),
            duration_seconds=3.0,
            report_markdown=None,
        )


def test_acceptance_run_completion_rejects_missing_identity() -> None:
    with pytest.raises(InvalidAcceptanceRunError):
        AcceptanceRun.complete(
            run_id=AcceptanceRunId(""),
            agent_name="dev_agent",
            commit_sha=None,
            mr_iid=None,
            gitlab_project_id=None,
            trigger="api",
            level="all",
            summary=_summary(),
            findings=[],
            duration_seconds=0.1,
            report_markdown=None,
        )


_INVALID_DURATIONS = {
    "negative_duration": -0.5,
    "nan_duration": float("nan"),
    "positive_infinity_duration": float("inf"),
    "negative_infinity_duration": float("-inf"),
}


@pytest.mark.parametrize("invalid", _INVALID_DURATIONS.values())
@pytest.mark.parametrize("valid", [0.0, 0.125])
def test_invalid_duration_keeps_run_and_events_unchanged_until_retry(invalid, valid) -> None:
    run = AcceptanceRun.request(
        run_id=AcceptanceRunId("qarun_duration"), agent_name="qa_agent",
        commit_sha=None, mr_iid=None, gitlab_project_id=None, trigger="api", level="l0",
    )
    completion = {
        "summary": _summary(),
        "findings": [],
        "report_markdown": None,
        "completed_at": datetime(2026, 5, 23, tzinfo=UTC),
    }

    with pytest.raises(InvalidAcceptanceRunError, match="only running runs can complete"):
        run.record_completion(duration_seconds=invalid, **completion)
    run.start()
    before = vars(run).copy()
    with pytest.raises(InvalidAcceptanceRunError, match="duration_seconds"):
        run.record_completion(duration_seconds=invalid, **completion)
    with pytest.raises(InvalidAcceptanceRunError, match="duration_seconds"):
        run.record_completion(
            **{**completion, "summary": {**_summary(), "total_checks": -1}},
            duration_seconds=invalid,
        )
    assert run.status is AcceptanceRunStatus.RUNNING
    assert vars(run) == before
    assert run.pull_events() == []

    run.record_completion(duration_seconds=valid, **completion)
    with pytest.raises(InvalidAcceptanceRunError, match="only running runs can complete"):
        run.record_completion(duration_seconds=invalid, **completion)
    [event] = run.pull_events()
    assert run.status is AcceptanceRunStatus.COMPLETED
    assert run.duration_seconds == event.duration_seconds == valid
    assert event.run_id == run.run_id
    assert event.summary == completion["summary"]
    assert event.completed_at == run.completed_at == completion["completed_at"]
    assert run.pull_events() == []


class EventCopyError(ValueError):
    pass


class UnreadableMapping(UserDict):
    def __getitem__(self, key):
        raise EventCopyError("unreadable event field")


@pytest.mark.parametrize("field", ["findings", "source_evidence"])
def test_failed_event_copy_leaves_qa_completion_retryable_519(field: str) -> None:
    run = AcceptanceRun.request(
        run_id=AcceptanceRunId("qarun_copy"), agent_name="qa_agent",
        commit_sha=None, mr_iid=None, gitlab_project_id=None, trigger="api", level="l0",
    )
    run.start()
    before = vars(run).copy()
    inputs = dict(summary=_summary(), findings=[], duration_seconds=1.0, report_markdown=None)
    unreadable = UnreadableMapping(value=1)
    with pytest.raises(EventCopyError):
        run.record_completion(**{**inputs, field: [unreadable] if field == "findings" else unreadable})
    assert vars(run) == before
    assert run.pull_events() == []

    run.record_completion(**inputs)
    assert run.status is AcceptanceRunStatus.COMPLETED
    assert len(run.pull_events()) == 1


@pytest.mark.parametrize(
    "history",
    product(
        ("start", "finish", *_INVALID_DURATIONS, "verdict", "findings", "source_evidence"),
        repeat=3,
    ),
)
def test_run_history_preserves_state_and_events_on_rejection(history: tuple[str, ...]) -> None:
    run = AcceptanceRun.request(
        run_id=AcceptanceRunId("qarun_history"), agent_name="qa_agent",
        commit_sha=None, mr_iid=None, gitlab_project_id=None, trigger="api", level="l0",
    )
    requested, running, completed = (
        AcceptanceRunStatus.REQUESTED, AcceptanceRunStatus.RUNNING, AcceptanceRunStatus.COMPLETED,
    )
    transitions = {(requested, "start"): running, (running, "finish"): completed}
    errors = {
        **dict.fromkeys(_INVALID_DURATIONS, (InvalidAcceptanceRunError, "duration_seconds")),
        "verdict": (InvalidAcceptanceVerdictError, "unknown l0_gate"),
        "findings": (EventCopyError, "unreadable event field"),
        "source_evidence": (EventCopyError, "unreadable event field"),
    }
    expected = requested
    for action in history:
        before = deepcopy(vars(run))
        target = transitions.get((expected, action))
        error = (InvalidAcceptanceRunError, "only")
        if expected is running and action in errors:
            error = errors[action]
        with pytest.raises(error[0], match=error[1]) if target is None else nullcontext():
            if action == "start":
                run.start()
            else:
                run.record_completion(
                    summary={"l0_gate": "unknown"} if action == "verdict" else _summary(),
                    duration_seconds=_INVALID_DURATIONS.get(action, 0.125),
                    source_evidence=(
                        UnreadableMapping(source="test") if action == "source_evidence" else None
                    ),
                    report_markdown="report",
                    findings=[UnreadableMapping(value=1)] if action == "findings" else [],
                )
        if target is None:
            assert vars(run) == before
        else:
            expected = target
        assert run.status is expected

    events = run.pull_events()
    assert len(events) == int(expected is completed)
    if events:
        event, = events
        assert event.run_id == run.run_id
        assert event.summary == _summary()
        assert event.duration_seconds == run.duration_seconds == 0.125
        assert event.report_markdown == run.report_markdown == "report"
        assert event.completed_at == run.completed_at
    assert run.pull_events() == []
