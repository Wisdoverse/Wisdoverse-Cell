"""QAOutboxDispatcherPlugin for the qa-agent runtime."""

from shared.app.plugins.outbox_dispatcher import OutboxDispatcherPlugin


class QAOutboxDispatcherPlugin(OutboxDispatcherPlugin):
    """Periodically retry pending QA integration events."""

    name = "qa-outbox-dispatcher"
    _dispatcher_method = "publish_pending_qa_events"
    _runtime_label = "qa-agent"
