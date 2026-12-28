"""Ports for PJM decomposition persistence."""

from contextlib import AbstractAsyncContextManager
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from shared.core.identifiers import OpenProjectProjectId, WorkPackageId
from shared.schemas.event import Event

from .domain.lifecycle.decomposition_lifecycle import DecompositionStatus


class PJMDecompositionRecord(Protocol):
    """Read model exposed by decomposition persistence."""

    id: Any
    wp_id: WorkPackageId
    project_id: OpenProjectProjectId
    status: DecompositionStatus
    assignee_id: int | None
    decompose_result: dict[str, Any] | None
    created_at: Any
    updated_at: Any
    approved_by: str | None


@dataclass(frozen=True)
class DecompositionSnapshot:
    """Detached values for operations that cross a transaction boundary."""

    id: int
    wp_id: WorkPackageId
    project_id: OpenProjectProjectId
    status: DecompositionStatus
    assignee_id: int | None
    approved_by: str | None
    decompose_result: dict[str, Any]
    updated_at: datetime | None = None

    @classmethod
    def from_record(cls, record: PJMDecompositionRecord) -> "DecompositionSnapshot":
        return cls(
            id=record.id,
            wp_id=record.wp_id,
            project_id=record.project_id,
            status=record.status,
            assignee_id=record.assignee_id,
            approved_by=record.approved_by,
            decompose_result=deepcopy(record.decompose_result or {}),
            updated_at=getattr(record, "updated_at", None),
        )


class PJMDecompositionTransaction(Protocol):
    """Transaction-scoped decomposition persistence operations."""

    completed: bool

    async def create(
        self,
        wp_id: WorkPackageId,
        project_id: OpenProjectProjectId,
        decompose_result: dict[str, Any],
        assignee_id: int | None = None,
    ) -> PJMDecompositionRecord:
        """Create a decomposition record."""

    async def get_by_wp_id(
        self, wp_id: WorkPackageId, *, for_update: bool = False
    ) -> PJMDecompositionRecord | None:
        """Fetch one decomposition record by OpenProject work-package id."""

    async def update_status(
        self,
        wp_id: WorkPackageId,
        status: DecompositionStatus,
        approved_by: str | None = None,
        *,
        decompose_result: dict[str, Any] | None = None,
    ) -> bool:
        """Update decomposition status."""

    async def delete_by_wp_id(self, wp_id: WorkPackageId) -> bool:
        """Delete a decomposition record by OpenProject work-package id."""

    async def get_published_event(self, event_id: str) -> Event | None:
        """Return a retained event with a publish receipt."""

    async def stage_event(self, event: Event) -> None:
        """Stage an integration event in the same local transaction."""

    async def commit(self) -> None:
        """Commit decomposition and staged-event mutations."""

    async def rollback(self) -> None:
        """Rollback incomplete or failed decomposition mutations."""


class PJMDecompositionStore(Protocol):
    """Persistence port for PJM decomposition workflows."""

    def transaction(self) -> AbstractAsyncContextManager[PJMDecompositionTransaction]:
        """Open a transaction-scoped persistence boundary."""

    async def list_stale_pending(
        self,
        *,
        older_than_hours: int = 24,
    ) -> list[PJMDecompositionRecord]:
        """Return decomposition records pending longer than the threshold."""
