from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from agents.dev_agent.core.config import DevCoreConfig
from agents.dev_agent.core.domain.lifecycle.task_lifecycle import COMPLETED, FAILED, PLANNING
from agents.dev_agent.core.domain.qa_handoff import read_mr_head
from agents.dev_agent.core.result_collector import ResultCollector
from agents.dev_agent.models.schemas import VALID_TRANSITIONS
from shared.control_plane.agent_catalog import LEGACY_RUNTIME_MODULE_ID_ALIASES
from shared.schemas.event import EventTypes


def test_executing_to_security_scanning():
    assert "security_scanning" in VALID_TRANSITIONS["executing"]


def test_security_scanning_to_mr_creating():
    assert "mr_creating" in VALID_TRANSITIONS["security_scanning"]


def test_mr_created_to_qa_triggered():
    assert "qa_triggered" in VALID_TRANSITIONS["mr_created"]


def test_reviewing_to_completed():
    assert "completed" in VALID_TRANSITIONS["reviewing"]


def test_reviewing_to_failed():
    assert "failed" in VALID_TRANSITIONS["reviewing"]


def test_failed_can_retry():
    assert "planning" in VALID_TRANSITIONS["failed"]


def test_completed_is_terminal():
    assert VALID_TRANSITIONS["completed"] == set()


@pytest.mark.parametrize("separator", ["-", "_", " "])
@pytest.mark.parametrize(
    ("name", "canonical_id"),
    [(name, name) for name in (
        "chat-agent", "pjm-agent", "sync-module", "analysis-module", "requirement-manager",
        "evolution-module", "qa-agent", "dev-agent",
    )] + list(LEGACY_RUNTIME_MODULE_ID_ALIASES.items()),
)
def test_infer_agent_name_recognizes_supported_runtime_ids(name, canonical_id, separator):
    collector = ResultCollector(AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock())
    task = SimpleNamespace(task_title=f"Improve {name.replace('-', separator).upper()} delivery")
    assert collector._infer_agent_name(task) == canonical_id


@pytest.mark.parametrize(
    ("title", "canonical_id"),
    [
        ("Dev Agent and chat-agent", "chat-agent"),
        ("dev-agent and sync-agent", "dev-agent"),
        ("sync-agent and QA Agent", "qa-agent"),
        ("Unspecified runtime", "dev-agent"),
    ],
)
def test_infer_agent_name_preserves_runtime_priority(title, canonical_id):
    collector = ResultCollector(AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock())
    assert collector._infer_agent_name(SimpleNamespace(task_title=title)) == canonical_id


@pytest.mark.parametrize(
    "invalid_identity",
    [
        {"source_project_id": 81},
        {"target_project_id": 81},
        {"project_id": 81},
        {"iid": 8},
        {"state": "merged"},
        {"source_branch": "dev/wp-124"},
        {"target_branch": "release"},
        {"sha": "deadbeef"},
        {"diff_refs": {"head_sha": "b" * 40}},
    ],
)
def test_mr_head_rejects_wrong_project_branch_state_or_sha(invalid_identity):
    mr = {
        "iid": 7,
        "source_project_id": 42,
        "target_project_id": 42,
        "source_branch": "dev/wp-123",
        "target_branch": "main",
        "state": "opened",
        "sha": "a" * 40,
        **invalid_identity,
    }
    assert read_mr_head(mr, project_id=42, mr_iid=7, source_branch="dev/wp-123") == (
        None, "gitlab_mr_invalid",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("head_ready", [True, False])
async def test_completion_binds_only_verified_head_and_preserves_trace(head_ready):
    task = SimpleNamespace(
        id="dev-1",
        wp_id=123,
        task_title="qa-agent task",
        risk_level="MEDIUM",
        workflow_id="workflow-123",
    )
    repo = AsyncMock()
    repo.update_status = AsyncMock(return_value=True)
    repo.get_by_id.return_value = SimpleNamespace(
        **vars(task), gitlab_project_id=42, mr_iid=7, status="mr_created", qa_handoff=None,
    )
    log_repo = AsyncMock()
    log_repo.get_trace_id.return_value = "trace-from-pjm"
    gitlab = AsyncMock()
    gitlab.check_existing_mr.return_value = None
    gitlab.create_mr.return_value = {"iid": 7, "web_url": "https://mr/7"}
    gitlab.get_merge_request.return_value = {
        "iid": 7,
        "source_project_id": 42,
        "target_project_id": 42,
        "source_branch": "dev/wp-123",
        "target_branch": "main",
        "state": "opened",
        "sha": "a" * 40 if head_ready else None,
    }
    scanner = AsyncMock()
    scanner.scan.return_value = MagicMock(passed=True, issues=[])
    collector = ResultCollector(
        repo=repo,
        log_repo=log_repo,
        gitlab=gitlab,
        notifier=AsyncMock(),
        security_scanner=scanner,
        config=DevCoreConfig.from_values(gitlab_project_id=42),
    )

    events = await collector.handle_completion(task, {"status": "completed"})

    by_type = {event.event_type: event for event in events}
    assert by_type[EventTypes.DEV_MR_CREATED].metadata.trace_id == "trace-from-pjm"
    gitlab.get_merge_request.assert_awaited_once_with(7)
    if head_ready:
        requested = by_type[EventTypes.QA_RUN_REQUESTED]
        assert requested.payload["agent_name"] == "qa-agent"
        assert requested.payload["gitlab_project_id"] == 42
        assert requested.payload["commit_sha"] == "a" * 40
        assert requested.metadata.trace_id == "trace-from-pjm"
        handoff = repo.save_qa_handoff.await_args.args[1]
        assert handoff["qa_trigger_event_id"] == requested.event_id
        assert handoff["runtime_target"] == "agents/qa_agent"
        assert handoff["forge_source_provenance"] == "unverified"
    else:
        assert EventTypes.QA_RUN_REQUESTED not in by_type
        repo.save_qa_handoff.assert_not_awaited()
        assert repo.update_status.await_args.args[1] == "mr_created"


@pytest.mark.asyncio
async def test_qa_result_recover_trace_for_completed_and_failed_events():
    log_repo = AsyncMock()
    log_repo.get_trace_id = AsyncMock(return_value="trace-from-pjm")
    notifier = AsyncMock()
    repo = AsyncMock()
    repo.update_status = AsyncMock(return_value=True)
    collector = ResultCollector(
        repo=repo,
        log_repo=log_repo,
        gitlab=AsyncMock(),
        notifier=notifier,
    )

    completed = await collector.handle_qa_result(
        SimpleNamespace(
            id="dev-completed",
            wp_id=123,
            mr_url="https://mr/17",
            retry_count=0,
            created_at=None,
        ),
        {"summary": {"l0_gate": "PASS"}},
    )
    failed = await collector.handle_qa_result(
        SimpleNamespace(
            id="dev-failed",
            wp_id=124,
            mr_url="https://mr/18",
            retry_count=1,
            created_at=None,
        ),
        {"summary": {"l0_gate": "FAIL"}},
    )

    assert completed[0].event_type == EventTypes.DEV_TASK_COMPLETED
    assert completed[0].metadata.trace_id == "trace-from-pjm"
    assert failed[0].event_type == EventTypes.DEV_TASK_FAILED
    assert failed[0].metadata.trace_id == "trace-from-pjm"
    assert log_repo.get_trace_id.await_count == 2


@pytest.mark.asyncio
async def test_result_collector_uses_shared_qa_gate_contract_for_retry():
    task = SimpleNamespace(
        id="dev-1",
        wp_id=123,
        mr_url="https://mr/7",
        retry_count=0,
        created_at=None,
    )
    repo = AsyncMock()
    repo.update_status = AsyncMock(return_value=True)
    notifier = AsyncMock()
    collector = ResultCollector(
        repo=repo,
        log_repo=AsyncMock(),
        gitlab=AsyncMock(),
        notifier=notifier,
    )

    events = await collector.handle_qa_result(
        task,
        {"summary": {"l0_gate": "FAIL"}},
    )

    assert events == []
    repo.update_status.assert_any_await(
        "dev-1",
        FAILED,
        error_message="QA L0 failed",
        failed_step="qa",
    )
    repo.update_status.assert_any_await("dev-1", PLANNING, retry_count=1)
    assert all(call.args[1] != COMPLETED for call in repo.update_status.await_args_list)
    notifier.notify_task_completed.assert_not_awaited()



@pytest.mark.parametrize(
    "payload",
    [
        {"summary": {"l0_gate": "ERROR"}},
        {"summary": {}},
        {"summary": None},
        *[{"summary": {"l0_gate": "PASS", "l0_failures": value}} for value in (1, None, False, 0.0, "0", -1)],
        *[
            {"summary": {"l0_gate": "PASS"}, "findings": findings}
            for findings in (
                None, {}, [None], [{}],
                [{"level": "L0", "status": "FAIL"}],
                [{"level": "L1", "status": "WARN", "is_blocking": True}],
            )
        ],
    ],
)
@pytest.mark.asyncio
async def test_unavailable_qa_verdict_leaves_dev_in_review_without_rework(payload):
    task = SimpleNamespace(id="dev-1", wp_id=123, retry_count=0, created_at=None, mr_url=None)
    repo = AsyncMock()
    notifier = AsyncMock()
    log_repo = AsyncMock()
    log_repo.get_trace_id.return_value = "trace"
    collector = ResultCollector(repo=repo, log_repo=log_repo, gitlab=AsyncMock(), notifier=notifier)

    events = await collector.handle_qa_result(task, payload)

    assert events == []
    repo.update_status.assert_not_awaited()
    notifier.notify_task_completed.assert_not_awaited()
    notifier.notify_task_failed.assert_not_awaited()
