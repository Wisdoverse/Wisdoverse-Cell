"""DevOutboxDispatcherPlugin for the dev-agent runtime."""

from shared.app.plugins.outbox_dispatcher import OutboxDispatcherPlugin


class DevOutboxDispatcherPlugin(OutboxDispatcherPlugin):
    """Periodically retry pending Dev integration events."""

    name = "dev-outbox-dispatcher"
    _dispatcher_method = "publish_pending_dev_events"
    _runtime_label = "dev-agent"
