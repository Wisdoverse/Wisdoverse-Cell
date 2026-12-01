"""Unit tests for the AgentRun aggregate seed (DDD-001)."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from itertools import product

import pytest

from shared.control_plane.domain.agent_run import (
    AgentRun,
    AgentRunStatusChanged,
    InvalidAgentRunTransitionError,
)
from shared.control_plane.models import AgentRun as AgentRunRecord
from shared.control_plane.models import AgentRunStatus

_FINISHED = {
    AgentRunStatus.SUCCEEDED,
    AgentRunStatus.FAILED,
    AgentRunStatus.CANCELLED,
    AgentRunStatus.TIMED_OUT,
}


def _make_record(status: AgentRunStatus) -> AgentRunRecord:
    return AgentRunRecord(
        company_id="cmp_test",
        agent_id="dev-agent",
        status=status,
    )


@pytest.mark.parametrize(("source", "target"), product(AgentRunStatus, repeat=2))
def test_agent_run_transition_contract(source: AgentRunStatus, target: AgentRunStatus) -> None:
    assert set(AgentRunStatus) == _FINISHED | {AgentRunStatus.PENDING, AgentRunStatus.RUNNING}

    starts = source == AgentRunStatus.PENDING and target == AgentRunStatus.RUNNING
    stops_before_start = source == AgentRunStatus.PENDING and target in {
        AgentRunStatus.FAILED, AgentRunStatus.CANCELLED,
    }
    finishes = source == AgentRunStatus.RUNNING and target in _FINISHED

    record = _make_record(source)
    original = record.model_copy(deep=True)
    aggregate = AgentRun.from_record(record)
    assert aggregate.is_terminal == (source in _FINISHED)
    if starts or stops_before_start or finishes:
        aggregate.transition_to(target)
        assert aggregate.status == target
        assert aggregate.record == original.model_copy(update={"status": target})
        assert aggregate.is_terminal == (target in _FINISHED)
        assert aggregate.pull_events() == [
            AgentRunStatusChanged(
                run_id=original.run_id,
                agent_id=original.agent_id,
                company_id=original.company_id,
                from_status=source,
                to_status=target,
            )
        ]
    else:
        with pytest.raises(InvalidAgentRunTransitionError):
            aggregate.transition_to(target)
        assert aggregate.status == source
        assert aggregate.record is record

    assert record == original
    assert aggregate.pull_events() == []


def test_status_changed_event_is_frozen_value_object() -> None:
    event = AgentRunStatusChanged(
        run_id="r-1",
        agent_id="dev-agent",
        company_id="cmp_test",
        from_status=AgentRunStatus.PENDING,
        to_status=AgentRunStatus.RUNNING,
    )
    with pytest.raises(FrozenInstanceError):
        event.to_status = AgentRunStatus.SUCCEEDED  # type: ignore[misc]
