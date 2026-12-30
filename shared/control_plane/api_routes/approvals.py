"""Approval HTTP routes for the Control Plane API."""

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from shared.api import raise_control_plane_api_error

from ..approval_gate import ApprovalRequiredError
from ..approval_ports import ApprovalCursorError
from ..approval_use_cases import list_approvals as list_approvals_from_store
from ..approval_use_cases import resolve_approval
from ..domain.approval_request import (
    ApprovalReviewMismatchError,
    InvalidApprovalTransitionError,
)
from ..evolution_proposal_use_cases import apply_approval_resolution_to_linked_proposal
from ..models import ApprovalRequest
from ..operator_auth import OperatorPrincipal, require_operator
from ..store_factory import ControlPlaneStores
from ..unit_of_work import ControlPlaneUnitOfWork
from .dependencies import CompanyResolver, StoresDependency, UnitOfWorkDependency


class ApprovalActionRequest(BaseModel):
    resolved_by: str = Field(default="api", min_length=1, max_length=128)
    reviewed_intent_hash: str | None = None


class ApprovalListResponse(BaseModel):
    approvals: list[ApprovalRequest]
    next_cursor: str | None


def create_approval_router(
    *,
    get_stores: StoresDependency,
    get_uow: UnitOfWorkDependency,
    resolve_company: CompanyResolver,
) -> APIRouter:
    router = APIRouter()

    @router.get("/approvals")
    async def list_approvals(
        company_id: str | None = None,
        status: str | None = None,
        run_id: str | None = None,
        trace_id: str | None = None,
        work_item_id: str | None = None,
        cursor: str | None = Query(default=None, min_length=1, max_length=48, pattern=r"^[^\x00]+$"),
        limit: int = Query(default=50, ge=1, le=200),
        stores: ControlPlaneStores = Depends(get_stores),
    ) -> ApprovalListResponse:
        try:
            rows = await list_approvals_from_store(
                stores.approvals,
                company_id=resolve_company(company_id),
                status=status,
                run_id=run_id,
                trace_id=trace_id,
                work_item_id=work_item_id,
                cursor=cursor,
                limit=limit + 1,
            )
        except ApprovalCursorError as exc:
            raise_control_plane_api_error(status_code=400, detail=str(exc))
        page = rows[:limit]
        return ApprovalListResponse(
            approvals=page,
            next_cursor=page[-1].approval_id if len(rows) > limit else None,
        )

    @router.post(
        "/approvals/{approval_id}/approve",
        responses={
            409: {
                "description": (
                    "Review confirmation failed with `heartbeat_review_mismatch`, "
                    "`native_wbs_review_mismatch`, or `work_item_owner_changed`."
                ),
            },
        },
    )
    async def approve(
        approval_id: str,
        body: ApprovalActionRequest,
        uow: ControlPlaneUnitOfWork = Depends(get_uow),
        principal: OperatorPrincipal = Depends(require_operator),
    ):
        stores = uow.stores
        store = stores.approvals
        try:
            decision = await resolve_approval(
                store,
                approval_id=approval_id,
                resolved_by=principal.actor_id,
                approved=True,
                reviewed_intent_hash=(
                    None if principal.is_development_fallback else body.reviewed_intent_hash
                ),
            )
        except ApprovalReviewMismatchError as exc:
            decision = None
            review_error = str(exc)
        except ApprovalRequiredError as exc:
            raise_control_plane_api_error(status_code=404, detail=str(exc))
        except InvalidApprovalTransitionError:
            raise_control_plane_api_error(
                status_code=400,
                detail="invalid_approval_transition",
            )
        else:
            await apply_approval_resolution_to_linked_proposal(
                stores.evolution_proposals,
                approval_id=approval_id,
                resolved_by=principal.actor_id,
                approved=True,
            )
        await uow.commit()
        if decision is None:
            raise_control_plane_api_error(status_code=409, detail=review_error)
        return decision.__dict__

    @router.post("/approvals/{approval_id}/reject")
    async def reject(
        approval_id: str,
        body: ApprovalActionRequest,
        uow: ControlPlaneUnitOfWork = Depends(get_uow),
        principal: OperatorPrincipal = Depends(require_operator),
    ):
        stores = uow.stores
        store = stores.approvals
        try:
            decision = await resolve_approval(
                store,
                approval_id=approval_id,
                resolved_by=principal.actor_id,
                approved=False,
            )
        except ApprovalRequiredError as exc:
            raise_control_plane_api_error(status_code=404, detail=str(exc))
        except InvalidApprovalTransitionError:
            raise_control_plane_api_error(
                status_code=400,
                detail="invalid_approval_transition",
            )
        await apply_approval_resolution_to_linked_proposal(
            stores.evolution_proposals,
            approval_id=approval_id,
            resolved_by=principal.actor_id,
            approved=False,
        )
        await uow.commit()
        return decision.__dict__

    return router
