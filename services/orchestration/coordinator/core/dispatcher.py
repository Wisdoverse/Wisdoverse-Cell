"""Convert Coordinator decisions into EventBus events."""
from shared.schemas.event import Event

from .domain.dispatch import CoordinatorDispatchPolicy
from .models import Decision

_DISPATCH_POLICY = CoordinatorDispatchPolicy()


def decision_to_event(decision: Decision) -> Event | None:
    """Convert an allowed decision into an event for the target agent."""
    envelope = _DISPATCH_POLICY.envelope_for(decision)
    if envelope is None:
        return None
    return Event.create(
        event_type=envelope.event_type,
        source_agent="coordinator",
        payload=dict(envelope.payload),
        trace_id=decision.trace_id,
    )
