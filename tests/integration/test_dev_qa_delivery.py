"""PostgreSQL acceptance for durable Dev QA callbacks."""

import asyncio
import json
import os
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import product
from threading import Thread
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
import pytest_asyncio
from pydantic import SecretStr
from sqlalchemy import event, insert, null, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.schema import CreateSchema, DropSchema

from agents.dev_agent.adapters.gitlab_client import GitLabClient
from agents.dev_agent.core.config import DevCoreConfig
from agents.dev_agent.core.domain.qa_handoff import DevQAHandoff
from agents.dev_agent.core.notifier import DevNotifier
from agents.dev_agent.db.database import DatabaseManager
from agents.dev_agent.db.outbox_store import SqlAlchemyDevEventOutboxStore
from agents.dev_agent.models.dev import DevAgentEventOutbox, DevAgentTask, DevAgentWorkflowLog
from agents.dev_agent.models.schemas import WorkflowPlan
from agents.dev_agent.service.agent import DevAgent
from agents.qa_agent.core.delivery_evidence import read_delivery_evidence
from agents.qa_agent.db.database import DatabaseManager as QADatabaseManager
from agents.qa_agent.models.qa import QAAcceptanceRun, QAEventOutbox
from agents.qa_agent.service.agent import QAAgent
from shared.app.runtime import AgentRuntime
from shared.config import settings
from shared.core.ids import generate_id, generate_ulid
from shared.infra.event_bus import EventBus
from shared.observability.metrics import EVENT_PROCESSING_ERRORS
from shared.schemas.agent import RetryableEventError
from shared.schemas.event import Event, EventTypes
from shared.schemas.event_payloads import QAAcceptanceCompletedPayload
from tests.helpers.gitlab_source import serve_gitlab_source

DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")
_PROJECT = 42
_HEAD = "a" * 40
_NEW_HEAD = "b" * 40
_TRIGGER = generate_id("evt")
_TARGET = "agents/dev_agent"
_MR = {
    "iid": 7,
    "source_project_id": _PROJECT,
    "target_project_id": _PROJECT,
    "source_branch": "dev/wp-42",
    "target_branch": "main",
    "state": "opened",
    "sha": _HEAD,
}
TERMINAL_RESULTS = {
    "PASS": ("completed", EventTypes.DEV_TASK_COMPLETED, "notify_task_completed"),
    "FAIL": ("failed", EventTypes.DEV_TASK_FAILED, "notify_task_failed"),
}
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not DATABASE_URL.startswith("postgresql"),
        reason="TEST_DATABASE_URL must provide disposable PostgreSQL",
    ),
]


@pytest_asyncio.fixture
async def dev_database():
    schema = f"dev_qa_delivery_test_{uuid4().hex}"
    database = DatabaseManager(database_url=DATABASE_URL)
    try:
        async with database.engine.begin() as connection:
            assert connection.dialect.server_version_info[0] >= 18
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        try:
            database.engine.update_execution_options(schema_translate_map={None: schema})
            await database.create_tables()
            yield database, schema
        finally:
            async with database.engine.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    finally:
        await database.close()


async def _seed_reviewing_task(database, retry_count=0, *, ready=True, mr_iid=7):
    handoff = DevQAHandoff(
        workflow_id="qa-delivery-workflow",
        wp_id=42,
        gitlab_project_id=_PROJECT,
        mr_iid=mr_iid,
        head_sha=_HEAD,
        qa_trigger_event_id=_TRIGGER,
        agent_name="dev-agent",
        runtime_target=_TARGET,
    )
    async with database.session() as session:
        session.add(
            DevAgentTask(
                id="qa-delivery-task",
                wp_id=42,
                status="reviewing" if ready else "mr_created",
                workflow_id=handoff.workflow_id,
                gitlab_project_id=_PROJECT,
                qa_handoff=handoff.model_dump() if ready else None,
                mr_iid=mr_iid,
                mr_url=f"https://gitlab.example.test/merge_requests/{mr_iid}",
                retry_count=retry_count,
            )
        )
        await session.flush()
        session.add(
            DevAgentWorkflowLog(
                id="qa-delivery-log",
                task_id="qa-delivery-task",
                workflow_json={"metadata": {"trace_id": "trace-qa-delivery"}},
            )
        )


def _agent(database, notifier, *, publisher=None, gitlab=None, bus=None):
    agent = DevAgent(bus=bus if bus is not None else AsyncMock(), event_publisher=publisher)
    agent._db_manager = database
    agent._core_config = DevCoreConfig.from_values(gitlab_project_id=_PROJECT)
    agent._gitlab_client = gitlab if gitlab is not None else AsyncMock()
    if gitlab is None:
        agent._gitlab_client.get_merge_request.return_value = _MR
    agent._notifier = notifier
    return agent


def _qa_result(
    gate="PASS", *, head=_HEAD, trigger_id=_TRIGGER, project_id=_PROJECT,
    source_agent="qa-agent", evidence=True, **evidence_changes,
):
    payload = {
        "run_id": generate_ulid(),
        "gitlab_project_id": project_id,
        "mr_iid": 7,
        "agent_name": "dev-agent",
        "commit_sha": head,
        "trigger": "event",
        "summary": {"l0_gate": gate},
    }
    if evidence:
        payload["source_evidence"] = {
            "gitlab_project_id": project_id,
            "mr_iid": 7,
            "head_sha": head,
            "qa_trigger_event_id": trigger_id,
            "runtime_target": _TARGET,
            "report_sha256": "c" * 64,
            "manifest_sha256": "d" * 64,
            "files_checked": 2,
            "scope": "runtime-python-l0",
            **evidence_changes,
        }
    return Event.create(
        event_type=EventTypes.QA_ACCEPTANCE_COMPLETED,
        source_agent=source_agent,
        payload=payload,
    )


def _qa_source_unavailable(trigger_id, **payload_changes):
    return Event.create(
        event_type=EventTypes.QA_ACCEPTANCE_COMPLETED,
        source_agent="qa-agent",
        payload={
            "run_id": generate_ulid(),
            "gitlab_project_id": None,
            "mr_iid": None,
            "agent_name": "dev-agent",
            "commit_sha": None,
            "trigger": "event",
            "summary": {"l0_gate": "ERROR"},
            "qa_trigger_event_id": trigger_id,
            "source_retryable": True,
            **payload_changes,
        },
    )


async def _read_state(database):
    async with database.async_session() as session:
        task = await session.get(DevAgentTask, "qa-delivery-task")
        outbox = list(await session.scalars(select(DevAgentEventOutbox)))
        return task.status, outbox


async def _wait_for_competing_reads(database, schema):
    async with asyncio.timeout(5), database.async_session() as observer:
        while True:
            waiting = await observer.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND wait_event_type = 'Lock' "
                    "AND query LIKE :query"
                ),
                {"query": f"%{schema}.dev_agent_tasks%"},
            )
            if waiting == 2:
                return
            await observer.rollback()
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("first_gate", TERMINAL_RESULTS)
@pytest.mark.parametrize("second_gate", TERMINAL_RESULTS)
async def test_postgres_competing_qa_callbacks_stage_one_terminal_event(
    dev_database, first_gate, second_gate
):
    database, schema = dev_database
    await _seed_reviewing_task(database, retry_count=1)
    notifier = AsyncMock(spec=DevNotifier)
    publisher = AsyncMock()
    publisher.publish.return_value = True
    first_event = _qa_result(first_gate)
    second_event = _qa_result(second_gate)
    async with database.async_session() as lock_holder:
        await lock_holder.execute(select(DevAgentTask).with_for_update())
        first = asyncio.create_task(
            _agent(database, notifier, publisher=publisher).handle_event(first_event)
        )
        second = asyncio.create_task(
            _agent(database, notifier, publisher=publisher).handle_event(second_event)
        )
        try:
            await _wait_for_competing_reads(database, schema)
        finally:
            await lock_holder.rollback()
            results = await asyncio.wait_for(asyncio.gather(first, second), timeout=5)

    assert results == [[], []]
    replay_agent = _agent(database, notifier, publisher=publisher)
    assert await replay_agent.handle_event(first_event) == []
    assert await replay_agent.handle_event(second_event) == []
    status, outbox = await _read_state(database)
    possible_results = {
        outcome[0]: outcome[1:] for outcome in (TERMINAL_RESULTS[first_gate], TERMINAL_RESULTS[second_gate])
    }
    assert status in possible_results
    event_type, notification = possible_results[status]
    (row,) = outbox
    assert row.event_type == event_type
    assert row.trace_id == "trace-qa-delivery"
    assert row.status == "published"
    assert row.attempts == 1
    publisher.publish.assert_awaited_once()
    assert publisher.publish.await_args.args[0].event_id == row.event_id
    assert notifier.notify_task_completed.await_count == int(notification == "notify_task_completed")
    assert notifier.notify_task_failed.await_count == int(notification == "notify_task_failed")


@pytest.mark.parametrize("gate", TERMINAL_RESULTS)
@pytest.mark.parametrize(
    "publish_result", [True, False, None], ids=["accepted", "rejected", "cancelled"],
)
async def test_postgres_qa_outbox_commit_precedes_publish_and_preserves_retry(
    dev_database, gate, publish_result
):
    database, schema = dev_database
    await _seed_reviewing_task(database, retry_count=1)
    event = _qa_result(gate)
    broker_accepts = publish_result is True
    interrupted = publish_result is None
    expected_status, event_type, notification = TERMINAL_RESULTS[gate]
    notifier = AsyncMock(spec=DevNotifier)
    selected_notification = getattr(notifier, notification)
    publisher = AsyncMock()

    async def publish_after_commit(staged_event):
        status, outbox = await _read_state(database)
        (row,) = outbox
        assert status == expected_status
        assert row.event_type == event_type
        assert row.event_id == staged_event.event_id
        assert row.status == "pending"
        if interrupted:
            asyncio.current_task().cancel()
            await asyncio.sleep(0)
        return publish_result

    async def notify_after_commit(*_):
        status, outbox = await _read_state(database)
        assert status == expected_status
        assert len(outbox) == 1

    publisher.publish.side_effect = publish_after_commit
    selected_notification.side_effect = notify_after_commit
    agent = _agent(database, notifier, publisher=publisher)
    async with database.engine.begin() as connection:
        await connection.execute(
            text(
                f'ALTER TABLE "{schema}".dev_agent_event_outbox '
                "ADD CONSTRAINT qa_delivery_insert_failure CHECK (false)"
            )
        )

    with pytest.raises(IntegrityError, match="qa_delivery_insert_failure"):
        await agent.handle_event(event)

    assert await _read_state(database) == ("reviewing", [])
    publisher.publish.assert_not_awaited()
    selected_notification.assert_not_awaited()

    async with database.engine.begin() as connection:
        await connection.execute(
            text(
                f'ALTER TABLE "{schema}".dev_agent_event_outbox '
                "DROP CONSTRAINT qa_delivery_insert_failure"
            )
        )
    if interrupted:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.create_task(agent.handle_event(event))
    else:
        assert await agent.handle_event(event) == []
    status, (row,) = await _read_state(database)
    assert status == expected_status
    publisher.publish.assert_awaited_once()
    notification_count = int(not interrupted)
    assert selected_notification.await_count == notification_count
    assert row.attempts == int(not interrupted)
    assert row.status == ("published" if broker_accepts else "pending")
    assert row.last_error == (
        "event_bus_publish_returned_false" if publish_result is False else None
    )
    assert (row.published_at is not None) == broker_accepts

    retry_publisher = await _replay_terminal_qa_result(database, notifier, gate, event, row)
    if broker_accepts:
        retry_publisher.publish.assert_not_awaited()
    else:
        immediate_event = publisher.publish.await_args.args[0]
        retry_publisher.publish.assert_awaited_once_with(
            immediate_event.model_copy(update={"timestamp": row.created_at})
        )
    assert len(notifier.method_calls) == notification_count


@pytest.mark.parametrize("gate", TERMINAL_RESULTS)
@pytest.mark.parametrize("interruption", ["task_committed", "receipt_missing", "receipt_committed"])
async def test_postgres_qa_result_survives_lost_acknowledgement(
    dev_database, monkeypatch, gate, interruption
):
    database, _ = dev_database
    await _seed_reviewing_task(database, retry_count=1)
    notifier = AsyncMock(spec=DevNotifier)
    publisher = AsyncMock()
    publisher.publish.return_value = True
    agent = _agent(database, notifier, publisher=publisher)
    event = _qa_result(gate)
    task_only = interruption == "task_committed"
    published = interruption == "receipt_committed"
    if task_only:
        owner, method = AsyncSession, "commit"
    else:
        owner, method = SqlAlchemyDevEventOutboxStore, "mark_published"
    original = getattr(owner, method)
    interrupted = False

    async def lose_acknowledgement(*args):
        nonlocal interrupted
        if interruption != "receipt_missing":
            await original(*args)
        interrupted = True
        raise ConnectionError("Simulated lost acknowledgement")

    with monkeypatch.context() as fault:
        fault.setattr(owner, method, lose_acknowledgement)
        if task_only:
            with pytest.raises(RetryableEventError, match="Dev could not persist the QA result"):
                await agent.handle_event(event)
        else:
            assert await agent.handle_event(event) == []

    assert interrupted
    status, (row,) = await _read_state(database)
    expected_status, _, notification = TERMINAL_RESULTS[gate]
    assert status == expected_status
    assert row.status == ("published" if published else "pending")
    assert row.attempts == int(published)
    assert row.last_error is None
    assert publisher.publish.await_count == int(not task_only)
    assert getattr(notifier, notification).await_count == int(not task_only)
    replay = await _replay_terminal_qa_result(database, notifier, gate, event, row)
    if interruption == "receipt_missing":
        immediate = publisher.publish.await_args.args[0]
        replay.publish.assert_awaited_once_with(immediate.model_copy(update={"timestamp": row.created_at}))
    assert len(notifier.method_calls) == int(not task_only)


async def _replay_terminal_qa_result(database, notifier, gate, event, row):
    expected_status, event_type, _ = TERMINAL_RESULTS[gate]
    retry_publisher = AsyncMock()
    retry_publisher.publish.return_value = True
    fresh_agent = _agent(database, notifier, publisher=retry_publisher)
    assert await fresh_agent.handle_event(event) == []
    assert await fresh_agent.handle_event(_qa_result("FAIL" if gate == "PASS" else "PASS")) == []
    readback = await fresh_agent.handle_request({"action": "get_task_status", "wp_id": 42})
    assert readback["status"] == expected_status
    accepted = readback["qa_handoff"]["accepted_result"]
    assert (accepted["run_id"], accepted["verdict"]) == (event.payload["run_id"], gate)
    retry_publisher.publish.assert_not_awaited()

    pending = int(row.status == "pending")
    assert await fresh_agent.publish_pending_dev_events() == {
        "total": pending, "published": pending, "failed": 0,
    }
    assert await fresh_agent.publish_pending_dev_events() == {"total": 0, "published": 0, "failed": 0}
    assert retry_publisher.publish.await_count == pending
    if pending:
        assert retry_publisher.publish.await_args.args[0].event_id == row.event_id
    status, (published_row,) = await _read_state(database)
    assert status == expected_status
    assert published_row.event_id == row.event_id
    assert published_row.event_type == event_type
    assert published_row.status == "published"
    assert published_row.attempts == row.attempts + pending
    assert published_row.published_at is not None
    assert published_row.last_error is None
    return retry_publisher


async def test_postgres_late_outbox_failure_cannot_reset_a_published_qa_event(dev_database):
    database, _ = dev_database
    await _seed_reviewing_task(database)
    notifier = AsyncMock(spec=DevNotifier)
    old_attempt_started = asyncio.Event()
    allow_old_attempt_to_fail = asyncio.Event()

    async def fail_after_other_dispatcher(_event):
        old_attempt_started.set()
        await allow_old_attempt_to_fail.wait()
        return False

    slow_publisher = AsyncMock()
    slow_publisher.publish.side_effect = fail_after_other_dispatcher
    slow_agent = _agent(database, notifier, publisher=slow_publisher)
    old_attempt = asyncio.create_task(slow_agent.handle_event(_qa_result()))
    try:
        await asyncio.wait_for(old_attempt_started.wait(), timeout=5)
        fast_publisher = AsyncMock()
        fast_publisher.publish.return_value = True
        fresh_agent = _agent(database, notifier, publisher=fast_publisher)
        assert await fresh_agent.publish_pending_dev_events() == {
            "total": 1, "published": 1, "failed": 0,
        }
    finally:
        allow_old_attempt_to_fail.set()
        assert await asyncio.wait_for(old_attempt, timeout=5) == []

    _, outbox = await _read_state(database)
    (row,) = outbox
    assert slow_publisher.publish.await_args.args[0].event_id == row.event_id
    assert fast_publisher.publish.await_args.args[0].event_id == row.event_id
    assert row.status == "published"
    assert row.attempts == 1
    assert row.published_at is not None
    assert row.last_error is None
    assert await fresh_agent.publish_pending_dev_events() == {
        "total": 0, "published": 0, "failed": 0,
    }


async def test_postgres_transient_qa_write_failure_rolls_back_and_replays(dev_database):
    database, schema = dev_database
    await _seed_reviewing_task(database)
    event = _qa_result()
    notifier = AsyncMock(spec=DevNotifier)
    publisher = AsyncMock()
    publisher.publish.return_value = True

    async with database.engine.begin() as connection:
        await connection.execute(text(f'''
            CREATE FUNCTION "{schema}".fail_qa_write() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'test serialization failure' USING ERRCODE = '40001';
            END;
            $$
        '''))
        await connection.execute(text(f'''
            CREATE TRIGGER fail_qa_write BEFORE INSERT ON "{schema}".dev_agent_event_outbox
            FOR EACH ROW EXECUTE FUNCTION "{schema}".fail_qa_write()
        '''))

    with pytest.raises(RetryableEventError, match="Dev could not persist the QA result"):
        await _agent(database, notifier, publisher=publisher).handle_event(event)
    assert await _read_state(database) == ("reviewing", [])
    publisher.publish.assert_not_awaited()
    notifier.notify_task_completed.assert_not_awaited()

    async with database.engine.begin() as connection:
        await connection.execute(text(
            f'DROP TRIGGER fail_qa_write ON "{schema}".dev_agent_event_outbox'
        ))

    agent = _agent(database, notifier, publisher=publisher)
    assert await agent.handle_event(event) == []
    assert await agent.handle_event(event) == []
    status, (outbox_row,) = await _read_state(database)
    assert status == "completed"
    assert outbox_row.event_type == EventTypes.DEV_TASK_COMPLETED
    assert outbox_row.status == "published"
    publisher.publish.assert_awaited_once()
    notifier.notify_task_completed.assert_awaited_once()


@pytest.mark.parametrize(
    "conflicts",
    [
        pytest.param(("count",), id="count"),
        pytest.param(("l0",), id="l0"),
        pytest.param(("blocking",), id="blocking"),
        pytest.param(("count", "count", "l0", "blocking"), id="history"),
    ],
)
async def test_postgres_inconsistent_qa_pass_can_be_corrected(dev_database, conflicts):
    database, _ = dev_database
    await _seed_reviewing_task(database, retry_count=1)
    notifier = AsyncMock(spec=DevNotifier)
    bus = AsyncMock(spec=EventBus)
    bus.publish.return_value = True
    agent = _agent(database, notifier, bus=bus)

    base = _qa_result()

    def callback(failures, findings):
        payload = QAAcceptanceCompletedPayload.model_validate({
            **base.payload,
            "summary": {
                "l0_gate": "PASS", "l1_check": "WARN", "l1_warnings": 1,
                "total_checks": 2, "l0_failures": failures,
            },
            "findings": findings,
        })
        return Event.create(
            event_type=base.event_type, source_agent=base.source_agent, payload=payload.model_dump(mode="json"),
        )

    warning = {"level": "L1", "status": "WARN", "category": "style", "check": "lint"}
    contradictions = {
        "count": (1, [warning]),
        "l0": (0, [warning, {**warning, "level": "L0", "status": "FAIL"}]),
        "blocking": (0, [{**warning, "is_blocking": True}]),
    }
    inconsistent_events = {name: callback(*contradictions[name]) for name in dict.fromkeys(conflicts)}
    corrected = callback(0, [warning])
    fresh_events = [*inconsistent_events.values(), corrected]
    assert len({event.event_id for event in fresh_events}) == len(fresh_events)
    assert {event.payload["run_id"] for event in fresh_events} == {base.payload["run_id"]}

    async with database.async_session() as session:
        task = await session.get(DevAgentTask, "qa-delivery-task")
        original_handoff, original_updated_at = task.qa_handoff, task.updated_at

    for conflict in conflicts:
        assert await agent.handle_event(inconsistent_events[conflict]) == []
        assert await _read_state(database) == ("reviewing", [])
        async with database.async_session() as session:
            task = await session.get(DevAgentTask, "qa-delivery-task")
            assert (task.qa_handoff, task.retry_count, task.updated_at) == (
                original_handoff, 1, original_updated_at,
            )
        assert not bus.method_calls
        assert not notifier.method_calls

    for _ in range(2):
        assert await agent.handle_event(corrected) == []
        status, (completion,) = await _read_state(database)
        assert status == "completed"
        assert completion.event_type == EventTypes.DEV_TASK_COMPLETED
        assert completion.status == "published"
        async with database.async_session() as session:
            task = await session.get(DevAgentTask, "qa-delivery-task")
            assert task.retry_count == 1
            assert task.qa_handoff["qa_trigger_event_id"] == original_handoff["qa_trigger_event_id"]
            accepted = task.qa_handoff["accepted_result"]
            assert accepted["run_id"] == corrected.payload["run_id"] and accepted["verdict"] == "PASS"
        bus.publish.assert_awaited_once()
        assert bus.publish.await_args.args[0].event_id == completion.event_id
        notifier.notify_task_completed.assert_awaited_once()
        assert len(notifier.method_calls) == 1


@pytest.fixture
def gitlab_mr_http():
    """Serve the configured GitLab endpoint on loopback and record requests."""
    data = {**_MR, "sha": None}
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.path, self.headers["PRIVATE-TOKEN"]))
            path = urlsplit(self.path)
            if path.path == "/api/v4/projects/42/merge_requests" and parse_qs(path.query) == {
                "source_branch": ["dev/wp-42"], "target_branch": ["main"], "state": ["opened"],
            }:
                payload = [{"iid": data["iid"], "web_url": "https://gitlab.example.test/merge_requests/7"}]
            elif self.path == "/api/v4/projects/42/merge_requests/7":
                payload = data
            else:
                self.send_error(404)
                return
            status = data.get("_http_status", 200)
            if status != 200:
                self.send_error(status)
                return
            raw = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", data, requests
        finally:
            server.shutdown()
            thread.join(timeout=2)


async def test_postgres_normal_dev_intake_recovers_original_input_and_trace_after_qa_retry(
    dev_database, gitlab_mr_http, monkeypatch,
):
    from agents.dev_agent.app import main as dev_app

    database, _ = dev_database
    base_url, mr, _ = gitlab_mr_http
    mr["sha"] = _HEAD
    gitlab = GitLabClient(base_url, "synthetic-private-token", _PROJECT)
    notifier = AsyncMock(spec=DevNotifier)
    publisher = AsyncMock()
    publisher.publish.return_value = True
    forge = AsyncMock()
    forge.create_workflow.side_effect = ["workflow-1", "workflow-2"]
    forge.get_status.return_value = {"status": "completed"}
    plan = {
        "name": "Dev delivery fixture",
        "nodes": [{"name": "verify", "config": {"tags": ["review", "acceptance"],
                                                "prompt": "Verify output and git push to dev/wp-42."}}],
    }
    planner = AsyncMock(side_effect=[
        WorkflowPlan.model_validate({**plan, "name": "Original plan"}),
        WorkflowPlan.model_validate({**plan, "name": "Rework plan"}),
    ])

    def agent():
        dev = _agent(database, notifier, publisher=publisher, gitlab=gitlab)
        dev._forge = forge
        dev._planner.plan = planner
        dev._scanner = AsyncMock()
        dev._scanner.scan.return_value = SimpleNamespace(passed=True, issues=[])
        return dev

    monkeypatch.setattr(dev_app, "db_manager", database)
    monkeypatch.setattr(dev_app, "_forge_client", forge)
    monkeypatch.setattr(dev_app, "_gitlab_client", gitlab)
    monkeypatch.setattr(settings, "dev_max_concurrent_workflows", 2)
    trace_id = "trace-normal-pjm-intake"
    intake = Event.create(
        event_type=EventTypes.PM_TASKS_READY_FOR_DEV, source_agent="pjm-agent", trace_id=trace_id,
        payload={"wp_id": 41, "tasks": [{
            "id": 42, "title": "Preserve the report link", "description": "Use the existing report reference.",
            "estimated_hours": 3.25, "parent_story": "Reporting", "related_files": ["agents/dev_agent/service/agent.py"],
        }]},
    )
    status_request = {"action": "get_task_status", "wp_id": 42}

    async def allow_poll(task_id):
        async with database.session() as session:
            task = await session.get(DevAgentTask, task_id)
            task.workflow_started_at = datetime.now(UTC) - timedelta(minutes=1)
            task.last_polled_at = None

    try:
        first = agent()
        [created] = await first.handle_event(intake)
        assert created.event_type == EventTypes.DEV_WORKFLOW_CREATED
        assert await first.publish_event_via_outbox(created)
        original = await first.handle_request(status_request)
        assert original["status"] == "executing" and original["workflow_id"] == "workflow-1"
        task_id = original["task_id"]
        async with database.session() as session:
            logs = list(await session.scalars(select(DevAgentWorkflowLog)))
            assert len(logs) == 2
            assert {row.workflow_json["metadata"]["trace_id"] for row in logs} == {trace_id}

        restarted = agent()
        monkeypatch.setattr(dev_app, "_get_agent", lambda: restarted)
        await allow_poll(task_id)
        await dev_app._reconcile()
        reviewing = await restarted.handle_request(status_request)
        assert reviewing["status"] == "reviewing"
        old_trigger = reviewing["qa_handoff"]["qa_trigger_event_id"]
        assert await restarted.handle_event(_qa_result("FAIL", trigger_id=old_trigger)) == []
        assert (await restarted.handle_request(status_request))["status"] == "planning"

        recovered = agent()
        monkeypatch.setattr(dev_app, "_get_agent", lambda: recovered)
        await dev_app._reconcile()
        replanned = await recovered.handle_request(status_request)
        assert replanned["status"] == "executing" and replanned["workflow_id"] == "workflow-2"
        [original_input, rework_input] = [call.args[0].model_dump() for call in planner.await_args_list]
        assert rework_input == original_input
        assert original_input["description"] == "Use the existing report reference."
        assert original_input["estimated_hours"] == 3.25
        assert original_input["parent_story"] == "Reporting"
        assert original_input["related_files"] == ["agents/dev_agent/service/agent.py"]

        await allow_poll(task_id)
        mr["sha"] = _NEW_HEAD
        await dev_app._reconcile()
        review = await recovered.handle_request(status_request)
        new_trigger = review["qa_handoff"]["qa_trigger_event_id"]
        assert new_trigger != old_trigger
        assert await recovered.handle_event(_qa_result("PASS", trigger_id=old_trigger)) == []
        assert (await recovered.handle_request(status_request))["status"] == "reviewing"
        accepted = _qa_result("PASS", head=_NEW_HEAD, trigger_id=new_trigger)
        assert await recovered.handle_event(accepted) == []
        assert await recovered.handle_event(accepted) == []
        final = await recovered.handle_request(status_request)
        assert final["status"] == "completed" and final["retry_count"] == 1
        assert final["qa_handoff"]["accepted_result"]["run_id"] == accepted.payload["run_id"]

        async with database.session() as session:
            logs = list(await session.scalars(select(DevAgentWorkflowLog)))
            outbox = list(await session.scalars(select(DevAgentEventOutbox)))
            assert len(logs) == 3
            assert {row.workflow_json["metadata"]["trace_id"] for row in logs} == {trace_id}
            assert {row.trace_id for row in outbox} == {trace_id}
            assert [row.event_type for row in outbox].count(EventTypes.DEV_TASK_COMPLETED) == 1
            assert {row.event_id for row in outbox if row.event_type == EventTypes.QA_RUN_REQUESTED} == {
                old_trigger, new_trigger,
            }
        assert forge.run_workflow.await_count == 2
        notifier.notify_task_completed.assert_awaited_once()
    finally:
        await gitlab.close()


async def test_postgres_workflow_log_reads_use_timestamps_and_reject_ambiguous_history(dev_database):
    from agents.dev_agent.core.repositories import AmbiguousWorkflowLogError
    from agents.dev_agent.db.workflow_log_store import SqlAlchemyDevWorkflowLogStore

    database, _ = dev_database
    await _seed_reviewing_task(database)
    task_id = "qa-delivery-task"
    first_date = datetime.now(UTC) - timedelta(minutes=2)
    last_date = first_date + timedelta(minutes=1)
    intake = {"task_input": {"title": "original"}, "metadata": {"trace_id": "original-trace"}}
    plan = {"name": "current", "nodes": [{"name": "review"}], "metadata": {"trace_id": "plan-trace"}}

    async with database.session() as session:
        store = SqlAlchemyDevWorkflowLogStore(session)
        assert await store.get_trace_id(task_id) == "trace-qa-delivery"
        for data, timestamp in (
            (intake, first_date), (intake, first_date), ({"task_input": {"title": "later"}}, last_date),
            ({"name": "old", "nodes": []}, first_date), (plan, last_date), (plan, last_date),
        ):
            await store.create_log(task_id, workflow_json=data, created_at=timestamp)
        assert (await store.get_original_intake(task_id)).workflow_json == intake
        assert (await store.get_latest_plan(task_id)).workflow_json == plan
        assert await store.get_trace_id(task_id) == "original-trace"

        await store.create_log(task_id, workflow_json={**plan, "name": "other"}, created_at=last_date)
        with pytest.raises(AmbiguousWorkflowLogError):
            await store.get_latest_plan(task_id)
        await store.create_log(task_id, workflow_json={**intake, "task_input": None}, created_at=first_date)
        with pytest.raises(AmbiguousWorkflowLogError):
            await store.get_original_intake(task_id)

        await store.create_log(
            task_id, workflow_json={"task_input": {}}, created_at=first_date - timedelta(seconds=1),
        )
        assert await store.get_trace_id(task_id) is None


@pytest.mark.parametrize(
    ("reader", "latest", "make_payload", "nonmatch"),
    [
        (
            "get_original_intake", False,
            lambda value: {"task_input": {"x": value}, "metadata": {"trace_id": "intake"}},
            {"nodes": []},
        ),
        (
            "get_latest_plan", True,
            lambda value: {"name": "review", "nodes": [{"name": "verify", "config": {"x": value}}]},
            {"task_input": {}},
        ),
        (
            "get_legacy_trace_id", True,
            lambda value: {"metadata": {"trace_id": value}},
            {"metadata": {"trace_id": 123}},
        ),
    ],
    ids=("intake", "plan", "legacy-trace"),
)
async def test_postgres_workflow_history_transfers_only_candidates(
    dev_database, reader, latest, make_payload, nonmatch,
):
    from agents.dev_agent.core.repositories import AmbiguousWorkflowLogError
    from agents.dev_agent.db.repository import DevWorkflowLogRepository

    database, _ = dev_database
    task_id = "history-task"
    first_at = datetime(2026, 1, 1, tzinfo=UTC)
    step = timedelta(seconds=-1 if latest else 1)
    trace_only = reader == "get_legacy_trace_id"
    values = ("selected", "different") if trace_only else (1, 2, True, 1.0)
    payloads = tuple(map(make_payload, values))
    projections = values if trace_only else payloads
    candidate, conflict = payloads[:2]
    equivalent = {**candidate, "nodes": [True]} if trace_only else dict(reversed(candidate.items()))
    candidate_wire = json.dumps(projections[0], sort_keys=True)

    history_rows = tuple(product((first_at, first_at + step, None), (0, 1)))
    ordered_histories = (
        history for length in range(4) for history in product(history_rows, repeat=length)
    )
    histories = {f"bounded-{index}": history for index, history in enumerate(ordered_histories)}
    assert len(histories) == 259

    if not trace_only:
        for label, name in ((2, "bool"), (3, "float")):
            for left, right in ((0, label), (label, 0)):
                order = "int-first" if left == 0 else f"{name}-first"
                for dates, left_at, right_at in (
                    ("tied", first_at, first_at),
                    ("undated", None, None),
                    ("left-undated", None, first_at),
                    ("right-undated", first_at, None),
                ):
                    histories[f"{name}-{dates}-{order}"] = ((left_at, left), (right_at, right))
                histories[f"{name}-overshadowed-{order}"] = (
                    (first_at, 0), (first_at + step, left), (first_at + step, right),
                )

    async with database.session() as session:
        session.add_all([
            DevAgentTask(id=task_id, wp_id=42),
            DevAgentTask(id="other-task", wp_id=43),
        ])
        await session.flush()
        await session.execute(insert(DevAgentTask), [
            {"id": owner, "wp_id": index} for index, owner in enumerate(histories, start=44)
        ])
        history_logs = []
        for owner, history in histories.items():
            logs = [(None, nonmatch), *((timestamp, payloads[label]) for timestamp, label in history)]
            history_logs.extend(
                {
                    "id": f"{owner}-row-{index}", "task_id": owner,
                    "workflow_json": data, "created_at": timestamp,
                }
                for index, (timestamp, data) in enumerate(logs)
            )
        # Core binds None as SQL NULL instead of applying the timestamp default.
        await session.execute(insert(DevAgentWorkflowLog.__table__), history_logs)

        repository = DevWorkflowLogRepository(session)
        read = getattr(repository, reader)
        row_counts = []

        def record_row_count(conn, cursor, statement, parameters, context, executemany):
            row_counts.append(cursor.rowcount)

        connection = await session.connection()
        event.listen(connection.sync_connection, "after_cursor_execute", record_row_count)
        try:
            assert await read(task_id) is None
            assert row_counts == [0]

            await repository.create_log(task_id, workflow_json=candidate, created_at=null())
            await repository.create_log(task_id, workflow_json=equivalent, created_at=null())
            row_counts.clear()
            assert json.dumps(await read(task_id), sort_keys=True) == candidate_wire
            assert row_counts == [2]

            staged = [
                (task_id, candidate, first_at),
                (task_id, equivalent, first_at),
                (task_id, nonmatch, first_at - step),
                ("other-task", conflict, first_at - step),
                *[
                    (task_id, {**conflict, "padding": "x" * 8192}, first_at + i * step)
                    for i in range(1, 33)
                ],
            ]
            await session.execute(insert(DevAgentWorkflowLog), [
                {
                    "id": f"staged-{index}", "task_id": owner,
                    "workflow_json": data, "created_at": timestamp,
                }
                for index, (owner, data, timestamp) in enumerate(staged)
            ])
            row_counts.clear()
            assert json.dumps(await read(task_id), sort_keys=True) == candidate_wire
            assert row_counts == [4]

            await repository.create_log(task_id, workflow_json=conflict, created_at=null())
            row_counts.clear()
            with pytest.raises(AmbiguousWorkflowLogError):
                await read(task_id)
            assert row_counts == [5]

            mismatches = []
            for owner, history in histories.items():
                survivors = [
                    projections[label]
                    for timestamp, label in history
                    if timestamp is None or not any(
                        other_at is not None
                        and (other_at > timestamp if latest else other_at < timestamp)
                        for other_at, _ in history
                    )
                ]
                wires = {json.dumps(value, sort_keys=True) for value in survivors}
                expected = "ambiguity error" if len(wires) > 1 else next(iter(wires), "null")
                row_counts.clear()
                try:
                    actual = json.dumps(await read(owner), sort_keys=True)
                except AmbiguousWorkflowLogError:
                    actual = "ambiguity error"
                assert row_counts == [len(survivors)], owner
                if actual != expected:
                    mismatches.append(f"{owner} returned {actual}, expected {expected}")
            assert not mismatches, "\n".join(mismatches)
        finally:
            event.remove(connection.sync_connection, "after_cursor_execute", record_row_count)


async def test_postgres_live_gitlab_head_and_scoped_callback_correlation(
    dev_database, gitlab_mr_http
):
    database, _ = dev_database
    base_url, mr, requests = gitlab_mr_http
    gitlab = GitLabClient(base_url, "synthetic-private-token", _PROJECT)
    await _seed_reviewing_task(database, ready=False)
    async with database.session() as session:
        session.add(
            DevAgentTask(
                id="other-project-same-iid", wp_id=43, status="reviewing",
                gitlab_project_id=81, mr_iid=7, workflow_id="other-project-workflow",
            )
        )
    notifier = AsyncMock(spec=DevNotifier)
    agent = _agent(database, notifier, gitlab=gitlab)
    refresh = {"action": "refresh_qa_handoff", "task_id": "qa-delivery-task"}

    try:
        assert (await agent.handle_request(refresh))["status"] == "not_staged"
        assert await _read_state(database) == ("mr_created", [])
        mr["sha"] = _HEAD
        first = await agent.handle_request(refresh)
        assert first["status"] == "qa_requested"
        refresh["expected_qa_trigger_event_id"] = first["qa_trigger_event_id"]
        assert (await agent.handle_request(refresh))["status"] == "not_staged"

        reads_before_rejection = len(requests)
        for rejected in (
            _qa_result("FAIL", evidence=False),
            _qa_result("PASS", files_checked=0, trigger_id=first["qa_trigger_event_id"]),
            _qa_result("PASS", manifest_sha256="invalid", trigger_id=first["qa_trigger_event_id"]),
            _qa_result("FAIL", source_agent="chat-agent"),
            _qa_result("PASS", project_id=81, trigger_id=first["qa_trigger_event_id"]),
        ):
            assert await agent.handle_event(rejected) == []
        assert len(requests) == reads_before_rejection

        mr["source_project_id"] = 81
        assert await agent.handle_event(_qa_result(trigger_id=first["qa_trigger_event_id"])) == []
        readback = await agent.handle_request({"action": "get_task_status", "wp_id": 42})
        assert readback["status"] == "reviewing"
        assert readback["qa_handoff"]["recovery_reason"] == "gitlab_mr_invalid"
        mr["source_project_id"] = _PROJECT
        assert (await agent.handle_request(refresh))["status"] == "not_staged"

        # GitLab's branch moves before the first QA callback. The stale FAIL
        # must not trigger code rework. An inconsistent SHA response holds too.
        mr["sha"] = _NEW_HEAD
        old_result = _qa_result("FAIL", trigger_id=first["qa_trigger_event_id"])
        assert await agent.handle_event(old_result) == []
        assert (await _read_state(database))[0] == "reviewing"
        readback = await agent.handle_request({"action": "get_task_status", "wp_id": 42})
        assert readback["qa_handoff"]["recovery_reason"] == "gitlab_head_changed"
        mr["diff_refs"] = {"head_sha": _HEAD}
        assert (await agent.handle_request(refresh))["status"] == "not_staged"

        # GitLab may expose the verified head via diff_refs alone.
        mr["sha"] = None
        mr["diff_refs"] = {"head_sha": _NEW_HEAD}
        second = await agent.handle_request(refresh)
        assert second["status"] == "qa_requested"
        assert second["qa_trigger_event_id"] != first["qa_trigger_event_id"]
        reads_before_replay = len(requests)
        assert await agent.handle_event(old_result) == []
        assert len(requests) == reads_before_replay

        current = _qa_result(head=_NEW_HEAD, trigger_id=second["qa_trigger_event_id"])
        assert await _agent(database, notifier, gitlab=gitlab).handle_event(current) == []
        assert await agent.handle_event(current) == []
        assert await agent.handle_event(old_result) == []

        status, outbox = await _read_state(database)
        assert status == "completed"
        requested = {r.event_id: r.payload for r in outbox if r.event_type == EventTypes.QA_RUN_REQUESTED}
        assert {eid: p["commit_sha"] for eid, p in requested.items()} == {
            first["qa_trigger_event_id"]: _HEAD,
            second["qa_trigger_event_id"]: _NEW_HEAD,
        }
        assert [r.event_type for r in outbox].count(EventTypes.DEV_TASK_COMPLETED) == 1
        assert len(outbox) == 3
        async with database.async_session() as session:
            task = await session.get(DevAgentTask, "qa-delivery-task")
            foreign = await session.get(DevAgentTask, "other-project-same-iid")
            assert task.qa_handoff["workflow_id"] == task.workflow_id
            assert task.qa_handoff["wp_id"] == 42
            assert task.qa_handoff["accepted_result"]["run_id"] == current.payload["run_id"]
            assert task.qa_handoff["forge_source_provenance"] == "unverified"
            assert task.retry_count == 0
            assert foreign.status == "reviewing" and foreign.qa_handoff is None
        readback = await _agent(database, notifier, gitlab=gitlab).handle_request(
            {"action": "get_task_status", "wp_id": 42}
        )
        assert readback["status"] == "completed"
        assert readback["qa_handoff"]["qa_trigger_event_id"] == second["qa_trigger_event_id"]
        accepted = readback["qa_handoff"]["accepted_result"]
        assert accepted["run_id"] == current.payload["run_id"]
        assert accepted["verdict"] == "PASS"
        assert accepted["source_evidence"] == current.payload["source_evidence"]
        notifier.notify_task_completed.assert_awaited_once()
        notifier.notify_task_failed.assert_not_awaited()
        assert len(requests) == 9
        assert set(requests) == {("/api/v4/projects/42/merge_requests/7", "synthetic-private-token")}
    finally:
        await gitlab.close()


@pytest.mark.skipif(not os.environ.get("TEST_REDIS_URL"), reason="TEST_REDIS_URL must provide disposable Redis")
async def test_verified_dev_qa_recovery_crosses_broker_and_survives_restart(dev_database, monkeypatch):
    dev_db, _ = dev_database
    qa_db = QADatabaseManager(database_url=DATABASE_URL)
    qa_schema = f"qa_dev_delivery_test_{uuid4().hex}"
    qa_db.engine.update_execution_options(schema_translate_map={None: qa_schema})
    bus = EventBus(redis_url=os.environ["TEST_REDIS_URL"], queue_prefix=f"dev-qa:{uuid4().hex}")
    await bus.connect()
    redis = bus._redis
    dev_notifier = AsyncMock(spec=DevNotifier)
    qa_notifier = AsyncMock()
    qa_notifier.notify_all.return_value = {}
    forge = AsyncMock()
    await _seed_reviewing_task(dev_db, ready=False, mr_iid=1)
    status_request = {"action": "get_task_status", "wp_id": 42}
    refresh = {"action": "refresh_qa_handoff", "task_id": "qa-delivery-task"}
    monkeypatch.setattr(settings, "event_handler_timeout_seconds", 12)
    monkeypatch.setattr(settings, "event_bus_pending_claim_idle_ms", 50)

    @asynccontextmanager
    async def start_runtimes(gitlab):
        dev_agent = _agent(dev_db, dev_notifier, gitlab=gitlab, bus=bus)
        dev_agent._forge = forge
        dev_runtime = AgentRuntime(dev_agent)
        qa_runtime = AgentRuntime(QAAgent(db=qa_db, bus=bus, notifier=qa_notifier))
        async with AsyncExitStack() as cleanup:
            for runtime in (dev_runtime, qa_runtime):
                await runtime.startup()
                cleanup.push_async_callback(runtime.shutdown)
            dev_runtime.start_event_loop()
            yield dev_runtime.agent, qa_runtime

    async def wait_for_ack(group, event):
        key = bus._processed_event_key(group, event.event_id)
        async with asyncio.timeout(30):
            while not await redis.exists(key) or await bus.get_pending_count(event.event_type, group):
                await asyncio.sleep(0.02)

    async def wait_for_completion(trigger_id):
        stream = bus._get_stream_key(EventTypes.QA_ACCEPTANCE_COMPLETED)
        async with asyncio.timeout(30):
            while True:
                for _, fields in await redis.xrange(stream):
                    event = Event.model_validate_json(fields["data"])
                    evidence = event.payload.get("source_evidence") or {}
                    if trigger_id in (event.payload.get("qa_trigger_event_id"),
                                      evidence.get("qa_trigger_event_id")):
                        return event
                await asyncio.sleep(0.02)

    try:
        async with qa_db.engine.begin() as connection:
            await connection.execute(CreateSchema(qa_schema))
        await qa_db.create_tables()
        with serve_gitlab_source() as fixture:
            monkeypatch.setattr(settings, "gitlab_api_url", fixture.url)
            monkeypatch.setattr(settings, "gitlab_project_id", "42")
            monkeypatch.setattr(settings, "gitlab_qa_token", SecretStr("synthetic"))
            gitlab = GitLabClient(fixture.url.removesuffix("/api/v4"), "synthetic", 42)
            try:
                fixture.fault["kind"] = "missing-base"
                async with start_runtimes(gitlab) as (dev, qa_runtime):
                    qa_runtime.start_event_loop()
                    first = await dev.handle_request(refresh)
                    assert first["status"] == "qa_requested"
                    first_trigger = first["qa_trigger_event_id"]
                    unavailable = await wait_for_completion(first_trigger)
                    await wait_for_ack("dev-agent", unavailable)
                    assert unavailable.payload["summary"]["l0_gate"] == "ERROR"
                    assert unavailable.payload["source_retryable"] is True
                    assert unavailable.payload.get("source_evidence") is None
                    held = await dev.handle_request(status_request)
                    assert held["status"] == "reviewing" and held["retry_count"] == 0
                    assert held["qa_handoff"]["recovery_reason"] == "qa_source_unavailable"

                    legacy = Event.create(
                        event_type=EventTypes.QA_ACCEPTANCE_COMPLETED,
                        source_agent="qa-agent",
                        payload={"run_id": generate_ulid(), "mr_iid": 1, "agent_name": "dev-agent",
                                 "trigger": "event", "summary": {"l0_gate": "PASS"}},
                    )
                    assert await bus.publish(legacy)
                    await wait_for_ack("dev-agent", legacy)
                    assert await dev.handle_request(status_request) == held

                fixture.fault["kind"] = ""
                async with start_runtimes(gitlab) as (dev, qa_runtime):
                    assert await dev.handle_request(status_request) == held
                    refresh["expected_qa_trigger_event_id"] = first_trigger
                    competing = await asyncio.gather(dev.handle_request(refresh), dev.handle_request(refresh))
                    [staged] = [result for result in competing if result.get("status") == "qa_requested"]
                    assert sum(row.get("error_code") == "qa_handoff_trigger_conflict" for row in competing) == 1
                    second_trigger = staged["qa_trigger_event_id"]
                    assert first_trigger != second_trigger
                    dev._db_manager = None
                    processing_errors = EVENT_PROCESSING_ERRORS.labels(
                        agent_id="dev-agent", event_type=EventTypes.QA_ACCEPTANCE_COMPLETED,
                    )
                    previous_errors = processing_errors._value.get()
                    qa_runtime.start_event_loop()
                    completed = await wait_for_completion(second_trigger)
                    async with asyncio.timeout(30):
                        while processing_errors._value.get() == previous_errors:
                            await asyncio.sleep(0.02)
                    assert await bus.get_pending_count(completed.event_type, "dev-agent") == 1
                    assert await bus.get_dead_letter_count() == 0
                    assert (await _read_state(dev_db))[0] == "reviewing"
                    dev._db_manager = dev_db
                    await wait_for_ack("dev-agent", completed)
                    accepted = await dev.handle_request(status_request)
                    assert accepted["status"] == "completed" and accepted["retry_count"] == 0
                    assert accepted["workflow_id"] == held["workflow_id"]
                    assert accepted["qa_handoff"]["qa_trigger_event_id"] == second_trigger
                    assert "recovery_reason" not in accepted["qa_handoff"]
                    assert accepted["qa_handoff"]["forge_source_provenance"] == "unverified"
                    result = accepted["qa_handoff"]["accepted_result"]
                    assert result["verdict"] == "PASS" and result["run_id"] == completed.payload["run_id"]
                    evidence = completed.payload["source_evidence"]
                    assert result["source_evidence"] == evidence
                    assert (evidence["gitlab_project_id"], evidence["mr_iid"], evidence["head_sha"]) == (
                        42, 1, fixture.passing,
                    )

                    reads = list(fixture.requests)
                    for redelivery in (unavailable, completed):
                        await redis.delete(bus._processed_event_key("dev-agent", redelivery.event_id))
                        assert await bus.publish(redelivery)
                        await wait_for_ack("dev-agent", redelivery)
                    assert await dev.handle_request(status_request) == accepted
                    assert fixture.requests == reads
                    assert await bus.get_dead_letter_count() == 0

                mr = "/api/v4/projects/42/merge_requests/1"
                tree = "/api/v4/projects/42/repository/tree"
                assert [path for path, _ in reads[:6]] == [mr, mr, mr, mr, tree, tree]
                assert [query["ref"] for path, query in reads if path == tree] == [[fixture.base], [fixture.passing]]
                assert len(reads[6:-2]) == evidence["files_checked"] == 4
                assert all(path.startswith("/api/v4/projects/42/repository/blobs/") for path, _ in reads[6:-2])
                assert [path for path, _ in reads[-2:]] == [mr, mr]
            finally:
                await gitlab.close()

        async with qa_db.session() as session:
            runs = {run.trigger_event_id: run for run in await session.scalars(select(QAAcceptanceRun))}
            assert set(runs) == {first_trigger, second_trigger}
            assert runs[first_trigger].id == unavailable.payload["run_id"]
            assert runs[first_trigger].l0_status == "ERROR"
            assert runs[second_trigger].id == result["run_id"]
            assert runs[second_trigger].commit_sha == fixture.passing
            receipt = read_delivery_evidence(runs[second_trigger].raw_report)
            assert receipt is not None and receipt.model_dump() == evidence
            qa_outbox = list(await session.scalars(select(QAEventOutbox)))
            assert {row.event_id for row in qa_outbox} == {unavailable.event_id, completed.event_id}
            assert len(qa_outbox) == 2
            assert all(row.event_type == EventTypes.QA_ACCEPTANCE_COMPLETED for row in qa_outbox)
            assert {row.status for row in qa_outbox} == {"published"}

        status, dev_outbox = await _read_state(dev_db)
        assert status == "completed" and len(dev_outbox) == 3
        requests = [row for row in dev_outbox if row.event_type == EventTypes.QA_RUN_REQUESTED]
        assert {row.event_id for row in requests} == {first_trigger, second_trigger}
        assert {row.payload["commit_sha"] for row in requests} == {fixture.passing}
        assert [row.event_type for row in dev_outbox].count(EventTypes.DEV_TASK_COMPLETED) == 1
        assert {row.status for row in dev_outbox} == {"published"}
        assert await bus.get_queue_length(EventTypes.DEV_TASK_COMPLETED) == 1
        assert qa_notifier.notify_all.await_count == 2
        dev_notifier.notify_task_completed.assert_awaited_once()
        dev_notifier.notify_task_failed.assert_not_awaited()
        assert forge.method_calls == []
    finally:
        keys = [key async for key in redis.scan_iter(match=f"{bus.queue_prefix}:*")]
        if keys:
            await redis.delete(*keys)
        await bus.disconnect()
        async with qa_db.engine.begin() as connection:
            await connection.execute(DropSchema(qa_schema, cascade=True, if_exists=True))
        await qa_db.close()


async def test_postgres_legacy_qa_cutover_requires_stored_project(dev_database, gitlab_mr_http):
    database, _ = dev_database
    base_url, mr, requests = gitlab_mr_http
    gitlab = GitLabClient(base_url, "synthetic-private-token", _PROJECT)
    mr["sha"] = _HEAD
    async with database.session() as session:
        session.add_all([
            DevAgentTask(
                id=f"legacy-{status}", wp_id=wp_id, status=status,
                workflow_id=f"workflow-{wp_id}", mr_iid=7,
            )
            for wp_id, status in ((40, "mr_created"), (41, "reviewing"))
        ])
        session.add(DevAgentTask(
            id="qa-delivery-task", wp_id=42, status="reviewing",
            workflow_id="workflow-42", gitlab_project_id=_PROJECT, mr_iid=7,
        ))

    notifier = AsyncMock(spec=DevNotifier)
    agent = _agent(database, notifier, gitlab=gitlab)
    refresh = {"action": "refresh_qa_handoff", "expected_qa_trigger_event_id": None}
    try:
        assert await agent.handle_event(_qa_result(evidence=False)) == []
        assert await agent.handle_event(_qa_result()) == []
        for wp_id, status in ((40, "mr_created"), (41, "reviewing")):
            task_id = f"legacy-{status}"
            assert await agent.handle_request({**refresh, "task_id": task_id}) == {
                "status": "not_staged", "task_id": task_id,
            }
            readback = await agent.handle_request({"action": "get_task_status", "wp_id": wp_id})
            assert readback["status"] == status and "qa_handoff" not in readback
            assert await agent.handle_request({"action": "cancel_workflow", "task_id": task_id}) == {
                "success": True,
            }
            readback = await agent.handle_request({"action": "get_task_status", "wp_id": wp_id})
            assert readback["status"] == "failed" and readback["retry_count"] == 0
        assert await _read_state(database) == ("reviewing", [])
        assert requests == []

        staged = await agent.handle_request({**refresh, "task_id": "qa-delivery-task"})
        assert staged["status"] == "qa_requested"
        current = _qa_result(trigger_id=staged["qa_trigger_event_id"])
        assert await _agent(database, notifier, gitlab=gitlab).handle_event(current) == []
        status, outbox = await _read_state(database)
        assert status == "completed"
        assert {row.event_type for row in outbox} == {
            EventTypes.QA_RUN_REQUESTED, EventTypes.DEV_TASK_COMPLETED,
        }
        assert len(outbox) == len(requests) == 2
        notifier.notify_task_completed.assert_awaited_once()
    finally:
        await gitlab.close()


@pytest.mark.parametrize("initial_failure", ["qa_source", "missing_head", 503, 429])
async def test_postgres_retryable_qa_recovers_once_per_current_trigger(
    dev_database, gitlab_mr_http, initial_failure
):
    database, _ = dev_database
    base_url, mr, requests = gitlab_mr_http
    gitlab = GitLabClient(base_url, "synthetic-private-token", _PROJECT)
    await _seed_reviewing_task(database, ready=False)
    notifier = AsyncMock(spec=DevNotifier)
    publisher = AsyncMock()
    publisher.publish.return_value = True
    mr["sha"] = _HEAD
    refresh = {"action": "refresh_qa_handoff", "task_id": "qa-delivery-task"}
    status_request = {"action": "get_task_status", "wp_id": 42}

    def agent():
        return _agent(database, notifier, publisher=publisher, gitlab=gitlab)

    try:
        first = await agent().handle_request(refresh)
        first_trigger = first["qa_trigger_event_id"]
        refresh["expected_qa_trigger_event_id"] = first_trigger
        for rejected in (
            _qa_source_unavailable(generate_id("evt")),
            _qa_source_unavailable(first_trigger, agent_name="qa-agent"),
            _qa_source_unavailable(first_trigger, summary={"l0_gate": "UNKNOWN"}),
            _qa_source_unavailable(first_trigger, gitlab_project_id=81),
            _qa_source_unavailable(first_trigger, mr_iid=8),
            _qa_source_unavailable(first_trigger, commit_sha=_NEW_HEAD),
            _qa_source_unavailable(first_trigger, source_evidence={}),
        ):
            assert await agent().handle_event(rejected) == []
        assert "recovery_reason" not in (await agent().handle_request(status_request))["qa_handoff"]
        if initial_failure == "qa_source":
            failed = _qa_source_unavailable(first_trigger)
            reason = "qa_source_unavailable"
        else:
            if initial_failure == "missing_head":
                mr["sha"] = None
            else:
                mr["_http_status"] = initial_failure
            failed = _qa_result("PASS", trigger_id=first_trigger)
            reason = "gitlab_mr_unavailable"
        assert await agent().handle_event(failed) == []
        if initial_failure == "qa_source":
            assert await agent().handle_event(failed) == []
        mr.pop("_http_status", None)
        mr["sha"] = _HEAD
        readback = await agent().handle_request(status_request)
        assert readback["status"] == "reviewing"
        assert readback["retry_count"] == 0
        assert readback["task_id"] == refresh["task_id"]
        assert readback["qa_handoff"]["recovery_reason"] == reason
        assert "accepted_result" not in readback["qa_handoff"]

        for field, rejected in [("target_branch", "release"), ("source_project_id", 81)]:
            mr[field] = rejected
            assert (await agent().handle_request(refresh))["status"] == "not_staged"
            mr[field] = _MR[field]
        publisher.publish.return_value = False
        competing = await asyncio.gather(agent().handle_request(refresh), agent().handle_request(refresh))
        [staged] = [result for result in competing if result.get("status") == "qa_requested"]
        assert sum(result.get("error_code") == "qa_handoff_trigger_conflict" for result in competing) == 1
        second_trigger = staged["qa_trigger_event_id"]
        assert first_trigger != second_trigger
        _, outbox = await _read_state(database)
        [pending] = [row for row in outbox if row.status == "pending"]
        assert pending.event_id == second_trigger
        publisher.publish.return_value = True
        assert await agent().publish_pending_dev_events() == {"total": 1, "published": 1, "failed": 0}
        assert publisher.publish.await_args.args[0].event_id == second_trigger

        reads = len(requests)
        assert await agent().handle_event(failed) == []
        assert await agent().handle_event(_qa_result("FAIL", trigger_id=first_trigger)) == []
        assert await agent().handle_event(_qa_source_unavailable(second_trigger)) == []
        assert len(requests) == reads
        assert (await agent().handle_request(status_request))["qa_handoff"]["recovery_reason"] == (
            "qa_source_unavailable"
        )
        refresh["expected_qa_trigger_event_id"] = second_trigger
        third = await agent().handle_request(refresh)
        third_trigger = third["qa_trigger_event_id"]
        assert len({first_trigger, second_trigger, third_trigger}) == 3

        current = _qa_result("PASS", trigger_id=third_trigger)
        assert await agent().handle_event(current) == []
        assert await agent().handle_event(current) == []
        assert await agent().handle_event(_qa_source_unavailable(third_trigger)) == []
        final = await agent().handle_request(status_request)
        assert final["status"] == "completed"
        assert final["retry_count"] == 0
        assert final["workflow_id"] == "qa-delivery-workflow"
        assert "recovery_reason" not in final["qa_handoff"]
        assert final["qa_handoff"]["accepted_result"]["run_id"] == current.payload["run_id"]
        status, outbox = await _read_state(database)
        assert status == "completed"
        assert len(outbox) == 4
        requests_by_id = {row.event_id: row for row in outbox if row.event_type == EventTypes.QA_RUN_REQUESTED}
        assert set(requests_by_id) == {first_trigger, second_trigger, third_trigger}
        assert {row.payload["commit_sha"] for row in requests_by_id.values()} == {_HEAD}
        assert [row.event_type for row in outbox].count(EventTypes.DEV_TASK_COMPLETED) == 1
        assert {row.status for row in outbox} == {"published"}
        notifier.notify_task_completed.assert_awaited_once()
        notifier.notify_task_failed.assert_not_awaited()
    finally:
        await gitlab.close()


async def test_postgres_operator_supersedes_one_waiting_legacy_trigger(dev_database, gitlab_mr_http):
    database, _ = dev_database
    base_url, mr, requests = gitlab_mr_http
    gitlab = GitLabClient(base_url, "synthetic-private-token", _PROJECT)
    mr["sha"] = _HEAD
    await _seed_reviewing_task(database, ready=False)
    notifier = AsyncMock(spec=DevNotifier)
    publisher = AsyncMock()
    publisher.publish.return_value = True

    def agent():
        return _agent(database, notifier, publisher=publisher, gitlab=gitlab)

    refresh = {"action": "refresh_qa_handoff", "task_id": "qa-delivery-task"}
    status_request = {"action": "get_task_status", "wp_id": 42}
    reason = "Legacy QA consumed the request before verified-source rollout."
    try:
        first = await agent().handle_request(refresh)
        current_trigger = first["qa_trigger_event_id"]
        refresh["expected_qa_trigger_event_id"] = current_trigger
        assert await agent().handle_event(_qa_result(evidence=False)) == []
        assert (await agent().handle_request(refresh))["status"] == "not_staged"
        assert await agent().handle_request({**refresh, "supersede_reason": " "}) == {
            "error": "Invalid QA supersession reason", "error_code": "qa_handoff_invalid_supersede_reason",
        }
        supersede = {**refresh, "supersede_reason": reason}
        for field, invalid in (("source_branch", "dev/wp-99"), ("sha", _NEW_HEAD)):
            mr[field] = invalid
            assert (await agent().handle_request(supersede))["status"] == "not_staged"
            mr[field] = _MR[field]

        responses = await asyncio.gather(agent().handle_request(supersede), agent().handle_request(supersede))
        [staged] = [result for result in responses if result.get("status") == "qa_requested"]
        assert sum(result.get("error_code") == "qa_handoff_trigger_conflict" for result in responses) == 1
        new_trigger = staged["qa_trigger_event_id"]
        assert new_trigger != current_trigger
        event_ids_before_replay = len(requests)
        assert await agent().handle_event(_qa_result("FAIL", trigger_id=current_trigger)) == []
        assert len(requests) == event_ids_before_replay

        recovered = _qa_result(trigger_id=new_trigger)
        assert await agent().handle_event(recovered) == []
        assert await agent().handle_event(recovered) == []
        state = await agent().handle_request(status_request)
        assert state["status"] == "completed" and state["retry_count"] == 0
        assert state["workflow_id"] == "qa-delivery-workflow"
        assert state["qa_handoff"]["head_sha"] == _HEAD
        assert state["qa_handoff"]["supersession"] == {
            "superseded_qa_trigger_event_id": current_trigger, "reason": reason,
        }
        assert state["qa_handoff"]["accepted_result"]["run_id"] == recovered.payload["run_id"]
        _, outbox = await _read_state(database)
        assert len(outbox) == 3
        [renewed] = [row for row in outbox if row.event_id == new_trigger]
        assert renewed.event_type == EventTypes.QA_RUN_REQUESTED
        assert renewed.payload["superseded_qa_trigger_event_id"] == current_trigger
        assert renewed.payload["reason"] == reason
        assert renewed.payload["commit_sha"] == _HEAD
        assert [row.event_type for row in outbox].count(EventTypes.DEV_TASK_COMPLETED) == 1
        notifier.notify_task_completed.assert_awaited_once()
        notifier.notify_task_failed.assert_not_awaited()
    finally:
        await gitlab.close()


async def test_postgres_missing_gitlab_records_recovery_for_only_current_callback(dev_database, gitlab_mr_http):
    database, _ = dev_database
    base_url, mr, requests = gitlab_mr_http
    gitlab = GitLabClient(base_url, "synthetic-private-token", _PROJECT)
    mr["sha"] = _HEAD
    await _seed_reviewing_task(database, ready=False)
    notifier = AsyncMock(spec=DevNotifier)
    initial = _agent(database, notifier, gitlab=gitlab)
    without_verifier = _agent(database, notifier)
    without_verifier._gitlab_client = None
    refresh = {"action": "refresh_qa_handoff", "task_id": "qa-delivery-task"}
    status_request = {"action": "get_task_status", "wp_id": 42}
    try:
        first = await initial.handle_request(refresh)
        first_trigger = first["qa_trigger_event_id"]
        refresh["expected_qa_trigger_event_id"] = first_trigger
        current = _qa_result(trigger_id=first_trigger)
        wrong_agent = Event.create(
            event_type=current.event_type, source_agent=current.source_agent,
            payload={**current.payload, "agent_name": "qa-agent"},
        )
        for invalid in (
            _qa_result(), wrong_agent, _qa_result(trigger_id=first_trigger, runtime_target="agents/qa_agent"),
            _qa_result(trigger_id=first_trigger, head=_NEW_HEAD),
            _qa_result(trigger_id=first_trigger, project_id=81),
            _qa_result(trigger_id=first_trigger, mr_iid=8),
        ):
            assert await without_verifier.handle_event(invalid) == []
        assert "recovery_reason" not in (await without_verifier.handle_request(status_request))["qa_handoff"]
        assert await without_verifier.handle_event(current) == []
        assert await without_verifier.handle_event(current) == []
        held = await _agent(database, notifier).handle_request(status_request)
        assert held["status"] == "reviewing" and held["retry_count"] == 0
        assert held["qa_handoff"]["recovery_reason"] == "gitlab_mr_unavailable"
        assert "accepted_result" not in held["qa_handoff"]
        assert len(requests) == 1
        assert len((await _read_state(database))[1]) == 1

        restored = _agent(database, notifier, gitlab=gitlab)
        second = await restored.handle_request(refresh)
        new_trigger = second["qa_trigger_event_id"]
        assert new_trigger != first_trigger
        assert await restored.handle_event(current) == []
        recovered = _qa_result(trigger_id=new_trigger)
        assert await restored.handle_event(recovered) == []
        assert await restored.handle_event(recovered) == []
        accepted = await restored.handle_request(status_request)
        assert accepted["status"] == "completed" and accepted["retry_count"] == 0
        assert accepted["workflow_id"] == held["workflow_id"]
        assert accepted["qa_handoff"]["accepted_result"]["run_id"] == recovered.payload["run_id"]
        assert len(requests) == 3
        assert len((await _read_state(database))[1]) == 3
        notifier.notify_task_completed.assert_awaited_once()
        notifier.notify_task_failed.assert_not_awaited()
    finally:
        await gitlab.close()


@pytest.fixture
def forge_workflow_http():
    """Record each Forge POST and allow the reply to fail after its effect."""
    workflows = {}
    requests = []
    fault = {"operation": ""}

    class Handler(BaseHTTPRequestHandler):
        def reply(self, body, status=200):
            raw = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            requests.append((self.command, self.path))
            if self.path == "/api/v1/workflows":
                plan = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                assert plan["name"] == "Native child fixture"
                workflow_id = f"forge-fixture-{len(workflows) + 1}"
                workflows[workflow_id] = {"id": workflow_id, "status": "draft"}
                operation = "create"
            else:
                workflow_id = self.path.split("/")[-2]
                workflows[workflow_id]["status"] = "running"
                operation = "run"
            status = 502 if fault["operation"] == operation else 200
            self.reply({"workflow": workflows[workflow_id]}, status)

        def do_GET(self):
            requests.append((self.command, self.path))
            workflow_id = self.path.split("/")[-2]
            self.reply({"workflow": workflows[workflow_id], "nodes": []})

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", workflows, requests, fault
        finally:
            server.shutdown()
            thread.join(timeout=2)


async def test_maximum_native_roster_uses_one_task_query_and_preserves_order(dev_database):
    from sqlalchemy import event as sql_event

    from agents.dev_agent.core.native_projection_use_case import NativeProjectionUseCase
    from agents.dev_agent.db.unit_of_work import SqlAlchemyDevUnitOfWorkFactory
    from shared.schemas.native_delivery import NativeChildProjectionRequest

    database, _ = dev_database
    factory = SqlAlchemyDevUnitOfWorkFactory(database)
    _, body = _native_intake()
    ids = list(range(200, 100, -1))
    selects = []

    def observe(_connection, _cursor, statement, _params, _context, _many):
        if statement.lstrip().upper().startswith("SELECT"):
            selects.append(statement)

    sql_event.listen(database.engine.sync_engine, "before_cursor_execute", observe)
    try:
        use_case = NativeProjectionUseCase(uow_factory=factory, result_collector_factory=lambda *_: None)
        result = await use_case.read(NativeChildProjectionRequest(**{**body, "child_wp_ids": ids}))
    finally:
        sql_event.remove(database.engine.sync_engine, "before_cursor_execute", observe)
    assert len(selects) == 1
    assert [row.child_wp_id for row in result.children] == ids
    assert all(row.status == "pending" and row.qa_receipt is None for row in result.children)


@pytest.mark.skipif(not os.environ.get("TEST_REDIS_URL"), reason="TEST_REDIS_URL must provide disposable Redis")
@pytest.mark.parametrize("release", ["pjm", "coordinator", "malformed-pjm"])
async def test_dev_broker_release_requires_pjm_and_valid_children(
    dev_database, forge_workflow_http, monkeypatch, release,
):
    from agents.dev_agent.adapters.agentforge_client import ForgeClient

    database, _ = dev_database
    forge_url, workflows, requests, _ = forge_workflow_http
    bus = EventBus(redis_url=os.environ["TEST_REDIS_URL"], queue_prefix=f"dev-release:{uuid4().hex}")
    dev = _agent(database, AsyncMock(spec=DevNotifier), bus=bus)
    dev._planner.plan = AsyncMock(return_value=WorkflowPlan.model_validate({
        "name": "Native child fixture", "nodes": [{"name": "verify", "config": {
            "tags": ["review", "acceptance"], "prompt": "Verify output and git push to dev/wp-42.",
        }}],
    }))
    dev._scanner = AsyncMock()
    dev._scanner.scan.return_value = SimpleNamespace(passed=True, issues=[])

    trace_id = generate_id("tr")
    task = {"id": 42, "title": "Preserve the report link", "estimated_hours": 1}
    payload = {"wp_id": 41, "tasks": [task]}
    if release == "coordinator":
        payload["instruction"] = "Preserve the report link."
    if release == "malformed-pjm":
        payload["tasks"].append({"title": "Update report help"})
    intake = Event.create(
        event_type=EventTypes.PM_TASKS_READY_FOR_DEV,
        source_agent="coordinator" if release == "coordinator" else "pjm-agent",
        payload=payload, trace_id=trace_id,
    )

    # Leaving the delivery pending simulates a consumer loss before acknowledgment.
    monkeypatch.setattr(bus, "_pending_claim_idle_ms", lambda: 0)

    async def deliver():
        async with asyncio.timeout(10), aclosing(bus.subscribe([intake.event_type], group="dev-agent")) as events:
            inbound = await anext(events)
            assert inbound == intake
            return await dev.handle_event(inbound)

    await bus.connect()
    dev._forge = ForgeClient(forge_url, "synthetic-forge-token")
    try:
        assert await bus.publish(intake)
        produced = await deliver()
        assert await bus.get_pending_count(intake.event_type, "dev-agent") == 1
        replayed = await deliver()
        async with database.session() as session:
            task_ids = list(await session.scalars(select(DevAgentTask.wp_id).order_by(DevAgentTask.wp_id)))
            logs = list(await session.scalars(select(DevAgentWorkflowLog)))
        planned_ids = [call.args[0].wp_id for call in dev._planner.plan.await_args_list]
        if release == "pjm":
            [created] = produced
            assert created.event_type == EventTypes.DEV_WORKFLOW_CREATED
            assert created.metadata.trace_id == trace_id
            assert task_ids == planned_ids == [42]
            assert len(logs) == 2
            assert {row.workflow_json["metadata"]["trace_id"] for row in logs} == {trace_id}
            assert requests == [("POST", "/api/v1/workflows"), ("POST", "/api/v1/workflows/forge-fixture-1/run")]
            assert [workflow["status"] for workflow in workflows.values()] == ["running"]
        else:
            assert (task_ids, planned_ids, len(logs), requests, workflows, produced) == ([], [], 0, [], {}, [])
        assert replayed == []
    finally:
        keys = [key async for key in bus._redis.scan_iter(match=f"{bus.queue_prefix}:*")]
        if keys:
            await bus._redis.delete(*keys)
        await bus.disconnect()
        await dev._forge.close()


def _native_intake(*, title="Preserve the report link"):
    context = {
        "company_id": "cmp_fixture", "requirement_id": "req_fixture", "requirement_hash": "a" * 64,
        "goal_id": "goal_fixture", "work_item_id": "work_fixture", "delivery_run_id": "run_delivery_fixture",
        "trace_id": "tr_native_fixture", "handoff_event_id": "evt_" + "f" * 26, "project_id": 9,
        "wbs_approval_id": "apr_wbs_fixture",
        "native_intake": {"control_plane_run_id": "run_intake_fixture", "native_request_hash": "b" * 64},
    }
    event = Event.create(
        event_type=EventTypes.PM_TASKS_READY_FOR_DEV, source_agent="pjm-agent", trace_id=context["trace_id"],
        payload={"wp_id": 41, "delivery_context": context, "tasks": [{"id": 42, "title": title}]},
    )
    return event, {
        "delivery_context": context, "parent_wp_id": 41,
        "dev_handoff_event_id": event.event_id, "child_wp_ids": [42],
    }


@pytest.mark.skipif(not os.environ.get("TEST_REDIS_URL"), reason="TEST_REDIS_URL must provide disposable Redis")
@pytest.mark.parametrize("lost_reply", ["create", "run"])
async def test_native_dev_broker_restart_and_forge_checkpoint(
    dev_database, gitlab_mr_http, forge_workflow_http, monkeypatch, lost_reply,
):
    from httpx import ASGITransport, AsyncClient

    from agents.dev_agent.adapters.agentforge_client import ForgeClient
    from agents.dev_agent.app import main as dev_app

    database, _ = dev_database
    forge_url, workflows, requests, fault = forge_workflow_http
    fault["operation"] = lost_reply
    forge = ForgeClient(forge_url, "synthetic-forge-token")
    gitlab_url, mr, _ = gitlab_mr_http
    mr["sha"] = _HEAD
    gitlab = GitLabClient(gitlab_url, "synthetic-gitlab-token", _PROJECT)
    bus = EventBus(redis_url=os.environ["TEST_REDIS_URL"], queue_prefix=f"native-dev:{uuid4().hex}")
    await bus.connect()
    notifier = AsyncMock(spec=DevNotifier)
    intake, query = _native_intake()
    status_request = {"action": "get_task_status", "wp_id": 42}

    def new_agent():
        dev = _agent(database, notifier, gitlab=gitlab, bus=bus)
        dev._forge = forge
        dev._planner.plan = AsyncMock(side_effect=lambda *_: WorkflowPlan.model_validate({
            "name": "Native child fixture", "nodes": [{"name": "verify", "config": {
                "tags": ["review", "acceptance"], "prompt": "Verify output and git push to dev/wp-42.",
            }}],
        }))
        dev._scanner = AsyncMock()
        dev._scanner.scan.return_value = SimpleNamespace(passed=True, issues=[])
        return dev

    async def publish_and_ack(event):
        key = bus._processed_event_key("dev-agent", event.event_id)
        await bus._redis.delete(key)
        assert await bus.publish(event)
        async with asyncio.timeout(10):
            while not await bus._redis.exists(key):
                await asyncio.sleep(.02)

    @asynccontextmanager
    async def start_agent():
        runtime = AgentRuntime(new_agent())
        await runtime.startup()
        previous_runtime = dev_app.app.state.runtime
        dev_app.app.state.runtime = runtime
        try:
            runtime.start_event_loop()
            yield runtime.agent
        finally:
            dev_app.app.state.runtime = previous_runtime
            await runtime.shutdown()

    async def inspect(client, body=query):
        response = await client.post("/api/v1/dev/native-delivery/children", json=body,
                                     headers={"X-Internal-Key": "synthetic-internal-key"})
        assert response.status_code == 200
        return response.json()["children"]

    monkeypatch.setattr(dev_app, "db_manager", database)
    monkeypatch.setattr(dev_app, "_forge_client", forge)
    monkeypatch.setattr(dev_app, "_gitlab_client", gitlab)
    monkeypatch.setattr(settings, "dev_max_concurrent_workflows", 1)
    monkeypatch.setattr(settings, "native_executor_enabled", True)
    monkeypatch.setattr(settings, "delivery_handoff_enabled", True)
    monkeypatch.setattr(
        "agents.dev_agent.service.agent.authorize_native_child", AsyncMock(return_value=True),
    )
    monkeypatch.setattr(settings, "internal_service_key", "synthetic-internal-key")
    try:
        async with AsyncClient(transport=ASGITransport(app=dev_app.app), base_url="http://dev") as client:
            async with start_agent() as first:
                denied = await client.post("/api/v1/dev/native-delivery/children", json=query)
                assert denied.status_code == 401
                assert (await inspect(client))[0]["status"] == "pending"
                await publish_and_ack(intake)
                await publish_and_ack(intake)
                initial = await first.handle_request(status_request)
                assert initial["status"] == "pending"
                conflicting = Event.create(
                    event_type=intake.event_type, source_agent=intake.source_agent, trace_id=intake.metadata.trace_id,
                    payload={**intake.payload, "delivery_context": {**query["delivery_context"], "project_id": 8},
                             "tasks": [{"id": 40, "title": "Different task"}, *intake.payload["tasks"]]},
                )
                await publish_and_ack(conflicting)
                collision = await inspect(client, {**query, "dev_handoff_event_id": conflicting.event_id,
                    "delivery_context": conflicting.payload["delivery_context"], "child_wp_ids": [42, 40]})
                assert [row["status"] for row in collision] == ["conflict", "pending"]
                await dev_app._reconcile()
                if lost_reply == "run":
                    await dev_app._reconcile()
                held = (await inspect(client))[0]
                assert held["status"] == "reconciliation_required" and held["qa_receipt"] is None
                assert held["cost"] == {"status": "unknown"}

            fault["operation"] = ""
            async with start_agent() as restarted:
                await publish_and_ack(intake)
                with monkeypatch.context() as disabled:
                    disabled.setattr(settings, "native_executor_enabled", False)
                    await asyncio.gather(
                        restarted.reconcile_native_dispatch(), restarted.reconcile_native_dispatch(),
                    )
                if lost_reply == "create":
                    assert (await inspect(client))[0] == held
                    assert requests == [("POST", "/api/v1/workflows")]
                    return
                started = await restarted.handle_request(status_request)
                assert started["status"] == "executing" and started["task_id"] == initial["task_id"]
                assert requests.count(("POST", "/api/v1/workflows/forge-fixture-1/run")) == 1

                from agents.dev_agent.core.domain.lifecycle.task_lifecycle import PLANNING
                from agents.dev_agent.db.task_store import SqlAlchemyDevTaskStore

                async with database.session() as session:
                    store = SqlAlchemyDevTaskStore(session)
                    assert not await store.mark_polled(
                        started["task_id"], polled_at=datetime.now(UTC), expected_status=PLANNING,
                    )
                    assert (await store.get_by_id(started["task_id"])).last_polled_at is None

                async def complete(workflow_id):
                    workflows[workflow_id]["status"] = "completed"
                    async with database.session() as session:
                        task = await session.get(DevAgentTask, started["task_id"])
                        task.workflow_started_at = datetime.now(UTC) - timedelta(minutes=1)
                    await dev_app._reconcile()
                    task_status = await restarted.handle_request(status_request)
                    assert task_status["status"] == "reviewing", (task_status, requests)
                    return task_status["qa_handoff"]["qa_trigger_event_id"]

                first_trigger = await complete("forge-fixture-1")
                await publish_and_ack(_qa_result("FAIL", trigger_id=first_trigger))
                assert (await inspect(client))[0]["status"] == "planning"
                await dev_app._reconcile()
                first_tick = await restarted.handle_request(status_request)
                assert first_tick["native_dispatch"]["phase"] == "created", first_tick
                await dev_app._reconcile()
                reworked = await restarted.handle_request(status_request)
                assert reworked["status"] == "executing", (reworked, requests)
                assert reworked["workflow_id"] == "forge-fixture-2"
                mr["sha"] = _NEW_HEAD
                second_trigger = await complete("forge-fixture-2")
                assert second_trigger != first_trigger
                await publish_and_ack(_qa_result("PASS", trigger_id=first_trigger))
                assert (await inspect(client))[0]["qa_receipt"] is None
                result = _qa_result("PASS", head=_NEW_HEAD, trigger_id=second_trigger)
                await publish_and_ack(result)
                await publish_and_ack(result)
                completed = (await inspect(client))[0]
                assert completed["status"] == "completed" and completed["workflow_id"] == "forge-fixture-2"
                assert completed["qa_receipt"]["run_id"] == result.payload["run_id"]
                assert completed["qa_receipt"]["source_evidence"] == result.payload["source_evidence"]
                assert completed["forge_source_provenance"] == "unverified"
                mr["sha"] = _HEAD
                stale = (await inspect(client))[0]
                assert stale["status"] == "reconciliation_required" and stale["qa_receipt"] is None
                assert requests.count(("POST", "/api/v1/workflows")) == 2
                notifier.notify_task_completed.assert_awaited_once()
    finally:
        for key in await bus._redis.keys(f"{bus.queue_prefix}:*"):
            await bus._redis.delete(key)
        await bus.disconnect()
        await forge.close()
        await gitlab.close()


async def test_native_high_risk_uses_only_human_approval_for_the_current_plan(
    dev_database, forge_workflow_http, monkeypatch,
):
    from agents.dev_agent.adapters.agentforge_client import ForgeClient
    from agents.dev_agent.app import main as dev_app
    from shared.control_plane import ApprovalGateService
    from shared.control_plane.tables import (
        AgentRunTable,
        ApprovalRequestTable,
        CompanyContextTable,
        ControlPlaneBase,
        GoalTable,
        WorkItemTable,
    )

    database, _ = dev_database
    async with database.engine.begin() as connection:
        await connection.run_sync(ControlPlaneBase.metadata.create_all)
    intake, _ = _native_intake(title="Review middleware access rules")
    context = intake.payload["delivery_context"]
    company, goal, work, run = (context[name] for name in ("company_id", "goal_id", "work_item_id", "delivery_run_id"))
    async with database.session() as session:
        for row in (
            CompanyContextTable(company_id=company, name="Synthetic company"),
            GoalTable(goal_id=goal, company_id=company, title="Synthetic goal"),
            WorkItemTable(work_item_id=work, goal_id=goal, company_id=company, title="Synthetic work"),
            AgentRunTable(run_id=run, goal_id=goal, work_item_id=work, company_id=company, agent_id="pjm-agent"),
            ApprovalRequestTable(approval_id=context["wbs_approval_id"], company_id=company, category="technical",
                                 status="approved", requested_by="agent:pjm-agent", source_agent_id="pjm-agent",
                                 proposed_action="Commit the WBS", reason="Synthetic review", risk="Synthetic",
                                 rollback_note="Synthetic rollback"),
        ):
            session.add(row)
            await session.flush()

    forge_url, _, requests, _ = forge_workflow_http
    forge = ForgeClient(forge_url, "synthetic-forge-token")
    monkeypatch.setattr(settings, "native_executor_enabled", True)
    monkeypatch.setattr(settings, "delivery_handoff_enabled", True)
    monkeypatch.setattr(
        "agents.dev_agent.service.agent.authorize_native_child", AsyncMock(return_value=True),
    )
    dev = _agent(database, AsyncMock(spec=DevNotifier))
    dev._forge = forge
    dev._planner.plan = AsyncMock(return_value=WorkflowPlan.model_validate({
        "name": "Native child fixture", "nodes": [{"name": "verify", "config": {
            "tags": ["review", "acceptance"], "prompt": "Verify output and git push to dev/wp-42.",
        }}],
    }))
    dev._approval_gate = ApprovalGateService(
        source_agent_id="dev-agent", session_provider=database.session, enabled=True, enforced=True,
    )
    monkeypatch.setattr(dev_app, "db_manager", database)
    monkeypatch.setattr(dev_app, "_forge_client", forge)
    monkeypatch.setattr(dev_app, "_get_agent", lambda: dev)
    request = {"action": "get_task_status", "wp_id": 42}
    try:
        assert await dev.handle_event(intake) == []
        await dev_app._reconcile()
        stop = await dev.handle_request(request)
        assert stop["status"] == "awaiting_approval"
        checkpoint = stop["native_dispatch"]
        approval_id = checkpoint["approval_id"]
        task_id = stop["task_id"]
        async with database.session() as session:
            row = await session.get(ApprovalRequestTable, approval_id)
            assert (row.run_id, row.work_item_id, row.goal_id) == (run, work, goal)
            assert row.category == "technical" and row.source_agent_id == "dev-agent"
            assert f"dev_task:{task_id}" in row.affected_resources
            assert row.artifact_links == [f"sha256:{checkpoint['plan_hash']}"]
        approve = {"action": "approve_workflow", "task_id": task_id, "approved_by": "synthetic-operator"}
        wrong = await dev.handle_request({**approve, "approval_id": context["wbs_approval_id"]})
        assert wrong["error_code"] == "control_plane_approval_required"
        pending = await dev.handle_request(approve)
        assert pending["error_code"] == "control_plane_approval_required"
        await dev.reconcile_native_dispatch()
        assert requests == []
        await dev._approval_gate.approve_for_sensitive_action(approval_id, resolved_by="synthetic-reviewer")
        async with database.session() as session:
            rows = list(await session.scalars(select(DevAgentWorkflowLog).where(DevAgentWorkflowLog.task_id == task_id)))
            [plan] = [row for row in rows if "nodes" in row.workflow_json]
            original = plan.workflow_json
            plan.workflow_json = {**original, "description": "Changed after approval"}
        await dev.reconcile_native_dispatch()
        assert requests == []
        async with database.session() as session:
            row = await session.get(DevAgentWorkflowLog, plan.id)
            row.workflow_json = original
        async with database.session() as session:
            approval = await session.get(ApprovalRequestTable, approval_id)
            original_action = approval.proposed_action
            approval.proposed_action = "Changed technical action"
        await dev.reconcile_native_dispatch()
        assert requests == []
        async with database.session() as session:
            approval = await session.get(ApprovalRequestTable, approval_id)
            approval.proposed_action = original_action
        await dev.reconcile_native_dispatch()
        assert requests == [("POST", "/api/v1/workflows")]
        async with database.session() as session:
            approval = await session.get(ApprovalRequestTable, approval_id)
            original_expiry = approval.expires_at
            approval.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await dev.reconcile_native_dispatch()
        assert requests == [("POST", "/api/v1/workflows")]
        async with database.session() as session:
            approval = await session.get(ApprovalRequestTable, approval_id)
            approval.expires_at = original_expiry
        authority = dev._application._native_authority
        authority.return_value = False
        await dev.reconcile_native_dispatch()
        assert requests == [("POST", "/api/v1/workflows")]
        authority.return_value = True
        await dev.reconcile_native_dispatch()
        assert (await dev.handle_request(request))["status"] == "executing"
        assert requests == [("POST", "/api/v1/workflows"), ("POST", "/api/v1/workflows/forge-fixture-1/run")]
    finally:
        await forge.close()


async def test_native_dispatch_rotates_indeterminate_provider_rows(dev_database):
    from agents.dev_agent.core.domain.native_delivery import NativeChild, NativeDispatch
    from agents.dev_agent.core.native_dispatch_use_case import NativeDispatchUseCase
    from agents.dev_agent.core.workflow_execution_use_cases import workflow_plan_hash
    from agents.dev_agent.db.unit_of_work import SqlAlchemyDevSessionUnitOfWorkFactory

    database, _ = dev_database
    event, _ = _native_intake(title="Native fairness test")
    plan = WorkflowPlan.model_validate({
        "name": "Native child fixture", "nodes": [{"name": "verify", "config": {}}],
    })
    now = datetime.now(UTC)
    async with database.session() as session:
        for i in range(21):
            wp_id = 100 + i
            child = NativeChild.model_validate({
                **event.payload["delivery_context"], "parent_wp_id": event.payload["wp_id"],
                "child_wp_id": wp_id, "dev_handoff_event_id": event.event_id,
            })
            dispatch = NativeDispatch(
                attempt=0, plan_hash=workflow_plan_hash(plan),
                phase="starting" if i < 20 else "ready",
                workflow_id=f"wf_{wp_id}" if i < 20 else None,
            )
            task_id = f"task_{wp_id}"
            started_at = now - timedelta(minutes=21 - i)
            session.add(DevAgentTask(
                id=task_id, wp_id=wp_id, status="planning", risk_level="LOW",
                task_title="Dispatch fairness", native_child=child.model_dump(),
                native_dispatch=dispatch.model_dump(), retry_count=0, updated_at=started_at,
            ))
            await session.flush()
            session.add_all([
                DevAgentWorkflowLog(
                    id=f"log_input_{wp_id}", task_id=task_id,
                    workflow_json={"task_input": {}, "native_task_hash": "a" * 64},
                    created_at=started_at,
                ),
                DevAgentWorkflowLog(
                    id=f"log_plan_{wp_id}", task_id=task_id,
                    workflow_json=plan.model_dump(mode="json"), created_at=now,
                ),
            ])
    provider = AsyncMock()
    provider.get_status.side_effect = [
        {"workflow": {"id": f"wf_{100+i}", "status": "created"}} if i % 2 else OSError()
        for i in range(40)
    ]
    provider.create_workflow.return_value = "wf_ready"
    check = AsyncMock(return_value=True)
    reconcile = NativeDispatchUseCase(
        uow_factory=SqlAlchemyDevSessionUnitOfWorkFactory(database), forge=provider,
        approvals=AsyncMock(), native_authority=check,
    )
    await reconcile.reconcile()
    assert provider.get_status.await_count == 20
    provider.create_workflow.assert_not_awaited()
    check.assert_not_awaited()
    await reconcile.reconcile()
    provider.create_workflow.assert_awaited_once()
    check.assert_awaited_once()
    provider.run_workflow.assert_not_awaited()
