"""Application use cases for Requirement Manager event orchestration."""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Protocol

from shared.observability.privacy import hash_identifier
from shared.schemas.event import Event, EventTypes
from shared.schemas.event_payloads import MeetingUploadedPayload
from shared.utils.logger import get_logger

from .domain.meeting_source import NATIVE_EXECUTOR_SOURCE, InvalidMeetingMetadataError
from .extractor import RequirementExtractionError
from .unit_of_work_ports import RequirementUnitOfWork, RequirementUnitOfWorkFactory

logger = get_logger("requirement-manager.event_use_cases")

SUBSCRIBED_EVENTS = [
    EventTypes.PROJECT_CREATED,
    EventTypes.PROJECT_UPDATED,
    EventTypes.SPRINT_STARTED,
    EventTypes.SPRINT_COMPLETED,
    EventTypes.MEETING_UPLOADED,
    EventTypes.COORDINATOR_DISPATCH,
]


class RequirementEventIngestAgent(Protocol):
    async def ingest_meeting_with_uow(
        self,
        *,
        content: str,
        source: str,
        uow: RequirementUnitOfWork,
        title: str | None = None,
        meeting_date: datetime | None = None,
        participants: list[str] | None = None,
        context: str | None = None,
        source_id: str | None = None,
    ) -> object:
        """Ingest meeting content through the requirement runtime boundary."""

    async def publish_ingest_side_effects(self, result: object) -> None:
        """Publish post-commit side effects for a completed ingestion."""


class RequirementManagerEventUseCase:
    """Dispatch Requirement Manager integration events outside the service shell."""

    def __init__(
        self,
        *,
        agent: RequirementEventIngestAgent,
        uow_factory: RequirementUnitOfWorkFactory,
    ) -> None:
        self._agent = agent
        self._uow_factory = uow_factory

    async def handle(self, event: Event) -> list[Event]:
        if event.event_type == EventTypes.COORDINATOR_DISPATCH:
            return self._handle_coordinator_dispatch(event)

        handlers = {
            EventTypes.PROJECT_CREATED: self._handle_project_created,
            EventTypes.PROJECT_UPDATED: self._handle_project_updated,
            EventTypes.SPRINT_STARTED: self._handle_sprint_started,
            EventTypes.SPRINT_COMPLETED: self._handle_sprint_completed,
            EventTypes.MEETING_UPLOADED: self._handle_meeting_uploaded,
        }
        handler = handlers.get(event.event_type)
        if handler is None:
            logger.warning(
                "unhandled_event_type",
                event_type=event.event_type,
                event_id=event.event_id,
            )
            return []

        logger.info(
            "handling_event",
            event_type=event.event_type,
            event_id=event.event_id,
            trace_id=event.metadata.trace_id if event.metadata else None,
        )

        try:
            return await handler(event)
        except Exception as exc:
            logger.error(
                "event_handler_failed",
                event_type=event.event_type,
                event_id=event.event_id,
                error_type=type(exc).__name__,
            )
            raise

    def _handle_coordinator_dispatch(self, event: Event) -> list[Event]:
        if event.payload.get("target_agent") == "requirement-manager":
            logger.info(
                "coordinator_dispatch_received",
                task_id=event.payload.get("task_id"),
                workflow_id=event.payload.get("workflow_id"),
                instruction=event.payload.get("instruction"),
            )
        return []

    async def _handle_project_created(self, event: Event) -> list[Event]:
        payload = event.payload
        project_id = payload.get("project_id")
        project_name = payload.get("name", "")
        keywords = payload.get("keywords", [])

        if not project_id:
            logger.warning("project_created_missing_id", event_id=event.event_id)
            return []

        logger.info(
            "project_created_received",
            project_id=project_id,
            project_name=project_name,
            keywords=keywords,
        )
        return []

    async def _handle_project_updated(self, event: Event) -> list[Event]:
        payload = event.payload
        project_id = payload.get("project_id")
        changes = payload.get("changes", {})

        logger.info(
            "project_updated_received",
            project_id=project_id,
            changes=list(changes.keys()),
        )
        return []

    async def _handle_sprint_started(self, event: Event) -> list[Event]:
        payload = event.payload
        sprint_id = payload.get("sprint_id")
        sprint_name = payload.get("name", "")
        requirement_ids = payload.get("requirement_ids", [])
        _ = payload.get("start_date")
        _ = payload.get("end_date")

        logger.info(
            "sprint_started_received",
            sprint_id=sprint_id,
            sprint_name=sprint_name,
            requirement_count=len(requirement_ids),
        )
        return []

    async def _handle_sprint_completed(self, event: Event) -> list[Event]:
        payload = event.payload
        sprint_id = payload.get("sprint_id")
        completed_requirements = payload.get("completed_requirement_ids", [])
        incomplete_requirements = payload.get("incomplete_requirement_ids", [])

        logger.info(
            "sprint_completed_received",
            sprint_id=sprint_id,
            completed_count=len(completed_requirements),
            incomplete_count=len(incomplete_requirements),
        )
        return []

    async def _handle_meeting_uploaded(self, event: Event) -> list[Event]:
        if not event.payload.get("content"):
            logger.warning("meeting_uploaded_missing_content", event_id=event.event_id)
            return []

        try:
            meeting = MeetingUploadedPayload.model_validate(event.payload)
        except ValueError:
            raise InvalidMeetingMetadataError() from None
        if meeting.source == NATIVE_EXECUTOR_SOURCE:
            raise InvalidMeetingMetadataError()

        logger.info(
            "meeting_uploaded_received",
            event_id=event.event_id,
            title_hash=hash_identifier(meeting.title),
            title_length=len(meeting.title or ""),
            content_length=len(meeting.content),
        )

        try:
            async with self._uow_factory() as uow:
                result = await self._agent.ingest_meeting_with_uow(
                    content=meeting.content,
                    source=meeting.source,
                    uow=uow,
                    title=meeting.title,
                    meeting_date=_parse_optional_datetime(meeting.meeting_date),
                    participants=meeting.participants,
                    context=meeting.context,
                    source_id=meeting.source_id,
                )
                await uow.commit()

            await self._agent.publish_ingest_side_effects(result)

            logger.info(
                "meeting_processed_from_event",
                event_id=event.event_id,
                requirements_count=result.requirements_extracted,
                questions_count=result.questions_generated,
            )
        except (InvalidMeetingMetadataError, RequirementExtractionError):
            raise
        except Exception as exc:
            logger.error(
                "meeting_processing_failed",
                event_id=event.event_id,
                error_type=type(exc).__name__,
            )

        return []


def _parse_optional_datetime(value: object) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        return None

    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        logger.warning("meeting_uploaded_invalid_meeting_date")
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed
