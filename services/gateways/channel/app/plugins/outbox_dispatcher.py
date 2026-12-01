"""ChannelOutboxDispatcherPlugin for the channel-gateway runtime."""

from shared.app.plugins.outbox_dispatcher import OutboxDispatcherPlugin


class ChannelOutboxDispatcherPlugin(OutboxDispatcherPlugin):
    """Periodically retry pending channel gateway integration events."""

    name = "channel-outbox-dispatcher"
    _dispatcher_method = "publish_pending_channel_events"
    _runtime_label = "channel-gateway"
