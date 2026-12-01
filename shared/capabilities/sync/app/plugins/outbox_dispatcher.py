"""SyncOutboxDispatcherPlugin for the sync-module runtime."""

from shared.app.plugins.outbox_dispatcher import OutboxDispatcherPlugin


class SyncOutboxDispatcherPlugin(OutboxDispatcherPlugin):
    """Periodically retry pending Sync integration events."""

    name = "sync-outbox-dispatcher"
    _dispatcher_method = "publish_pending_sync_events"
    _runtime_label = "sync-module"
