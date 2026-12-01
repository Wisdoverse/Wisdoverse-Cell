"""Unit tests for the ApprovalRequest aggregate."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from itertools import product

import pytest

from shared.control_plane.domain.approval_request import (
    ApprovalRequest,
    ApprovalStatusChanged,
    InvalidApprovalTransitionError,
    approval_status,
    approval_status_is_approved,
)
from shared.control_plane.models import ApprovalCategory, ApprovalStatus
from shared.control_plane.models import ApprovalRequest as ApprovalRequestRecord

_RESOLVED = {
    ApprovalStatus.APPROVED,
    ApprovalStatus.REJECTED,
    ApprovalStatus.EXPIRED,
    ApprovalStatus.CANCELLED,
}


def _make_record(status: ApprovalStatus) -> ApprovalRequestRecord:
    return ApprovalRequestRecord(
        company_id="cmp_test",
        category=ApprovalCategory.TECHNICAL,
        status=status,
        requested_by="agent:dev-agent",
        source_agent_id="dev-agent",
        proposed_action="Run sensitive workflow",
        reason="Sensitive workflow needs human approval.",
        risk="Incorrect approval could affect production.",
        rollback_note="Cancel the workflow before execution.",
        affected_resources=["runtime"],
    )


@pytest.mark.parametrize(("source", "target"), product(ApprovalStatus, repeat=2))
def test_approval_request_transition_contract(source: ApprovalStatus, target: ApprovalStatus) -> None:
    assert set(ApprovalStatus) == _RESOLVED | {ApprovalStatus.PENDING}

    record = _make_record(source)
    original = record.model_copy(deep=True)
    aggregate = ApprovalRequest.from_record(record)
    assert aggregate.is_terminal == (source in _RESOLVED)
    if source == ApprovalStatus.PENDING and target in _RESOLVED:
        aggregate.transition_to(target)
        assert aggregate.record == original.model_copy(update={"status": target})
        assert aggregate.pull_events() == [
            ApprovalStatusChanged(
                approval_id=original.approval_id,
                company_id=original.company_id,
                from_status=source,
                to_status=target,
            )
        ]
        expected_status = target
    elif source == target:
        aggregate.transition_to(target)
        assert aggregate.record is record
        expected_status = source
    else:
        with pytest.raises(InvalidApprovalTransitionError):
            aggregate.transition_to(target)
        assert aggregate.record is record
        expected_status = source

    assert record == original
    assert aggregate.status == expected_status
    assert aggregate.is_terminal == (expected_status in _RESOLVED)
    assert aggregate.is_approved == (expected_status == ApprovalStatus.APPROVED)
    assert aggregate.pull_events() == []


def test_status_changed_event_is_frozen_value_object() -> None:
    event = ApprovalStatusChanged(
        approval_id="appr_1",
        company_id="cmp_test",
        from_status=ApprovalStatus.PENDING,
        to_status=ApprovalStatus.APPROVED,
    )
    with pytest.raises(FrozenInstanceError):
        event.to_status = ApprovalStatus.REJECTED  # type: ignore[misc]


def test_approval_status_policy_accepts_strings_and_enums() -> None:
    assert approval_status(ApprovalStatus.PENDING) == ApprovalStatus.PENDING
    assert approval_status("approved") == ApprovalStatus.APPROVED
    assert approval_status(None) is None
    assert approval_status_is_approved(ApprovalStatus.APPROVED)
    assert approval_status_is_approved("approved")
    assert not approval_status_is_approved(ApprovalStatus.REJECTED)
