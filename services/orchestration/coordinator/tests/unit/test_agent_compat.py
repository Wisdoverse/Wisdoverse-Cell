"""Tests that existing agents accept Coordinator events."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from shared.schemas.event import Event, EventTypes

# ---------------------------------------------------------------------------
# chat_agent
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_agent_subscribes_coordinator_response():
    from agents.chat_agent.service.agent import ChatAgent

    agent = ChatAgent(db=MagicMock(), bus=AsyncMock())
    assert EventTypes.COORDINATOR_RESPONSE in agent.subscribed_events


@pytest.mark.asyncio
async def test_chat_agent_publishes_coordinator_command():
    from agents.chat_agent.service.agent import ChatAgent

    agent = ChatAgent(db=MagicMock(), bus=AsyncMock())
    assert EventTypes.COORDINATOR_COMMAND in agent.published_events


# ---------------------------------------------------------------------------
# requirement_manager
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_requirement_manager_subscribes_coordinator_dispatch():
    from agents.requirement_manager.service.agent import RequirementManagerAgent

    agent = RequirementManagerAgent()
    assert EventTypes.COORDINATOR_DISPATCH in agent.subscribed_events


@pytest.mark.asyncio
async def test_requirement_manager_handles_coordinator_dispatch():
    from agents.requirement_manager.service.agent import RequirementManagerAgent

    agent = RequirementManagerAgent()
    event = Event.create(
        event_type=EventTypes.COORDINATOR_DISPATCH,
        source_agent="coordinator",
        payload={
            "target_agent": "requirement-manager",
            "task_id": "task_001",
            "instruction": "Produce PRD for feature X",
            "workflow_id": "wf_001",
        },
    )
    result = await agent.handle_event(event)
    assert isinstance(result, list)


# ---------------------------------------------------------------------------
# pjm_agent
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pjm_agent_subscribes_coordinator_dispatch():
    from agents.pjm_agent.service.agent import PMAgent

    agent = PMAgent()
    assert EventTypes.COORDINATOR_DISPATCH in agent.subscribed_events
