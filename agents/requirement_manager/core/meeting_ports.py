"""Ports for Requirement meeting persistence."""

from typing import Any, Protocol

from shared.core.identifiers import MeetingId


class RequirementMeetingStore(Protocol):
    """Persistence port for meeting records used by requirement ingestion."""

    async def create(self, meeting: Any) -> Any:
        """Create one meeting record."""

    async def get_by_id(self, meeting_id: MeetingId) -> Any | None:
        """Return one meeting by id."""

    async def lock_and_find_feishu_meeting_id(self, source_id: str) -> str | None:
        """Return the stored Feishu meeting ID under a transaction lock."""

    async def mark_processed(self, meeting_id: MeetingId) -> None:
        """Mark a meeting as processed."""
