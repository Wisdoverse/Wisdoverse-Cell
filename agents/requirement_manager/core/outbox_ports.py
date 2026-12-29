"""Ports for Requirement event outbox persistence."""

from typing import Protocol

from shared.core.outbox_ports import EventOutboxStore
from shared.schemas.event import Event


class RequirementEventOutboxStore(EventOutboxStore, Protocol):
    """Persistence port for Requirement integration-event outbox operations."""

    async def stage(self, session: object, event: Event) -> None:
        """Stage an event inside an existing local transaction."""
