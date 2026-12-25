"""Meeting source value objects for Requirement ingestion."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

NATIVE_EXECUTOR_SOURCE = "native_executor"
FEISHU_MEETING_SOURCES = ("feishu", "feishu_meeting")
MEETING_SOURCE_MAX_LENGTH = 32
MEETING_SOURCE_ID_MAX_LENGTH = 64
MEETING_TITLE_MAX_LENGTH = 256


class InvalidMeetingMetadataError(ValueError):
    """Report invalid source metadata without exposing the original content."""

    def __init__(self) -> None:
        super().__init__("invalid_meeting_metadata")


def validate_meeting_text(text: str) -> str:
    """Reject null characters in inbound meeting text."""
    if "\x00" in text:
        raise InvalidMeetingMetadataError()
    return text


@dataclass(frozen=True, slots=True)
class MeetingPersistenceDraft:
    """Immutable draft for creating one meeting record at the persistence boundary."""

    source: str
    raw_content: str
    source_id: str | None = None
    title: str | None = None
    meeting_date: datetime | None = None
    participants: tuple[str, ...] = ()
    context: str | None = None

    def meeting_kwargs(self) -> dict[str, Any]:
        """Return mutable constructor fields for the persistence adapter."""
        return {
            "source": self.source,
            "source_id": self.source_id,
            "title": self.title,
            "raw_content": self.raw_content,
            "meeting_date": self.meeting_date,
            "participants": list(self.participants),
            "context": self.context,
        }


@dataclass(frozen=True, slots=True)
class MeetingSourceMetadata:
    """Immutable source metadata for one ingested meeting artifact."""

    source: str
    source_id: str | None = None
    title: str | None = None
    meeting_date: datetime | None = None
    participants: tuple[str, ...] = ()
    context: str | None = None

    def __post_init__(self) -> None:
        if (
            len(self.source) > MEETING_SOURCE_MAX_LENGTH
            or len(self.source_id or "") > MEETING_SOURCE_ID_MAX_LENGTH
            or len(self.title or "") > MEETING_TITLE_MAX_LENGTH
        ):
            raise InvalidMeetingMetadataError()
        for text in (self.source, self.source_id, self.title, self.context, *self.participants):
            if text is not None:
                validate_meeting_text(text)

    @classmethod
    def from_values(
        cls,
        *,
        source: str,
        source_id: Any | None = None,
        title: Any | None = None,
        meeting_date: datetime | None = None,
        participants: Sequence[Any] | None = None,
        context: Any | None = None,
    ) -> "MeetingSourceMetadata":
        """Build normalized, immutable metadata from inbound source values."""
        return cls(
            source=str(source),
            source_id=_optional_str(source_id),
            title=_optional_str(title),
            meeting_date=meeting_date,
            participants=tuple(str(participant) for participant in participants or ()),
            context=_optional_str(context),
        )

    def participants_list(self) -> list[str]:
        """Return a mutable list copy for persistence boundaries."""
        return list(self.participants)

    @property
    def feishu_meeting_id(self) -> str | None:
        """Return the external ID for a Feishu meeting with a nonblank ID."""
        if self.source in FEISHU_MEETING_SOURCES and self.source_id and self.source_id.strip():
            return self.source_id
        return None

    def participants_for_extraction(self) -> list[str] | None:
        """Return extractor-ready participants while preserving the no-data signal."""
        if not self.participants:
            return None
        return self.participants_list()

    def meeting_date_iso(self) -> str | None:
        """Return the ISO timestamp expected by the extraction port."""
        if self.meeting_date is None:
            return None
        return self.meeting_date.isoformat()

    def meeting_kwargs(self, *, raw_content: str) -> dict[str, Any]:
        """Return persistence-ready Meeting creation fields."""
        return self.meeting_draft(raw_content=raw_content).meeting_kwargs()

    def meeting_draft(self, *, raw_content: str) -> MeetingPersistenceDraft:
        """Return an immutable persistence draft for the meeting record."""
        return MeetingPersistenceDraft(
            source=self.source,
            source_id=self.source_id,
            title=self.title,
            raw_content=raw_content,
            meeting_date=self.meeting_date,
            participants=self.participants,
            context=self.context,
        )


def _optional_str(value: Any | None) -> str | None:
    if value is None:
        return None
    return str(value)


__all__ = [
    "InvalidMeetingMetadataError",
    "MeetingPersistenceDraft",
    "MeetingSourceMetadata",
    "validate_meeting_text",
]
