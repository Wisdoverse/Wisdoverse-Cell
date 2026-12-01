"""FastAPI entry point for dev_agent."""

from datetime import UTC, datetime

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger
from fastapi import Depends
from pydantic import ValidationError

from shared.app import create_agent_app
from shared.config import settings
from shared.middleware.internal_auth import verify_internal_key
from shared.schemas.agent import BaseAgent
from shared.schemas.event import Event
from shared.utils.logger import get_logger

from ..adapters.agentforge_client import ForgeClient
from ..adapters.gitlab_client import GitLabClient
from ..api.dev import router as dev_router
from ..core.domain.lifecycle.task_lifecycle import EXECUTING, FAILED, SECURITY_SCANNING
from ..core.domain.native_delivery import NativeDispatch
from ..core.repositories import AmbiguousWorkflowLogError
from ..core.scheduler_use_cases import DevSchedulerUseCase
from ..core.security_scanner import SecurityScanner
from ..db.database import db_manager
from ..db.executor_ledger import EXECUTOR_ACTIONS, executor_ledger
from ..db.unit_of_work import SqlAlchemyDevSessionUnitOfWorkFactory
from ..service.agent import DevAgent
from ..service.config_factory import build_dev_core_config
from ..service.notifier_factory import build_dev_notifier
from .plugins import DevOutboxDispatcherPlugin

logger = get_logger("dev_agent.app")

_raw_agent = DevAgent()
scheduler = AsyncIOScheduler()
_scheduler_use_case = DevSchedulerUseCase()

# Module-level references for lifecycle management
_forge_client: ForgeClient | None = None
_gitlab_client: GitLabClient | None = None

app = create_agent_app(
    _raw_agent,
    title="Dev Agent",
    description="Development execution agent for PJM-to-AgentForge delivery workflows.",
    routers=[
        (dev_router, [Depends(verify_internal_key)]),
    ],
    plugins=[DevOutboxDispatcherPlugin()],
    native_executor_ledger=executor_ledger,
    native_executor_actions=EXECUTOR_ACTIONS,
    control_plane_enabled=settings.control_plane_enabled,
    control_plane_company_id=settings.control_plane_company_id,
    on_startup=lambda rt: _on_startup(rt),
    on_shutdown=lambda rt: _on_shutdown(rt),
)


def _get_agent() -> BaseAgent:
    """Get the runtime-wrapped agent. Scheduler jobs call this to go through EvolvedAgent."""
    runtime = getattr(app.state, "runtime", None)
    if runtime is None or not runtime.is_started:
        raise RuntimeError(
            "Agent runtime not initialized; scheduler fired before startup completed"
        )
    return runtime.agent


async def _on_startup(runtime) -> None:
    """Initialize DB, services, and wire them into the agent."""
    global _forge_client, _gitlab_client

    # Development can create local tables; shared environments use Alembic.
    if settings.app_env == "development":
        await db_manager.create_tables()
        logger.info("dev_agent_db_initialized")
    else:
        logger.info("schema_managed_by_alembic", agent_id="dev-agent")

    # Create ForgeClient
    if settings.agentforge_api_url:
        _forge_client = ForgeClient(
            base_url=settings.agentforge_api_url,
            token=settings.agentforge_token.get_secret_value(),
        )

    # Create GitLabClient
    if settings.dev_gitlab_api_url and settings.dev_gitlab_project_id:
        _gitlab_client = GitLabClient(
            base_url=settings.dev_gitlab_api_url,
            token=settings.dev_gitlab_token.get_secret_value(),
            project_id=settings.dev_gitlab_project_id,
        )

    # Wire dependencies into the raw agent
    # ForgeClient is set via the agent's own startup(); also store module ref
    _raw_agent._forge = _forge_client

    # Create session-independent repos will be created per-session in reconcile,
    # but for the agent's handle_event we need a session factory approach.
    # Wire the db_manager so agent can create sessions on demand.
    _raw_agent._db_manager = db_manager

    # Create notifier and security scanner
    notifier = build_dev_notifier()
    scanner = SecurityScanner()

    # Create ResultCollector (will use per-session repos)
    if _gitlab_client:
        _raw_agent._gitlab_client = _gitlab_client
        _raw_agent._notifier = notifier
        _raw_agent._scanner = scanner

    logger.info("dev_agent_services_wired")

    # Start scheduler
    await _start_scheduler(runtime)


async def _on_shutdown(runtime) -> None:
    """Clean up resources."""
    global _forge_client, _gitlab_client

    await _stop_scheduler(runtime)

    if _forge_client:
        await _forge_client.close()
        _forge_client = None
    if _gitlab_client:
        await _gitlab_client.close()
        _gitlab_client = None

    logger.info("dev_agent_shutdown_complete")


async def _start_scheduler(runtime) -> None:
    scheduler.add_job(
        _reconcile,
        IntervalTrigger(seconds=30),
        id="reconciliation_loop",
        replace_existing=True,
    )
    scheduler.add_job(
        _expire_stale,
        IntervalTrigger(hours=1),
        id="expire_stale_pending",
        replace_existing=True,
    )
    scheduler.start()
    logger.info("dev_scheduler_started")


async def _stop_scheduler(runtime) -> None:
    scheduler.shutdown(wait=False)
    logger.info("dev_scheduler_stopped")


async def _reconcile() -> None:
    """ReconciliationLoop: scan active tasks, poll AgentForge, trigger result collection,
    and start pending/planning tasks when slots open."""
    try:
        agent = _get_agent()
    except RuntimeError:
        return  # Not started yet

    from ..app.metrics import ACTIVE_WORKFLOWS, FORGE_POLL_ERRORS, PENDING_TASKS
    from ..core.result_collector import ResultCollector
    from ..core.security_scanner import SecurityScanner

    try:
        async with SqlAlchemyDevSessionUnitOfWorkFactory(db_manager)() as uow:
            lock = uow.reconcile_lock
            staged_events = []
            if await lock.try_acquire():
                repo = uow.tasks
                log_repo = uow.workflow_logs

                # Update gauge metrics
                active_tasks = await repo.list_active_tasks()
                pending_tasks = await repo.list_pending_tasks(limit=100)
                ACTIVE_WORKFLOWS.set(len(active_tasks))
                PENDING_TASKS.set(len(pending_tasks))

                now = datetime.now(UTC)
                for task in active_tasks:
                    if not task.workflow_id or not task.workflow_started_at:
                        # Task in post-execution states (security_scanning etc.)
                        # without workflow_id — skip polling, handled by result_collector
                        continue

                    if task.status != EXECUTING:
                        continue

                    elapsed = now - task.workflow_started_at
                    min_interval = _scheduler_use_case.poll_interval(elapsed)

                    if min_interval is None:
                        await repo.update_status(
                            task.id,
                            FAILED,
                            error_message="Workflow execution timed out (>6h)",
                            failed_step="timeout",
                        )
                        logger.warning(
                            "workflow_timeout",
                            wp_id=task.wp_id,
                            task_id=task.id,
                        )
                        continue

                    last_poll = task.last_polled_at or task.workflow_started_at
                    if (now - last_poll) < min_interval:
                        continue

                    logger.debug(
                        "polling_workflow",
                        task_id=task.id,
                        workflow_id=task.workflow_id,
                    )
                    await repo.mark_polled(task.id, polled_at=now)

                    # Poll AgentForge using the module-level forge client
                    try:
                        if _forge_client and task.workflow_id:
                            status = await _forge_client.get_status(task.workflow_id)
                            workflow = status.get("workflow", {})
                            wf_status = workflow.get("status") or status.get("status", "")
                            if getattr(task, "native_child", None) is not None:
                                if not settings.native_executor_enabled:
                                    continue
                                checkpoint = NativeDispatch.model_validate(task.native_dispatch)
                                if (
                                    workflow.get("id") != task.workflow_id or checkpoint.phase != "started"
                                    or checkpoint.workflow_id != task.workflow_id or checkpoint.attempt != task.retry_count
                                ):
                                    continue
                                if wf_status in ("failed", "cancelled"):
                                    await repo.update_status(task.id, FAILED, failed_step="forge", error_message="Forge workflow failed")
                                    continue
                                if wf_status != "completed":
                                    continue
                            if wf_status in ("completed", "finished", "done"):
                                logger.info(
                                    "workflow_completed",
                                    task_id=task.id,
                                    workflow_id=task.workflow_id,
                                )
                                # Trigger result collection pipeline
                                if _gitlab_client:
                                    core_config = (
                                        getattr(agent, "_core_config", None)
                                        or build_dev_core_config()
                                    )
                                    collector = ResultCollector(
                                        repo=repo,
                                        log_repo=log_repo,
                                        gitlab=_gitlab_client,
                                        notifier=getattr(agent, "_notifier", None)
                                        or build_dev_notifier(),
                                        security_scanner=getattr(agent, "_scanner", None)
                                        or SecurityScanner(),
                                        config=core_config,
                                    )
                                    events = await collector.handle_completion(task, status)
                                    # Stage events returned by ResultCollector
                                    # (qa.run-requested, dev.mr-created, etc.)
                                    # in the same local transaction as task updates.
                                    if events:
                                        for evt in events:
                                            await uow.outbox.add(evt)
                                        staged_events.extend(events)
                                else:
                                    # No GitLab client — just mark security_scanning
                                    await repo.update_status(task.id, SECURITY_SCANNING)
                                    logger.warning(
                                        "gitlab_not_configured",
                                        task_id=task.id,
                                        msg="Cannot run result collection pipeline",
                                    )
                    except Exception as poll_err:
                        logger.error(
                            "poll_workflow_error",
                            task_id=task.id,
                            error=str(poll_err),
                            exc_info=True,
                        )
                        FORGE_POLL_ERRORS.inc()

                # C3: Start pending tasks when slots open
                active_count = await repo.count_active_workflows()
                if active_count < settings.dev_max_concurrent_workflows:
                    slots = settings.dev_max_concurrent_workflows - active_count
                    pending = await repo.list_pending_tasks(limit=slots)
                    for task in pending:
                        try:
                            events = await _start_pending_task(task, repo, log_repo)
                            for evt in events:
                                await uow.outbox.add(evt)
                            staged_events.extend(events)
                        except Exception as e:
                            logger.error(
                                "pending_task_start_error",
                                task_id=task.id,
                                error=str(e),
                                exc_info=True,
                            )

                # C4: Re-enter pipeline for planning tasks (QA retry re-entry)
                active_count = await repo.count_active_workflows()
                if active_count < settings.dev_max_concurrent_workflows:
                    slots = settings.dev_max_concurrent_workflows - active_count
                    planning = await repo.list_planning_tasks(limit=slots)
                    for task in planning:
                        # Only re-enter if this is a retry (retry_count > 0)
                        if task.retry_count > 0 and getattr(task, "native_child", None) is None:
                            try:
                                events = await _start_pending_task(task, repo, log_repo)
                                for evt in events:
                                    await uow.outbox.add(evt)
                                staged_events.extend(events)
                            except Exception as e:
                                logger.error(
                                    "planning_retry_error",
                                    task_id=task.id,
                                    error=str(e),
                                    exc_info=True,
                                )

                if settings.native_executor_enabled:
                    for task in await repo.list_native_rework_tasks():
                        await _start_pending_task(task, repo, log_repo)

                await uow.commit()
            else:
                logger.debug("reconcile_lock_not_acquired")
                return
            if staged_events:
                await agent.publish_staged_dev_events(staged_events)
        if settings.native_executor_enabled:
            await agent.reconcile_native_dispatch()
    except Exception as e:
        FORGE_POLL_ERRORS.inc()
        logger.error("reconcile_error", error=str(e), exc_info=True)


async def _start_pending_task(task, repo, log_repo) -> list[Event]:
    """Start a pending/planning task through the plan-and-execute pipeline."""
    from ..models.schemas import RiskLevel, SanitizedTask

    agent = _get_agent()

    try:
        intake = await log_repo.get_original_intake(task.id)
    except AmbiguousWorkflowLogError:
        logger.warning("pending_task_workflow_log_ambiguous", task_id=task.id)
        return []

    if intake is not None:
        data = intake.workflow_json
        try:
            sanitized = SanitizedTask.model_validate(data.get("task_input") if isinstance(data, dict) else None)
        except ValidationError:
            logger.warning("pending_task_workflow_input_invalid", task_id=task.id)
            return []
        if sanitized.wp_id != task.wp_id:
            logger.warning("pending_task_workflow_input_mismatch", task_id=task.id)
            return []
    else:
        sanitized = SanitizedTask(
            title=task.task_title or "",
            description="",
            estimated_hours=8,
            wp_id=task.wp_id,
            risk_level=RiskLevel(task.risk_level) if task.risk_level else RiskLevel.MEDIUM,
        )
    if getattr(task, "native_child", None) is not None and (
        not settings.native_executor_enabled or intake is None
    ):
        return []
    risk = sanitized.risk_level

    events = await agent.plan_and_execute_existing_task(
        sanitized=sanitized,
        task_record=task,
        repo=repo,
        log_repo=log_repo,
        risk=risk,
        trace_id=intake.trace_id if intake is not None else None,
    )
    if events:
        logger.info("pending_task_started", task_id=task.id, event_count=len(events))
    return events


async def _expire_stale() -> None:
    """Expire pending tasks older than 24 hours."""
    try:
        _get_agent()
    except RuntimeError:
        return

    try:
        async with SqlAlchemyDevSessionUnitOfWorkFactory(db_manager)() as uow:
            expired = await _scheduler_use_case.expire_stale_pending(
                uow.tasks,
                hours=24,
            )
            if expired > 0:
                logger.info("expired_stale_tasks", count=expired)
            await uow.commit()
    except Exception as e:
        logger.error("expire_stale_error", error=str(e), exc_info=True)
