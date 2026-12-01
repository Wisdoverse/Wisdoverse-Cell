"""ChatAgentOutboxDispatcherPlugin for the chat-agent runtime."""

from shared.app.plugins.outbox_dispatcher import OutboxDispatcherPlugin


class ChatAgentOutboxDispatcherPlugin(OutboxDispatcherPlugin):
    """Periodically retry pending chat-agent integration events."""

    name = "chat-agent-outbox-dispatcher"
    _dispatcher_method = "publish_pending_chat_agent_events"
    _runtime_label = "chat-agent"
