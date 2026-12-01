"""EvolutionOutboxDispatcherPlugin for the evolution-module runtime."""

from shared.app.plugins.outbox_dispatcher import OutboxDispatcherPlugin


class EvolutionOutboxDispatcherPlugin(OutboxDispatcherPlugin):
    """Periodically retry pending evolution integration events."""

    name = "evolution-outbox-dispatcher"
    _dispatcher_method = "publish_pending_evolution_events"
    _runtime_label = "evolution-module"
