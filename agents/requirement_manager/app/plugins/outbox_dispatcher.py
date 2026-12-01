"""RequirementOutboxDispatcherPlugin for the requirement-manager runtime."""

from shared.app.plugins.outbox_dispatcher import OutboxDispatcherPlugin


class RequirementOutboxDispatcherPlugin(OutboxDispatcherPlugin):
    """Periodically retry pending Requirement integration events."""

    name = "requirement-outbox-dispatcher"
    _dispatcher_method = "publish_pending_requirement_events"
    _runtime_label = "requirement-manager"
