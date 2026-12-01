"""AnalysisOutboxDispatcherPlugin for the analysis-module runtime."""

from shared.app.plugins.outbox_dispatcher import OutboxDispatcherPlugin


class AnalysisOutboxDispatcherPlugin(OutboxDispatcherPlugin):
    """Periodically retry pending analysis integration events."""

    name = "analysis-outbox-dispatcher"
    _dispatcher_method = "publish_pending_analysis_events"
    _runtime_label = "analysis-module"
