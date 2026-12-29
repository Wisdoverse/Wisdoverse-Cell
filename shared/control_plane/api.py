"""FastAPI router for the shared control-plane ledger."""

from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from shared.config import settings
from shared.infra.budget_events import publish_budget_usage_recorded
from shared.utils.logger import get_logger

from .api_routes.agents import create_agent_router
from .api_routes.approvals import create_approval_router
from .api_routes.artifacts import create_artifact_router
from .api_routes.audit import create_audit_router
from .api_routes.audit_export import create_audit_export_router
from .api_routes.budgets import create_budget_router
from .api_routes.companies import create_company_router
from .api_routes.company_templates import create_company_template_router
from .api_routes.decisions import create_decision_router
from .api_routes.evolution_evaluations import create_evolution_evaluation_router
from .api_routes.evolution_proposals import create_evolution_proposal_router
from .api_routes.evolution_releases import create_evolution_release_router
from .api_routes.executions import create_execution_router
from .api_routes.goals import create_goal_router
from .api_routes.knowledge import create_knowledge_router
from .api_routes.operating_metrics import create_operating_metrics_router
from .api_routes.parent_delivery import create_parent_delivery_router
from .api_routes.retention import create_retention_router
from .api_routes.runs import create_run_router
from .api_routes.work_items import create_work_item_router
from .database import control_plane_db_manager
from .models import BudgetUsage
from .operator_auth import _action, _route_path, authorize_control_plane_request, require_operator
from .store_factory import ControlPlaneStores
from .unit_of_work import ControlPlaneUnitOfWork

SessionProvider = Callable[[], AbstractAsyncContextManager[AsyncSession]]
logger = get_logger("control_plane.api")


async def _publish_reconciled_budget_usage(usage: BudgetUsage, source_agent_id: str) -> None:
    try:
        await publish_budget_usage_recorded(
            company_id=usage.company_id,
            usage_id=usage.usage_id,
            budget_id=usage.budget_id,
            cost_usd=usage.cost_usd,
            model=usage.model,
            source_agent_id=source_agent_id,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            run_id=usage.run_id,
            trace_id=usage.trace_id,
        )
    except Exception:
        logger.warning("budget_reconciliation_notification_failed", usage_id=usage.usage_id)


def create_control_plane_router(
    *,
    session_provider: SessionProvider | None = None,
) -> APIRouter:
    provider = session_provider or control_plane_db_manager.session
    router = APIRouter(prefix="/api/v1/control-plane", tags=["control-plane"],
                      dependencies=[Depends(authorize_control_plane_request)])

    async def get_session(request: Request) -> AsyncGenerator[AsyncSession, None]:
        # Resource authorization and the route share FastAPI's request-scoped dependency.
        session_context = (
            control_plane_db_manager.async_session()
            if session_provider is None and request.method not in {"GET", "HEAD"}
            else provider()
        )
        async with session_context as session:
            yield session

    async def get_stores(
        session: AsyncSession = Depends(get_session),
    ) -> AsyncGenerator[ControlPlaneStores, None]:
        yield ControlPlaneStores(session)

    async def get_uow(
        session: AsyncSession = Depends(get_session),
    ) -> AsyncGenerator[ControlPlaneUnitOfWork, None]:
        uow = ControlPlaneUnitOfWork(session)
        try:
            yield uow
        except Exception:
            if not uow.completed:
                await uow.rollback()
            raise
        finally:
            if not uow.completed:
                await uow.rollback()

    def resolve_company(company_id: str | None) -> str:
        return company_id or settings.control_plane_company_id

    async def authorize_resource(request: Request, stores: ControlPlaneStores = Depends(get_stores)):
        principal = await require_operator(request)
        lookups = {
            "approval_id": stores.approvals.get_approval,
            "run_id": stores.agent_runs.get_agent_run,
            "artifact_id": stores.artifacts.get_artifact,
            "goal_id": stores.goals.get_goal,
            "proposal_id": stores.evolution_proposals.get_evolution_proposal,
            "work_item_id": stores.work_items.get_work_item,
        }
        for parameter, lookup in lookups.items():
            identifier = request.path_params.get(parameter)
            if identifier:
                record = await lookup(identifier)
                if record is not None:
                    principal.require(_action(request.method, _route_path(request)), record.company_id)

    router.dependencies.append(Depends(authorize_resource))

    async def get_evaluation_store(uow: ControlPlaneUnitOfWork = Depends(get_uow)):
        yield uow.stores.evolution_evaluations

    async def get_operating_metrics_store(uow: ControlPlaneUnitOfWork = Depends(get_uow)):
        await uow.begin_read_snapshot()
        yield uow.stores.operating_metrics

    router.include_router(create_company_template_router(get_uow=get_uow))
    router.include_router(create_audit_export_router(get_stores=get_stores))
    router.include_router(create_retention_router(get_uow=get_uow))
    router.include_router(create_operating_metrics_router(get_store=get_operating_metrics_store))
    router.include_router(create_parent_delivery_router(
        get_uow=get_uow, resolve_company=resolve_company,
    ))
    router.include_router(create_execution_router(get_stores=get_stores, get_uow=get_uow))
    router.include_router(create_evolution_release_router(get_uow=get_uow))
    router.include_router(create_knowledge_router(
        get_stores=get_stores, get_uow=get_uow, resolve_company=resolve_company))
    router.include_router(create_evolution_evaluation_router(
        get_store=get_evaluation_store, get_uow=get_uow, resolve_company=resolve_company))

    router.include_router(
        create_company_router(
            get_stores=get_stores,
            get_uow=get_uow,
        )
    )

    router.include_router(
        create_goal_router(
            get_stores=get_stores,
            get_uow=get_uow,
            resolve_company=resolve_company,
        )
    )

    router.include_router(
        create_work_item_router(
            get_stores=get_stores,
            get_uow=get_uow,
            resolve_company=resolve_company,
        )
    )

    router.include_router(
        create_decision_router(
            get_stores=get_stores,
            get_uow=get_uow,
            resolve_company=resolve_company,
        )
    )

    router.include_router(
        create_artifact_router(
            get_stores=get_stores,
            get_uow=get_uow,
            resolve_company=resolve_company,
        )
    )

    router.include_router(
        create_evolution_proposal_router(
            get_stores=get_stores,
            get_uow=get_uow,
            resolve_company=resolve_company,
        )
    )

    router.include_router(
        create_run_router(
            get_stores=get_stores,
            resolve_company=resolve_company,
        )
    )

    router.include_router(
        create_agent_router(
            get_stores=get_stores,
            get_uow=get_uow,
            resolve_company=resolve_company,
        )
    )

    router.include_router(
        create_approval_router(
            get_stores=get_stores,
            get_uow=get_uow,
            resolve_company=resolve_company,
        )
    )

    router.include_router(
        create_budget_router(
            get_stores=get_stores,
            get_uow=get_uow,
            resolve_company=resolve_company,
            publish_usage=_publish_reconciled_budget_usage,
        )
    )

    router.include_router(
        create_audit_router(
            get_stores=get_stores,
            resolve_company=resolve_company,
        )
    )

    return router
