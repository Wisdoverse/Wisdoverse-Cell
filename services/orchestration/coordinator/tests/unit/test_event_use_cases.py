import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from services.orchestration.coordinator.core.event_use_cases import (
    CoordinatorEventUseCase,
)
from services.orchestration.coordinator.core.models import Decision
from services.orchestration.coordinator.db.in_memory_unit_of_work import (
    InMemoryCoordinatorUnitOfWork,
)
from shared.schemas.event import Event, EventTypes


def _scratchpad() -> MagicMock:
    scratchpad = MagicMock()
    scratchpad.read_incremental = AsyncMock(return_value="status ok")
    scratchpad.update = AsyncMock()
    scratchpad.should_compact = MagicMock(return_value=False)
    scratchpad.compact = AsyncMock()
    return scratchpad


def _state_store() -> MagicMock:
    state_store = MagicMock()
    state_store.update_agent_state = AsyncMock()
    state_store.get_agent_states = AsyncMock(
        return_value={
            "dev-agent": SimpleNamespace(
                model_dump=lambda: {
                    "agent_id": "dev-agent",
                    "status": "idle",
                }
            )
        }
    )
    state_store.get_pending_decisions = AsyncMock(return_value=[])
    state_store.persist = AsyncMock()
    return state_store


@pytest.mark.asyncio
async def test_progress_event_updates_state_without_thinking() -> None:
    scratchpad = _scratchpad()
    state_store = _state_store()
    thinker = AsyncMock(return_value=[])
    use_case = CoordinatorEventUseCase(
        scratchpad=scratchpad,
        state_store=state_store,
        thinker=thinker,
    )

    result = await use_case.handle(
        Event.create(
            event_type=EventTypes.TASK_PROGRESS,
            source_agent="dev-agent",
            payload={
                "task_id": "task_1",
                "agent_id": "dev-agent",
                "tool_use_count": 1,
                "llm_token_count": 10,
            },
        )
    )

    assert result == []
    state_store.update_agent_state.assert_awaited_once_with(
        "dev-agent",
        status="working",
        current_task="task_1",
    )
    scratchpad.read_incremental.assert_not_awaited()
    thinker.assert_not_awaited()
    state_store.persist.assert_not_awaited()


@pytest.mark.asyncio
async def test_command_event_builds_context_persists_and_emits_decision_events() -> None:
    scratchpad = _scratchpad()
    state_store = _state_store()
    decision = Decision(
        target_agent="requirement-manager",
        action="dispatch_task",
        task_id="task_1",
        instruction="Create PRD",
        workflow_id="wf_1",
    )
    thinker = AsyncMock(return_value=[decision])
    use_case = CoordinatorEventUseCase(
        scratchpad=scratchpad,
        state_store=state_store,
        thinker=thinker,
    )

    result = await use_case.handle(
        Event.create(
            event_type=EventTypes.COORDINATOR_COMMAND,
            source_agent="chat-agent",
            payload={
                "command_id": "cmd_1",
                "intent": "new feature",
                "original_message": "build it",
                "user_id": "u_1",
                "user_name": "Alice",
            },
            trace_id="trace_1",
        )
    )

    assert len(result) == 1
    assert result[0].event_type == EventTypes.COORDINATOR_DISPATCH
    assert result[0].metadata.trace_id == "trace_1"
    assert result[0].payload["target_agent"] == "requirement-manager"

    context = thinker.await_args.args[0]
    assert context["scratchpad"] == "status ok"
    assert context["incoming_event"]["kind"] == "command"
    assert context["incoming_event"]["data"]["command_id"] == "cmd_1"
    assert context["agent_states"]["dev-agent"]["status"] == "idle"
    scratchpad.update.assert_awaited_once()
    persisted = state_store.persist.await_args.args[0]
    assert persisted[0].trace_id == "trace_1"


@pytest.fixture
def dev_decision() -> Decision:
    return Decision(
        target_agent="dev-agent",
        action="dispatch_task",
        task_id="task_dev",
        instruction="Update report help",
        context={
            "wp_id": 902,
            "tasks": [{"id": 7712, "title": "Update report help"}],
        },
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event_type", "status"),
    [
        (EventTypes.PM_DECOMPOSE_COMPLETED, "pending"),
        (EventTypes.PM_DECOMPOSE_COMPLETED, "approved"),
        (EventTypes.PM_DECOMPOSE_COMPLETED, "writing"),
        (EventTypes.PM_DECOMPOSE_COMPLETED, "rejected"),
        (EventTypes.PM_DECOMPOSE_COMPLETED, "write_failed"),
        (EventTypes.PM_DECOMPOSE_COMPLETED, "failed"),
        (EventTypes.PM_DECOMPOSITION_FAILED, "decomposition-failed"),
        (EventTypes.PM_APPROVAL_TIMEOUT, "approval-timeout"),
    ],
)
async def test_pjm_status_is_observed_without_releasing_dev_work(
    event_type: str, status: str, dev_decision: Decision
) -> None:
    scratchpad = _scratchpad()
    scratchpad.should_compact.return_value = True
    state_store = _state_store()
    thinker = AsyncMock(return_value=[dev_decision])
    use_case = CoordinatorEventUseCase(
        scratchpad=scratchpad, state_store=state_store, thinker=thinker
    )
    payload = {
        "wp_id": 902,
        "status": status,
        "task_count": 1,
        "story_count": 1,
        "success": status == "approved",
    }

    event = Event.create(
        event_type=event_type,
        source_agent="pjm-agent",
        payload=payload,
        trace_id="trace_status",
    )
    result = await use_case.handle(event)
    await asyncio.sleep(0)

    thinker.assert_awaited_once()
    assert thinker.await_args.args[0]["incoming_event"] == {
        "kind": "event",
        "data": event.model_dump(),
    }
    assert result == []
    state_store.persist.assert_not_awaited()
    state_store.update_agent_state.assert_not_awaited()
    scratchpad.update.assert_not_awaited()
    scratchpad.compact.assert_not_called()


@pytest.mark.asyncio
async def test_mixed_batch_dispatches_and_records_only_allowed_decisions(
    dev_decision: Decision,
) -> None:
    scratchpad = _scratchpad()
    scratchpad.should_compact.return_value = True
    state_store = _state_store()
    qa = Decision(
        target_agent="qa-agent",
        action="dispatch_task",
        task_id="task_qa",
        instruction="Review report help",
        context={"agent_name": "dev-agent", "commit_sha": "abc123"},
    )
    chat = Decision(
        target_agent="chat-agent",
        action="respond",
        task_id="task_chat",
        instruction="Report status",
        command_id="cmd_status",
        trace_id="trace_chat",
    )
    custom = Decision(
        target_agent="custom-agent",
        action="dispatch_task",
        task_id="task_custom",
        instruction="Record report status",
    )
    use_case = CoordinatorEventUseCase(
        scratchpad=scratchpad,
        state_store=state_store,
        thinker=AsyncMock(return_value=[qa, dev_decision, chat, custom]),
    )

    result = await use_case.handle(
        Event.create(
            event_type=EventTypes.PM_DECOMPOSE_COMPLETED,
            source_agent="pjm-agent",
            payload={"wp_id": 902, "status": "approved", "success": True},
            trace_id="trace_status",
        )
    )
    await asyncio.sleep(0)

    assert [(event.event_type, event.metadata.trace_id) for event in result] == [
        (EventTypes.QA_RUN_REQUESTED, "trace_status"),
        (EventTypes.COORDINATOR_RESPONSE, "trace_chat"),
        (EventTypes.COORDINATOR_DISPATCH, "trace_status"),
    ]
    assert result[0].payload["agent_name"] == "dev-agent"
    assert result[1].payload["command_id"] == "cmd_status"
    assert result[2].payload["target_agent"] == "custom-agent"
    allowed = [
        qa.model_copy(update={"trace_id": "trace_status"}),
        chat,
        custom.model_copy(update={"trace_id": "trace_status"}),
    ]
    state_store.persist.assert_awaited_once_with(allowed)
    scratchpad.update.assert_awaited_once_with(allowed)
    scratchpad.compact.assert_awaited_once()


@pytest.mark.asyncio
async def test_scratchpad_projection_runs_after_decision_persistence() -> None:
    calls: list[str] = []
    scratchpad = _scratchpad()
    state_store = _state_store()

    async def persist_decisions(_decisions: list[Decision]) -> None:
        calls.append("persist")

    async def update_scratchpad(_decisions: list[Decision]) -> None:
        calls.append("scratchpad")

    state_store.persist = AsyncMock(side_effect=persist_decisions)
    scratchpad.update = AsyncMock(side_effect=update_scratchpad)
    decision = Decision(
        target_agent="requirement-manager",
        action="dispatch_task",
        task_id="task_1",
        instruction="Create PRD",
        workflow_id="wf_1",
    )
    use_case = CoordinatorEventUseCase(
        scratchpad=scratchpad,
        state_store=state_store,
        thinker=AsyncMock(return_value=[decision]),
    )

    await use_case.handle(
        Event.create(
            event_type=EventTypes.COORDINATOR_COMMAND,
            source_agent="chat-agent",
            payload={
                "command_id": "cmd_1",
                "intent": "new feature",
                "original_message": "build it",
                "user_id": "u_1",
                "user_name": "Alice",
            },
        )
    )

    assert calls == ["persist", "scratchpad"]


@pytest.mark.asyncio
async def test_scratchpad_projection_is_not_written_when_decision_persist_fails() -> None:
    scratchpad = _scratchpad()
    state_store = _state_store()
    state_store.persist = AsyncMock(side_effect=RuntimeError("state store down"))
    decision = Decision(
        target_agent="requirement-manager",
        action="dispatch_task",
        task_id="task_1",
        instruction="Create PRD",
        workflow_id="wf_1",
    )
    use_case = CoordinatorEventUseCase(
        scratchpad=scratchpad,
        state_store=state_store,
        thinker=AsyncMock(return_value=[decision]),
    )

    with pytest.raises(RuntimeError, match="state store down"):
        await use_case.handle(
            Event.create(
                event_type=EventTypes.COORDINATOR_COMMAND,
                source_agent="chat-agent",
                payload={
                    "command_id": "cmd_1",
                    "intent": "new feature",
                    "original_message": "build it",
                    "user_id": "u_1",
                    "user_name": "Alice",
                },
            )
        )

    scratchpad.update.assert_not_awaited()


@pytest.mark.asyncio
async def test_existing_decision_trace_id_is_preserved() -> None:
    decision = Decision(
        target_agent="chat-agent",
        action="respond",
        task_id="task_1",
        instruction="Reply",
        trace_id="decision_trace",
        command_id="cmd_1",
        summary="done",
    )
    use_case = CoordinatorEventUseCase(
        scratchpad=_scratchpad(),
        state_store=_state_store(),
        thinker=AsyncMock(return_value=[decision]),
    )

    result = await use_case.handle(
        Event.create(
            event_type=EventTypes.COORDINATOR_COMMAND,
            source_agent="chat-agent",
            payload={
                "command_id": "cmd_1",
                "intent": "status",
                "original_message": "status",
                "user_id": "u_1",
                "user_name": "Alice",
            },
            trace_id="event_trace",
        )
    )

    assert result[0].metadata.trace_id == "decision_trace"


@pytest.mark.asyncio
async def test_persist_runs_through_unit_of_work_when_wired() -> None:
    """DDD-010: when uow_factory is provided, write paths commit via UoW."""
    scratchpad = _scratchpad()
    state_store = _state_store()
    outbox = MagicMock()
    uow_holder: list[InMemoryCoordinatorUnitOfWork] = []

    @asynccontextmanager
    async def factory():
        uow = InMemoryCoordinatorUnitOfWork(
            state_store=state_store, outbox=outbox
        )
        uow_holder.append(uow)
        try:
            yield uow
            if not uow.completed:
                await uow.commit()
        except Exception:
            await uow.rollback()
            raise

    decision = Decision(
        target_agent="requirement-manager",
        action="dispatch_task",
        task_id="task_99",
        instruction="x",
        workflow_id="wf_99",
    )
    use_case = CoordinatorEventUseCase(
        scratchpad=scratchpad,
        state_store=state_store,
        thinker=AsyncMock(return_value=[decision]),
        uow_factory=factory,
    )

    await use_case.handle(
        Event.create(
            event_type=EventTypes.COORDINATOR_COMMAND,
            source_agent="chat-agent",
            payload={
                "command_id": "cmd_99",
                "intent": "x",
                "original_message": "x",
                "user_id": "u_1",
                "user_name": "Alice",
            },
        )
    )

    state_store.persist.assert_awaited_once_with([decision])
    assert len(uow_holder) == 1
    assert uow_holder[0].completed is True


@pytest.mark.asyncio
async def test_progress_update_runs_through_unit_of_work_when_wired() -> None:
    """DDD-010: progress single-write also routes through the UoW when wired."""
    scratchpad = _scratchpad()
    state_store = _state_store()
    outbox = MagicMock()
    uow_holder: list[InMemoryCoordinatorUnitOfWork] = []

    @asynccontextmanager
    async def factory():
        uow = InMemoryCoordinatorUnitOfWork(
            state_store=state_store, outbox=outbox
        )
        uow_holder.append(uow)
        try:
            yield uow
            if not uow.completed:
                await uow.commit()
        except Exception:
            await uow.rollback()
            raise

    use_case = CoordinatorEventUseCase(
        scratchpad=scratchpad,
        state_store=state_store,
        thinker=AsyncMock(return_value=[]),
        uow_factory=factory,
    )

    await use_case.handle(
        Event.create(
            event_type=EventTypes.TASK_PROGRESS,
            source_agent="dev-agent",
            payload={
                "task_id": "task_1",
                "agent_id": "dev-agent",
                "tool_use_count": 1,
                "llm_token_count": 10,
            },
        )
    )

    state_store.update_agent_state.assert_awaited_once_with(
        "dev-agent", status="working", current_task="task_1"
    )
    assert len(uow_holder) == 1
    assert uow_holder[0].completed is True
