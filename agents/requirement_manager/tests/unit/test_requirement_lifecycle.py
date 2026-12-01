"""Requirement lifecycle policy tests."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from agents.requirement_manager.core.domain.lifecycle.requirement_lifecycle import (
    CONFIRMED,
    REJECTED,
    mark_confirmed,
    mark_rejected,
    record_updated,
)
from agents.requirement_manager.core.domain.requirement import InvalidRequirementTransitionError
from agents.requirement_manager.db.repository import RequirementRepository
from shared.core.identifiers import RequirementId


@dataclass
class RequirementDouble:
    status: str = "pending"
    confirmed_by: str | None = None
    confirmed_at: datetime | None = None
    rejection_reason: str | None = None
    history: list[dict[str, str]] = field(default_factory=list)

    def add_history(self, action: str, detail: str, by: str) -> None:
        self.history.append({"action": action, "detail": detail, "by": by})


def test_mark_confirmed_sets_status_metadata_and_history() -> None:
    requirement = RequirementDouble()
    confirmed_at = datetime(2026, 5, 17, 12, 0, tzinfo=UTC)

    mark_confirmed(requirement, "product-owner", now=confirmed_at)

    assert requirement.status == CONFIRMED
    assert requirement.confirmed_by == "product-owner"
    assert requirement.confirmed_at == confirmed_at
    assert requirement.history == [
        {"action": "confirmed", "detail": "需求已确认", "by": "product-owner"}
    ]


def test_mark_rejected_sets_status_reason_and_history() -> None:
    requirement = RequirementDouble()

    mark_rejected(requirement, "Out of scope", "product-owner")

    assert requirement.status == REJECTED
    assert requirement.rejection_reason == "Out of scope"
    assert requirement.history == [
        {
            "action": "rejected",
            "detail": "需求已拒绝: Out of scope",
            "by": "product-owner",
        }
    ]


def test_record_updated_adds_history_without_status_change() -> None:
    requirement = RequirementDouble()

    record_updated(requirement, ["title", "priority"], "operator")

    assert requirement.status == "pending"
    assert requirement.history == [
        {
            "action": "updated",
            "detail": "Updated fields: ['title', 'priority']",
            "by": "operator",
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("initial", ["pending", "confirmed", "changed", "rejected"])
@pytest.mark.parametrize("steps", [
    ("confirmed", "confirmed"),
    ("confirmed", "rejected"),
    ("rejected", "confirmed"),
    ("rejected", "rejected"),
])
async def test_repository_decisions_respect_lifecycle_on_retry(initial, steps) -> None:
    requirement = RequirementDouble(status=initial)
    session = MagicMock(spec=AsyncSession)
    result = MagicMock()
    result.scalar_one_or_none.return_value = requirement
    session.execute.return_value = result
    repository = RequirementRepository(session)
    requirement_id = RequirementId("req_lifecycle")
    allowed = {
        "pending": {"confirmed", "rejected"},
        "changed": {"confirmed", "rejected"},
        "confirmed": {"rejected"},
        "rejected": set(),
    }
    state = initial
    writes = 0

    for index, target in enumerate(steps):
        actor = f"reviewer-{index}"
        reason = f"reason-{index}"
        before = asdict(requirement)
        decide = (
            repository.confirm(requirement_id, actor) if target == "confirmed"
            else repository.reject(requirement_id, reason, actor)
        )
        if target in allowed[state]:
            assert await decide is requirement
            state = target
            writes += 1
            assert requirement.status == state
            assert len(requirement.history) == len(before["history"]) + 1
            assert requirement.history[-1]["action"] == target
            assert requirement.history[-1]["by"] == actor
            if target == "confirmed":
                assert requirement.confirmed_at is not None
                assert requirement.confirmed_by == actor
            else:
                assert requirement.rejection_reason == reason
        else:
            with pytest.raises(InvalidRequirementTransitionError) as error:
                await decide
            assert (error.value.from_status, error.value.to_status) == (state, target)
            assert asdict(requirement) == before
        assert session.flush.await_count == writes
