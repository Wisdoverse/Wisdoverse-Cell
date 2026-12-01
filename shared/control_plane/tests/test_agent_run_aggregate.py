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


@pytest.mark.parametrize(("source", "first", "second"), product(AgentRunStatus, repeat=3))
def test_agent_run_transition_contract(
    source: AgentRunStatus, first: AgentRunStatus, second: AgentRunStatus
) -> None:
    assert set(AgentRunStatus) == _FINISHED | {AgentRunStatus.PENDING, AgentRunStatus.RUNNING}
    allowed = {
        AgentRunStatus.PENDING: {
            AgentRunStatus.RUNNING,
            AgentRunStatus.FAILED,
            AgentRunStatus.CANCELLED,
        },
        AgentRunStatus.RUNNING: _FINISHED,
    }
    record = _make_record(source)
    original = record.model_copy(deep=True)
    aggregate = AgentRun.from_record(record)
    expected_status = source
    expected_events = []
    assert aggregate.is_terminal == (source in _FINISHED)

    for target in (first, second):
        before = aggregate.record
        if target in allowed.get(expected_status, ()):
            aggregate.transition_to(target)
            expected_events.append(
                AgentRunStatusChanged(
                    run_id=original.run_id,
                    agent_id=original.agent_id,
                    company_id=original.company_id,
                    from_status=expected_status,
                    to_status=target,
                )
            )
            expected_status = target
        else:
            with pytest.raises(InvalidAgentRunTransitionError):
                aggregate.transition_to(target)
            assert aggregate.record is before

        assert aggregate.status == expected_status
        assert aggregate.record == original.model_copy(update={"status": expected_status})
        assert aggregate.is_terminal == (expected_status in _FINISHED)
        assert record == original

    assert aggregate.pull_events() == expected_events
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
