"""PJMOutboxDispatcherPlugin for the pjm-agent runtime."""

from shared.app.plugins.outbox_dispatcher import OutboxDispatcherPlugin


class PJMOutboxDispatcherPlugin(OutboxDispatcherPlugin):
    """Periodically retry pending PJM integration events."""

    name = "pjm-outbox-dispatcher"
    _dispatcher_method = "publish_pending_pjm_events"
    _runtime_label = "pjm-agent"
