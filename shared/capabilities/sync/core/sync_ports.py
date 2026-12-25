"""Core ports for sync capability persistence boundaries."""

from contextlib import AbstractAsyncContextManager
from typing import Protocol

from shared.schemas.event import Event

from .domain.sync_values import (
    FeishuSubtaskStatus,
    SubtaskMappingRecord,
    SyncMappingRecord,
)


class SyncLockStore(Protocol):
    """Persistence port for sync distributed locks."""

    async def acquire(self, lock_name: str, locked_by: str) -> bool:
        """Try to acquire a named lock."""

    async def release(self, lock_name: str) -> None:
        """Release a named lock."""


class SyncLogRecord(Protocol):
    """Sync log fields consumed by core sync use cases."""

    id: int


class FeishuBitableSyncOperation(Protocol):
    """Transactional persistence operations for Feishu-to-OpenProject sync."""

    async def create_log(self, sync_type: str, status: str) -> SyncLogRecord:
        """Create a sync log row."""

    async def complete_log(
        self,
        log_id: int,
        records_processed: int,
        error: str | None = None,
    ) -> None:
        """Complete a sync log row."""

    async def upsert_subtask(
        self,
        *,
        parent_op_id: int,
        record_id: str,
        name: str | None = None,
        status: FeishuSubtaskStatus | str | None = None,
    ) -> SubtaskMappingRecord:
        """Upsert a Feishu subtask mapping."""

    async def stage_event(self, event: Event) -> None:
        """Persist an integration event in the Feishu-side sync outbox."""


class FeishuBitableSyncStore(Protocol):
    """Unit-of-work factory for Feishu-to-OpenProject sync persistence."""

    def transaction(
        self,
    ) -> AbstractAsyncContextManager[FeishuBitableSyncOperation]:
        """Open a persistence transaction for one sync run."""

    async def mark_event_published(self, event_id: str) -> None:
        """Mark a staged Feishu-side sync event as published."""

    async def mark_event_failed(self, event_id: str, error: str) -> None:
        """Record a staged Feishu-side sync event publish failure."""


class OpenProjectSyncOperation(Protocol):
    """Short local persistence operations for OpenProject-to-Feishu sync."""

    async def create_log(self, sync_type: str, status: str) -> SyncLogRecord:
        """Create a sync log row."""

    async def complete_log(
        self,
        log_id: int,
        records_processed: int,
        error: str | None = None,
        *,
        status: str,
    ) -> None:
        """Complete a sync log row."""

    async def get_mapping_by_op_id(
        self,
        op_id: int,
    ) -> SyncMappingRecord | None:
        """Return a mapping for an OpenProject work package id."""

    async def complete_create(self, reservation_id: int, record_id: str, title: str) -> None:
        """Link an owned reservation to its verified Bitable record."""

    async def stage_event(self, event: Event) -> None:
        """Persist an integration event in the sync outbox."""


class OpenProjectSyncStore(Protocol):
    """Unit-of-work factory for OpenProject-to-Feishu sync persistence."""

    def transaction(
        self,
    ) -> AbstractAsyncContextManager[OpenProjectSyncOperation]:
        """Open a persistence transaction for a log or projection."""

    async def reserve_create(self, op_id: int, project_id: int | None, target: str) -> int | None:
        """Commit a new create reservation and return its ID to the owner."""

    async def release_create(self, reservation_id: int) -> None:
        """Clear an owned reservation after definite provider rejection."""

    async def mark_event_published(self, event_id: str) -> None:
        """Mark a staged sync event as published."""

    async def mark_event_failed(self, event_id: str, error: str) -> None:
        """Record a staged sync event publish failure."""


class SyncEventOutboxStore(Protocol):
    """Persistence port for service-owned Sync event outbox operations."""

    async def add(self, event: Event) -> None:
        """Stage an event before external publish."""

    async def list_pending(self, limit: int = 100) -> list[object]:
        """Return pending outbox rows."""

    async def mark_published(self, event_id: str) -> None:
        """Mark an outbox row as published."""

    async def mark_failed(self, event_id: str, error: str) -> None:
        """Record a publish failure."""
