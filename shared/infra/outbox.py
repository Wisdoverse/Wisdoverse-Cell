"""Map event fields and update pending outbox receipts."""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Update, update

from shared.schemas.event import Event


def outbox_event_fields(event: Event) -> dict[str, Any]:
    """Map an integration event to its outbox fields."""
    payload = event.model_dump(mode="json")
    return {
        "event_id": event.event_id,
        "event_type": event.event_type,
        "source_agent": event.source_agent,
        "payload": payload["payload"],
        "schema_version": event.schema_version,
        "trace_id": payload["metadata"].get("trace_id"),
        "correlation_id": payload["metadata"].get("correlation_id"),
        "retry_count": payload["metadata"].get("retry_count", 0),
    }


def _pending_outbox_update(model: type[Any], event_id: str) -> Update:
    return (
        update(model)
        .where(model.event_id == event_id, model.status == "pending")
        .values(attempts=model.attempts + 1)
    )


def outbox_publish_update(model: type[Any], event_id: str) -> Update:
    return _pending_outbox_update(model, event_id).values(
        status="published",
        published_at=datetime.now(UTC),
        last_error=None,
    )


def outbox_failure_update(model: type[Any], event_id: str, error: str) -> Update:
    return _pending_outbox_update(model, event_id).values(last_error=error[:1000])
