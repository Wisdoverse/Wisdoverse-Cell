"""Build ORM updates for pending event outbox receipts."""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Update, update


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
