"""Coordinator repository adapters."""

from shared.infra.outbox import SqlAlchemyOutboxRepository

from .event_outbox import CoordinatorEventOutbox


class CoordinatorEventOutboxRepository(SqlAlchemyOutboxRepository[CoordinatorEventOutbox]):
    model = CoordinatorEventOutbox
