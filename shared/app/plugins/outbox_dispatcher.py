"""Schedule owned outbox dispatch through the runtime's wrapped agent."""

import asyncio
import time

from shared.app.runtime import AgentRuntime, HealthCheckResult, RuntimePlugin
from shared.observability.metrics import (
    OUTBOX_DISPATCH_DURATION_SECONDS,
    OUTBOX_DISPATCH_ERRORS,
    OUTBOX_DISPATCH_EVENTS,
)
from shared.utils.logger import get_logger


class OutboxDispatcherPlugin(RuntimePlugin):
    """Run a service's outbox operation and report its lifecycle health."""

    _dispatcher_method: str
    _runtime_label: str

    def __init__(self, *, interval: int = 30, batch_size: int = 100) -> None:
        self._interval = interval
        self._batch_size = batch_size
        self._task_name = self.name.replace("-", "_")
        self._logger = get_logger(f"plugin.{self.name}")
        self._task: asyncio.Task[None] | None = None
        self._last_result: dict[str, int] | None = None
        self._last_error: str | None = None

    async def startup(self, runtime: AgentRuntime) -> None:
        self._task = asyncio.create_task(
            self._dispatcher_loop(runtime),
            name=self._task_name,
        )

    async def shutdown(self, runtime: AgentRuntime) -> None:
        if not self._task:
            return
        self._task.cancel()
        try:
            await asyncio.wait_for(self._task, timeout=5)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass

    async def _dispatcher_loop(self, runtime: AgentRuntime) -> None:
        while True:
            try:
                await self._dispatch_once(runtime)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                error_type = type(exc).__name__
                self._last_error = error_type
                OUTBOX_DISPATCH_ERRORS.labels(
                    runtime=self._runtime_label,
                    error_type=error_type,
                ).inc()
                event = f"{self._task_name.removesuffix('_dispatcher')}_dispatch_error"
                self._logger.error(event, error=error_type)
            await asyncio.sleep(self._interval)

    async def _dispatch_once(self, runtime: AgentRuntime) -> None:
        dispatcher = getattr(runtime.agent, self._dispatcher_method, None)
        if dispatcher is None:
            self._last_error = "dispatcher_not_available"
            self._logger.warning(f"{self._task_name}_missing")
            return

        started_at = time.monotonic()
        try:
            result = await dispatcher(limit=self._batch_size)
        finally:
            OUTBOX_DISPATCH_DURATION_SECONDS.labels(
                runtime=self._runtime_label,
            ).observe(time.monotonic() - started_at)

        self._last_result = result
        self._last_error = None
        counts = {
            outcome: int(result.get(outcome, 0))
            for outcome in ("total", "published", "failed")
        }
        for outcome, count in counts.items():
            if count:
                OUTBOX_DISPATCH_EVENTS.labels(
                    runtime=self._runtime_label,
                    outcome=outcome,
                ).inc(count)

    async def health_check(self) -> dict[str, HealthCheckResult]:
        if self._task is None:
            return {"dispatcher": HealthCheckResult("down", "task not created")}
        if self._task.done():
            exc = self._task.exception() if not self._task.cancelled() else None
            detail = type(exc).__name__ if exc else "task exited"
            return {"dispatcher": HealthCheckResult("degraded", detail)}
        if self._last_error:
            return {"dispatcher": HealthCheckResult("degraded", self._last_error)}
        detail = ""
        if self._last_result is not None:
            detail = (
                f"last total={self._last_result['total']} "
                f"published={self._last_result['published']} "
                f"failed={self._last_result['failed']}"
            )
        return {"dispatcher": HealthCheckResult("ok", detail)}
