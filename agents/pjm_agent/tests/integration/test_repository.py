"""Integration tests for PJM repositories."""

import pytest

from agents.pjm_agent.core.domain.decomposition import InvalidDecompositionTransitionError
from agents.pjm_agent.db.repository import DecompositionRepository


@pytest.mark.integration
async def test_decomposition_repository_allows_write_lifecycle_statuses(db_session):
    repo = DecompositionRepository(db_session)
    record = await repo.create(
        wp_id=12001,
        project_id=34001,
        decompose_result={"summary": "Split feature", "subtasks": []},
    )

    assert record.status == "pending"

    assert await repo.update_status(12001, "writing", approved_by="human:pm")
    await db_session.refresh(record)
    assert record.status == "writing"
    assert record.approved_by == "human:pm"
    assert record.approved_at is not None

    assert await repo.update_status(12001, "write_failed")
    await db_session.refresh(record)
    assert record.status == "write_failed"


@pytest.mark.integration
@pytest.mark.parametrize(
    "path",
    [(), ("writing",), ("writing", "approved"), ("writing", "write_failed"), ("failed",), ("rejected",)],
    ids=["pending", "writing", "approved", "write_failed", "failed", "rejected"],
)
async def test_decomposition_repository_rejects_unknown_status(db_session, path):
    repo = DecompositionRepository(db_session)
    record = await repo.create(
        wp_id=12002,
        project_id=34001,
        decompose_result={"summary": "Split feature", "subtasks": []},
    )
    for status in path:
        await repo.update_status(record.wp_id, status)
    await db_session.refresh(record)
    assert record.status == (path[-1] if path else "pending")
    previous = record.status, record.approved_by, record.approved_at, record.updated_at

    with pytest.raises(InvalidDecompositionTransitionError) as rejected:
        await repo.update_status(record.wp_id, "unknown", approved_by="human:pm")

    assert rejected.value.wp_id == record.wp_id
    assert rejected.value.from_status == previous[0]
    assert rejected.value.to_status == "unknown"
    # The same transaction can still read the row and its approval metadata.
    await db_session.refresh(record)
    assert (record.status, record.approved_by, record.approved_at, record.updated_at) == previous
