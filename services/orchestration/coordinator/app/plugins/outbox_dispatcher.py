"""CoordinatorOutboxDispatcherPlugin for the coordinator runtime."""

from shared.app.plugins.outbox_dispatcher import OutboxDispatcherPlugin


class CoordinatorOutboxDispatcherPlugin(OutboxDispatcherPlugin):
    """Periodically retry pending coordinator integration events."""

    name = "coordinator-outbox-dispatcher"
    _dispatcher_method = "publish_pending_coordinator_events"
    _runtime_label = "coordinator"
