"""Authenticated operator review queues a confirmed requirement for PJM."""

from typing import NoReturn

from fastapi import APIRouter, Depends, Header, Path, Query, Request

from shared.api import raise_api_error
from shared.config import settings
from shared.control_plane.operator_auth import OperatorPrincipal, require_operator
from shared.middleware.internal_auth import verify_internal_key

from ..adapters.delivery_context import HttpDeliveryContextVerifier
from ..core.delivery_handoff import DeliveryHandoffUseCase
from ..core.domain.delivery_handoff import (
    DeliveryConfirmCommand,
    DeliveryHandoffCommand,
    DeliveryHandoffReceipt,
    DeliveryIntakeScope,
    DeliveryReviewSnapshot,
)
from ..core.requirement_mutation_workflow import RequirementMutationSideEffectPublisher
from ..db.database import db_manager
from ..db.delivery_handoff import SqlAlchemyDeliveryHandoffStore
from ..db.executor_ledger import executor_ledger
from ..service import get_agent

router = APIRouter(prefix="/api/v1/requirements", tags=["delivery-handoff"])


def get_handoff_use_case(request: Request) -> DeliveryHandoffUseCase:
    if not settings.delivery_handoff_enabled or not settings.delivery_context_base_url:
        raise_api_error(
            status_code=503, code="delivery.disabled", message="delivery_handoff_disabled"
        )
    return DeliveryHandoffUseCase(
        SqlAlchemyDeliveryHandoffStore(db_manager.session),
        company_id=settings.control_plane_company_id,
        context_verifier=HttpDeliveryContextVerifier(
            settings.delivery_context_base_url,
            authorization=request.headers.get("X-Control-Plane-Operator-Token", ""),
            internal_key=settings.internal_service_key,
            api_key=settings.pm_api_key,
        ),
        intake_ledger=executor_ledger if settings.native_executor_enabled else None,
    )


async def _require_native_review(request: Request, principal: OperatorPrincipal) -> None:
    if not settings.native_executor_enabled:
        raise_api_error(
            status_code=503, code="delivery.native_disabled", message="native_executor_disabled"
        )
    await verify_internal_key(request)
    principal.require("control-plane:read", settings.control_plane_company_id)


def _raise_delivery_error(exc: ValueError) -> NoReturn:
    code = str(exc)
    raise_api_error(
        status_code=404 if code == "requirement_not_found" else 409,
        code=f"delivery.{code}",
        message=code,
    )


@router.get("/{requirement_id}/delivery-review", response_model=DeliveryReviewSnapshot)
async def review_delivery_handoff(
    request: Request,
    requirement_id: str = Path(min_length=1, max_length=32),
    control_plane_run_id: str | None = Query(
        default=None, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}$"
    ),
    goal_id: str | None = Query(default=None, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}$"),
    work_item_id: str | None = Query(default=None, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}$"),
    principal: OperatorPrincipal = Depends(require_operator),
    use_case: DeliveryHandoffUseCase = Depends(get_handoff_use_case),
) -> DeliveryReviewSnapshot:
    principal.require("work:execute", settings.control_plane_company_id)
    scope = None
    if control_plane_run_id or goal_id or work_item_id:
        if not (control_plane_run_id and goal_id and work_item_id):
            raise_api_error(
                status_code=422,
                code="delivery.intake_scope_incomplete",
                message="delivery_intake_scope_incomplete",
            )
        await _require_native_review(request, principal)
        scope = DeliveryIntakeScope(
            company_id=settings.control_plane_company_id,
            control_plane_run_id=control_plane_run_id,
            goal_id=goal_id,
            work_item_id=work_item_id,
        )
    try:
        return await use_case.review(requirement_id, scope)
    except ValueError as exc:
        _raise_delivery_error(exc)


def _get_confirmation_side_effects() -> RequirementMutationSideEffectPublisher:
    return get_agent().mutation_side_effects


@router.put("/{requirement_id}/delivery-confirm", response_model=DeliveryReviewSnapshot)
async def confirm_delivery_requirement(
    request: Request,
    command: DeliveryConfirmCommand,
    requirement_id: str = Path(min_length=1, max_length=32),
    principal: OperatorPrincipal = Depends(require_operator),
    use_case: DeliveryHandoffUseCase = Depends(get_handoff_use_case),
    side_effects: RequirementMutationSideEffectPublisher = Depends(_get_confirmation_side_effects),
) -> DeliveryReviewSnapshot:
    principal.require("work:execute", command.company_id)
    await _require_native_review(request, principal)
    try:
        return await use_case.confirm(
            requirement_id,
            command,
            confirmed_by=principal.actor_id,
            side_effects=side_effects,
        )
    except ValueError as exc:
        _raise_delivery_error(exc)


@router.post("/{requirement_id}/delivery-handoff", response_model=DeliveryHandoffReceipt)
async def queue_delivery_handoff(
    request: Request,
    command: DeliveryHandoffCommand,
    requirement_id: str = Path(min_length=1, max_length=32),
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=64),
    trace_id: str | None = Header(default=None, alias="X-Trace-ID", max_length=64),
    principal: OperatorPrincipal = Depends(require_operator),
    use_case: DeliveryHandoffUseCase = Depends(get_handoff_use_case),
) -> DeliveryHandoffReceipt:
    principal.require("work:execute", command.company_id)
    if command.native_intake is not None:
        await _require_native_review(request, principal)
    try:
        return await use_case.execute(
            requirement_id,
            command,
            reviewed_by=principal.actor_id,
            idempotency_key=idempotency_key,
            trace_id=trace_id,
        )
    except ValueError as exc:
        _raise_delivery_error(exc)
