"""Capability-bound execution controls and explicit operator recovery."""

from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field, StrictBool, field_validator

from shared.api import raise_control_plane_api_error

from ..domain.execution_policy import ExecutionDenied
from ..operator_auth import OperatorPrincipal, require_operator
from ..store_factory import ControlPlaneStores
from ..unit_of_work import ControlPlaneUnitOfWork
from .dependencies import StoresDependency, UnitOfWorkDependency


class ExecutionControlRequest(BaseModel):
    company_id: str = Field(min_length=1, max_length=48)
    action: str = Field(pattern="^(pause|resume|terminate)$")
    reason: str = Field(min_length=1, max_length=4000)


class ExecutionRecoveryRequest(BaseModel):
    company_id: str = Field(min_length=1, max_length=48)
    reason: str = Field(min_length=1, max_length=4000)
    effects_reconciled: StrictBool

    @field_validator("reason")
    @classmethod
    def require_nonblank_reason(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Reason must contain a non-whitespace character.")
        return value


class UnresolvedExecutionLeaseItem(BaseModel):
    run_id: str
    resource_id: str
    agent_id: str | None
    state: Literal["running", "recovery_required"]
    created_at: datetime
    expires_at: datetime
    expired: bool


class UnresolvedExecutionListResponse(BaseModel):
    items: list[UnresolvedExecutionLeaseItem]
    next_cursor: str | None


def create_execution_router(
    *, get_stores: StoresDependency, get_uow: UnitOfWorkDependency
) -> APIRouter:
    router = APIRouter()

    @router.get("/executions/unresolved")
    async def list_unresolved_executions(
        company_id: str = Query(min_length=1, max_length=48, pattern=r"^[^\x00]+$"),
        cursor: str | None = Query(default=None, min_length=1, max_length=48, pattern=r"^[^\x00]+$"),
        limit: int = Query(default=50, ge=1, le=100),
        stores: ControlPlaneStores = Depends(get_stores),
        principal: OperatorPrincipal = Depends(require_operator),
    ) -> UnresolvedExecutionListResponse:
        principal.require("control-plane:read", company_id)
        try:
            items, next_cursor = await stores.executions.list_unresolved(
                company_id=company_id,
                cursor=cursor,
                limit=limit,
            )
        except ExecutionDenied as exc:
            raise_control_plane_api_error(status_code=exc.status_code, detail=exc.reason)
        return UnresolvedExecutionListResponse.model_validate(
            {"items": items, "next_cursor": next_cursor}
        )

    @router.post("/executions/{run_id}/control")
    async def control(
        run_id: str,
        body: ExecutionControlRequest,
        uow: ControlPlaneUnitOfWork = Depends(get_uow),
        principal: OperatorPrincipal = Depends(require_operator),
    ):
        principal.require("execution:control", body.company_id)
        try:
            result = await uow.stores.executions.request_control(
                run_id=run_id,
                company_id=body.company_id,
                action=body.action,
                reason=body.reason,
                actor_id=principal.actor_id,
            )
        except ExecutionDenied as exc:
            raise_control_plane_api_error(status_code=exc.status_code, detail=exc.reason)
        await uow.commit()
        return result

    @router.post("/executions/{run_id}/recover")
    async def recover(
        run_id: str,
        body: ExecutionRecoveryRequest,
        uow: ControlPlaneUnitOfWork = Depends(get_uow),
        principal: OperatorPrincipal = Depends(require_operator),
    ):
        principal.require("execution:recover", body.company_id)
        if body.effects_reconciled is not True:
            raise_control_plane_api_error(status_code=409, detail="external_effect_review_required")
        try:
            result = await uow.stores.executions.recover(
                run_id=run_id,
                company_id=body.company_id,
                reason=body.reason,
                actor_id=principal.actor_id,
            )
        except ExecutionDenied as exc:
            raise_control_plane_api_error(status_code=exc.status_code, detail=exc.reason)
        await uow.commit()
        return result

    return router
