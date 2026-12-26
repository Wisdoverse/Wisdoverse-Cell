"""Tests for ControlPlanePlugin runtime ledger integration."""

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager, nullcontext
from itertools import product
from types import SimpleNamespace
from typing import AsyncGenerator
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from shared.app.plugins import control_plane
from shared.app.plugins.control_plane import ControlPlanePlugin
from shared.control_plane.agent_catalog import ORGANIZATION_ROLE_TEMPLATES, RUNTIME_MODULES
from shared.control_plane.context import (
    ControlPlaneRunContext,
    get_current_run_context,
    reset_current_run_context,
    set_current_run_context,
)
from shared.control_plane.domain.agent_run import InvalidAgentRunTransitionError
from shared.control_plane.models import AgentRun, AgentRunStatus, CompanyContext
from shared.control_plane.runtime_plugin_store import SqlAlchemyControlPlaneRuntimePluginStore
from shared.control_plane.runtime_plugin_use_cases import (
    cancel_event_run,
    complete_event_run,
    fail_event_run,
    start_event_run,
)
from shared.control_plane.tables import (
    AgentRoleTable,
    AgentRunTable,
    ArtifactTable,
    AuditEventTable,
    ControlPlaneEventOutboxTable,
)
from shared.schemas.agent import BaseAgent
from shared.schemas.event import Event, EventTypes
from tests.control_plane.test_execution_governance import (
    _postgres_schema_factory,
    _wait_for_transaction_lock,
)

_TERMINAL_ACTIONS = {
    AgentRunStatus.SUCCEEDED: EventTypes.AGENT_RUN_SUCCEEDED,
    AgentRunStatus.FAILED: EventTypes.AGENT_RUN_FAILED,
    AgentRunStatus.CANCELLED: "agent_run.cancelled",
}


class RecordingAgent(BaseAgent):
    def __init__(self):
        super().__init__(
            agent_id="recording-agent",
            agent_name="Recording Agent",
            subscribed_events=["work.execute"],
            published_events=["work.done"],
        )

    async def handle_event(self, event: Event) -> list[Event]:
        run_context = get_current_run_context()
        return [
            self.create_event(
                "work.done",
                {
                    "company_id": event.payload.get("company_id"),
                    "ok": True,
                    "run_id": run_context.run_id if run_context else None,
                },
                trace_id=event.metadata.trace_id,
            )
        ]

    async def handle_request(self, request: dict) -> dict:
        return {"ok": True}


class FailingAgent(RecordingAgent):
    async def handle_event(self, event: Event) -> list[Event]:
        raise RuntimeError("handler exploded")


def _session_provider(db_session: AsyncSession):
    @asynccontextmanager
    async def _provider() -> AsyncGenerator[AsyncSession, None]:
        yield db_session
        await db_session.flush()

    return _provider


async def _ledger(db_session: AsyncSession):
    # Read persisted values independently of the session's ORM identity map.
    return {
        name: (await db_session.execute(select(table.__table__).order_by(*order))).mappings().all()
        for name, table, order in (
            ("runs", AgentRunTable, (AgentRunTable.run_id,)),
            (
                "audits",
                AuditEventTable,
                (AuditEventTable.created_at, AuditEventTable.audit_event_id),
            ),
            ("artifacts", ArtifactTable, (ArtifactTable.artifact_id,)),
            ("outbox", ControlPlaneEventOutboxTable, (ControlPlaneEventOutboxTable.event_id,)),
        )
    }


def _assert_finalized(ledger, failed: bool):
    return _assert_terminal(ledger, AgentRunStatus.FAILED if failed else AgentRunStatus.SUCCEEDED)


def _assert_terminal(ledger, status: AgentRunStatus):
    [run] = ledger["runs"]
    assert run["status"] == status
    assert run["completed_at"] is not None
    assert run["completed_at"] >= run["started_at"]
    if status is AgentRunStatus.CANCELLED:
        assert run["error_category"] == "cancelled"
        assert run["last_successful_step"] == "handler_started"
        assert run["error_message"] is None
        assert run["output_events"] == []
    assert [audit["action"] for audit in ledger["audits"]] == [
        EventTypes.AGENT_RUN_STARTED,
        _TERMINAL_ACTIONS[status],
        EventTypes.ARTIFACT_CREATED,
    ]
    assert ledger["audits"][1]["target_id"] == run["run_id"]
    assert {audit["run_id"] for audit in ledger["audits"]} == {run["run_id"]}
    assert {audit["trace_id"] for audit in ledger["audits"]} == {run["trace_id"]}
    [artifact] = ledger["artifacts"]
    assert artifact["run_id"] == run["run_id"]
    assert artifact["artifact_type"] == "run_walkthrough"
    metadata = artifact["metadata"]
    assert metadata["generated_by"] == "control_plane_runtime_plugin"
    evidence = metadata["evidence"]
    encoded = json.dumps(evidence, ensure_ascii=False, sort_keys=True, default=str)
    assert artifact["content_hash"] == hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    assert evidence["status"] == run["status"]
    assert evidence["events"]["input_event_id"] == run["trigger_event_id"]
    assert evidence["events"]["output_event_ids"] == [
        event["event_id"] for event in run["output_events"]
    ]
    assert evidence["error_category"] == run["error_category"]
    [artifact_event] = ledger["outbox"]
    assert artifact_event["event_type"] == EventTypes.ARTIFACT_CREATED
    assert artifact_event["status"] == "pending"
    assert artifact_event["trace_id"] == run["trace_id"]
    assert artifact_event["payload"]["target_id"] == artifact["artifact_id"]
    assert artifact_event["payload"]["run_id"] == run["run_id"]
    return run


async def _roles(db_session: AsyncSession) -> list[AgentRoleTable]:
    result = await db_session.execute(select(AgentRoleTable))
    return list(result.scalars().all())


def _work_event() -> Event:
    return Event.create(
        event_type="work.execute",
        source_agent="test",
        payload={"company_id": "cmp_test", "task": "build ledger"},
        trace_id="trace_work",
    )


async def _finish_event_run(
    store: SqlAlchemyControlPlaneRuntimePluginStore,
    run_id: str,
    event: Event,
    status: AgentRunStatus,
    *,
    error: Exception | None = None,
) -> bool:
    if status is AgentRunStatus.CANCELLED:
        return await cancel_event_run(store, run_id=run_id, event=event)
    if status is AgentRunStatus.FAILED:
        return await fail_event_run(
            store,
            run_id=run_id,
            agent_id="recording-agent",
            event=event,
            error=error if error is not None else RuntimeError("handler failed"),
            default_company_id="cmp_test",
        )
    assert status is AgentRunStatus.SUCCEEDED
    return await complete_event_run(
        store, run_id=run_id, agent_id="recording-agent", event=event, output_events=[]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("handler_fails", [False, True], ids=["complete", "fail"])
@pytest.mark.parametrize(
    ("prior_status", "fail_closed"),
    [
        *(pytest.param(status, True, id=status.value) for status in AgentRunStatus),
        pytest.param(None, True, id="missing"),
        pytest.param(AgentRunStatus.FAILED, False, id="terminal-fail-open"),
    ],
)
async def test_event_run_finalization_respects_prior_state(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    prior_status: AgentRunStatus | None,
    fail_closed: bool,
    handler_fails: bool,
):
    agent = FailingAgent() if handler_fails else RecordingAgent()
    original_handler = agent.handle_event
    before = None
    run_id = None

    async def handle_after_intervening_write(event: Event) -> list[Event]:
        nonlocal before, run_id
        context = get_current_run_context()
        assert context is not None
        run_id = context.run_id
        run = await db_session.get(AgentRunTable, run_id)
        assert run is not None and run.status == AgentRunStatus.RUNNING
        if prior_status is None:
            await db_session.execute(
                delete(AuditEventTable).where(AuditEventTable.run_id == run_id)
            )
            await db_session.delete(run)
        else:
            run.cost_usd = 1.25
            run.input_tokens = 13
            run.output_tokens = 8
            run.metadata_json = {"checkpoint": "prior writer"}
            if prior_status is AgentRunStatus.FAILED:
                assert await _finish_event_run(
                    SqlAlchemyControlPlaneRuntimePluginStore(db_session),
                    run_id,
                    event,
                    prior_status,
                    error=ValueError("prior handler failed"),
                )
            else:
                run.status = prior_status.value
                if prior_status not in {AgentRunStatus.PENDING, AgentRunStatus.RUNNING}:
                    run.completed_at = run.started_at
                    run.output_events = [{"event_type": "work.prior_result"}]
                    run.last_successful_step = "prior_handler"
        await db_session.flush()
        before = await _ledger(db_session)
        return await original_handler(event)

    monkeypatch.setattr(agent, "handle_event", handle_after_intervening_write)
    wrapped = ControlPlanePlugin(
        session_provider=_session_provider(db_session),
        default_company_id="cmp_test",
        fail_closed=fail_closed,
    ).wrap_agent(agent)
    event = _work_event()

    can_finish = prior_status is AgentRunStatus.RUNNING or (
        handler_fails and prior_status is AgentRunStatus.PENDING
    )
    raises_transition_error = prior_status is not None and not can_finish and fail_closed
    if raises_transition_error:
        expected = pytest.raises(InvalidAgentRunTransitionError)
    elif handler_fails:
        expected = pytest.raises(RuntimeError, match="handler exploded")
    else:
        expected = nullcontext()

    with expected:
        output_events = await wrapped.handle_event(event)

    assert before is not None and run_id is not None
    assert get_current_run_context() is None
    if not handler_fails and not raises_transition_error:
        [output] = output_events
        assert output.event_type == "work.done"
        assert output.metadata.trace_id == event.metadata.trace_id
        assert output.payload == {"company_id": "cmp_test", "ok": True, "run_id": run_id}

    after = await _ledger(db_session)
    if not can_finish:
        assert after == before
        return

    run = _assert_finalized(after, handler_fails)
    assert after["audits"][:1] == before["audits"]
    expected_run = dict(before["runs"][0], status=run["status"], completed_at=run["completed_at"])
    if handler_fails:
        [persisted_event] = run["output_events"]
        output = Event.model_validate(persisted_event)
        assert output.event_type == EventTypes.AGENT_RUN_FAILED
        assert output.metadata.trace_id == event.metadata.trace_id
        assert output.payload == {
            "company_id": "cmp_test",
            "run_id": run_id,
            "status": "failed",
            "error_category": "RuntimeError",
            "error_message": "handler exploded",
        }
        expected_run.update(
            error_category="RuntimeError",
            error_message="handler exploded",
            last_successful_step="handler_started",
        )
    assert run == dict(expected_run, output_events=[output.model_dump(mode="json")])
    assert run["agent_id"] == agent.agent_id
    assert run["trace_id"] == event.metadata.trace_id
    assert run["trigger_event_id"] == event.event_id
    assert run["input_event"] == event.model_dump(mode="json")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fault", "fail_closed"),
    [
        pytest.param(None, False, id="recorded"),
        pytest.param("cancel", False, id="recording-failure-fail-open"),
        pytest.param("cancel", True, id="recording-failure-fail-closed"),
        pytest.param("interrupt", True, id="recording-interrupted"),
        pytest.param("start", False, id="missing-context"),
    ],
)
async def test_foreground_cancellation_records_terminal_evidence(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    fault: str | None,
    fail_closed: bool,
):
    sessions = 0
    before = staged = None
    original_cancel = None
    cancellation_message = "private cancellation detail"
    interruption_message = "private interruption detail"
    task = asyncio.current_task()
    assert task is not None
    loop = asyncio.get_running_loop()
    logger = Mock()
    monkeypatch.setattr(control_plane, "logger", logger)

    @asynccontextmanager
    async def session_provider():
        nonlocal sessions, staged
        sessions += 1
        if sessions == 1 and fault == "start":
            raise RuntimeError("ledger start unavailable")
        async with db_session.begin():
            yield db_session
            if sessions == 2 and fault in ("cancel", "interrupt"):
                staged = await _ledger(db_session)
                if fault == "interrupt":
                    loop.call_soon(task.cancel, interruption_message)
                    await loop.create_future()
                raise RuntimeError("ledger commit interrupted")

    async def block_until_cancelled(event: Event) -> list[Event]:
        nonlocal before, original_cancel
        run_context = get_current_run_context()
        async with db_session.begin():
            before = await _ledger(db_session)
        if fault == "start":
            assert run_context is None
        else:
            [run] = before["runs"]
            assert run_context is not None and run_context.run_id == run["run_id"]
            assert run["status"] == "running"

        blocker: asyncio.Future[list[Event]] = loop.create_future()
        loop.call_soon(task.cancel, cancellation_message)
        try:
            return await blocker
        except asyncio.CancelledError as exc:
            original_cancel = exc
            raise

    agent = RecordingAgent()
    monkeypatch.setattr(agent, "handle_event", block_until_cancelled)
    options = {"fail_closed": True} if fail_closed else {}
    wrapped = ControlPlanePlugin(
        session_provider=session_provider,
        default_company_id="cmp_test",
        **options,
    ).wrap_agent(agent)
    event = _work_event()
    outer_context = ControlPlaneRunContext("cmp_test", "run_outer", "outer-agent")
    token = set_current_run_context(outer_context)
    try:
        with pytest.raises(asyncio.CancelledError) as raised:
            await wrapped.handle_event(event)
        assert raised.value is original_cancel
        assert raised.value.args == (cancellation_message,)
        assert get_current_run_context() is outer_context
    finally:
        reset_current_run_context(token)

    after = await _ledger(db_session)
    if fault == "start":
        assert sessions == 1
        assert not any(after.values())
        return

    finalized = after
    if fault in ("cancel", "interrupt"):
        assert sessions == 2
        assert staged is not None
        assert after == before
        finalized = staged

    assert before is not None
    run = _assert_terminal(finalized, AgentRunStatus.CANCELLED)
    assert run["run_id"] == before["runs"][0]["run_id"]
    assert run["trace_id"] == event.metadata.trace_id
    assert all(
        marker not in repr(dict(row))
        for rows in finalized.values()
        for row in rows
        for marker in (cancellation_message, interruption_message)
    )
    if fault in ("cancel", "interrupt"):
        logger.error.assert_called_once_with(
            "control_plane_run_cancel_record_failed",
            run_id=run["run_id"],
            error_type="CancelledError" if fault == "interrupt" else "RuntimeError",
        )


@pytest.mark.asyncio
async def test_postgres_event_run_finalization_serializes():
    async with _postgres_schema_factory("test_event_run_finalization") as factory:
        async with factory() as session:
            previous = await _ledger(session)

        for first_status, second_status, first_commits in product(
            _TERMINAL_ACTIONS, _TERMINAL_ACTIONS, (True, False)
        ):
            schedule = f"{first_status=}, {second_status=}, {first_commits=}"
            event = _work_event()
            async with factory.begin() as session:
                context = await start_event_run(
                    SqlAlchemyControlPlaneRuntimePluginStore(session),
                    agent_id="recording-agent",
                    event=event,
                    default_company_id="cmp_test",
                    default_company_name="Finalization test",
                )

            async with factory() as first, factory() as second:
                first_pid = await first.scalar(text("SELECT pg_backend_pid()"))
                second_pid = await second.scalar(text("SELECT pg_backend_pid()"))
                cached_run = await second.get(AgentRunTable, context.run_id)
                assert cached_run is not None and cached_run.status == AgentRunStatus.RUNNING
                assert await _finish_event_run(
                    SqlAlchemyControlPlaneRuntimePluginStore(first),
                    context.run_id,
                    event,
                    first_status,
                )
                first_ledger = await _ledger(first)
                competing = asyncio.create_task(
                    _finish_event_run(
                        SqlAlchemyControlPlaneRuntimePluginStore(second),
                        context.run_id,
                        event,
                        second_status,
                    )
                )
                winner = first_ledger
                try:
                    await _wait_for_transaction_lock(first, first_pid, second_pid)
                    assert cached_run in second
                    if first_commits:
                        await first.commit()
                        with pytest.raises(InvalidAgentRunTransitionError):
                            await asyncio.wait_for(competing, timeout=10)
                    else:
                        await first.rollback()
                        assert await asyncio.wait_for(competing, timeout=10), schedule
                        winner = await _ledger(second)
                        await second.commit()
                finally:
                    if not competing.done():
                        competing.cancel()
                        async with asyncio.timeout(10):
                            await asyncio.gather(competing, return_exceptions=True)

            async with factory() as session:
                after = await _ledger(session)

            assert after == winner, schedule
            new_rows = {
                name: [row for row in rows if row not in previous[name]]
                for name, rows in after.items()
            }
            _assert_terminal(new_rows, first_status if first_commits else second_status)
            if not first_commits:
                assert after["artifacts"] != first_ledger["artifacts"], schedule
            previous = after


@pytest.mark.asyncio
@pytest.mark.parametrize("status", _TERMINAL_ACTIONS, ids=["complete", "fail", "cancel"])
async def test_missing_event_run_leaves_late_insert_untouched(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, status: AgentRunStatus
):
    store = SqlAlchemyControlPlaneRuntimePluginStore(db_session)
    await store.create_company(CompanyContext(company_id="cmp_test", name="Late insert test"))
    run = AgentRun(
        company_id="cmp_test", agent_id="recording-agent", status=AgentRunStatus.CANCELLED
    )
    read = store.get_agent_run_for_update

    async def insert_after_miss(run_id: str) -> None:
        assert await read(run_id) is None
        await store.create_agent_run(run)
        return None

    update = AsyncMock(wraps=store.update_agent_run_status)
    monkeypatch.setattr(store, "get_agent_run_for_update", insert_after_miss)
    monkeypatch.setattr(store, "update_agent_run_status", update)
    assert await _finish_event_run(store, run.run_id, _work_event(), status) is False
    update.assert_not_awaited()
    ledger = await _ledger(db_session)
    [inserted] = ledger["runs"]
    assert inserted["status"] == AgentRunStatus.CANCELLED
    assert not any(ledger[name] for name in ("audits", "artifacts", "outbox"))


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_closed", [False, True], ids=["default-fail-open", "fail-closed"])
@pytest.mark.parametrize(
    ("fault_at_start", "handler_fails"),
    [
        pytest.param(True, False, id="start"),
        pytest.param(False, False, id="complete"),
        pytest.param(False, True, id="fail"),
    ],
)
@pytest.mark.parametrize("nested", [False, True])
async def test_control_plane_ledger_failure_policy(
    db_session: AsyncSession,
    fault_at_start: bool,
    handler_fails: bool,
    nested: bool,
    fail_closed: bool,
):
    before = await _ledger(db_session)
    staged = None
    sessions = 0

    @asynccontextmanager
    async def interrupted_provider():
        nonlocal sessions, before, staged
        sessions += 1
        if fault_at_start:
            raise RuntimeError("ledger start unavailable")
        async with db_session.begin_nested():
            if sessions == 2:
                before = await _ledger(db_session)
            yield db_session
            if sessions == 2:
                staged = await _ledger(db_session)
                raise RuntimeError("ledger commit interrupted")

    options = {"fail_closed": True} if fail_closed else {}
    agent = FailingAgent() if handler_fails else RecordingAgent()
    wrapped = ControlPlanePlugin(
        session_provider=interrupted_provider,
        default_company_id="cmp_test",
        **options,
    ).wrap_agent(agent)

    if fail_closed:
        message = "ledger start unavailable" if fault_at_start else "ledger commit interrupted"
        expected = pytest.raises(RuntimeError, match=message)
    elif handler_fails:
        expected = pytest.raises(RuntimeError, match="handler exploded")
    else:
        expected = nullcontext()

    outer = ControlPlaneRunContext("cmp_test", "run_outer", wrapped.agent_id) if nested else None
    token = set_current_run_context(outer)
    try:
        with expected:
            output_events = await wrapped.handle_event(_work_event())
        assert get_current_run_context() is outer
    finally:
        reset_current_run_context(token)

    assert sessions == (1 if fault_at_start else 2)
    if not fail_closed and not handler_fails:
        [output] = output_events
        assert output.event_type == "work.done"
        assert (output.payload["run_id"] is None) == fault_at_start
    if not fault_at_start:
        assert staged is not None
        _assert_finalized(staged, handler_fails)
    assert await _ledger(db_session) == before


@pytest.mark.asyncio
async def test_control_plane_plugin_bootstraps_core_role_agents(
    db_session: AsyncSession,
):
    plugin = ControlPlanePlugin(
        session_provider=_session_provider(db_session),
        default_company_id="cmp_plugin",
    )

    await plugin.startup(SimpleNamespace(agent_id="recording-agent"))
    await plugin.startup(SimpleNamespace(agent_id="recording-agent"))

    roles = await _roles(db_session)
    audits = (await _ledger(db_session))["audits"]
    expected_agent_ids = {template.agent_id for template in ORGANIZATION_ROLE_TEMPLATES} | {
        module.agent_id for module in RUNTIME_MODULES if module.frontend_managed
    }

    assert {role.agent_id for role in roles} == expected_agent_ids
    assert {role.adapter_type for role in roles} == {"builtin"}
    assert {audit["target_id"] for audit in audits} == expected_agent_ids
    assert len(audits) == len(expected_agent_ids)
