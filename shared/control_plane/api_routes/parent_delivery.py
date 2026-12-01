"""Operator routes for native parent delivery."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query

from shared.api import raise_control_plane_api_error

from ..domain.execution_policy import ExecutionDenied
from ..operator_auth import OperatorPrincipal, require_operator
from ..parent_delivery_gateway import ParentDeliveryGateway
from ..parent_delivery_use_cases import ParentDelivery, ParentDeliverySelector
from ..unit_of_work import ControlPlaneUnitOfWork
from .dependencies import CompanyResolver, UnitOfWorkDependency


def create_parent_delivery_router(
    *,
    get_uow: UnitOfWorkDependency,
    resolve_company: CompanyResolver,
) -> APIRouter:
    router = APIRouter(prefix="/work-items/{work_item_id}/delivery")

    @router.get("")
    async def get_parent_delivery(
        work_item_id: str,
        selectors: Annotated[ParentDeliverySelector, Query()],
        uow: ControlPlaneUnitOfWork = Depends(get_uow),
    ):
        try:
            return await ParentDelivery(uow, ParentDeliveryGateway()).read(
                resolve_company(selectors.company_id),
                work_item_id,
                selectors,
            )
        except ExecutionDenied as exc:
            raise_control_plane_api_error(status_code=exc.status_code, detail=exc.reason)

    @router.post("/start")
    async def start_parent_delivery(
        work_item_id: str,
        body: ParentDeliverySelector,
        uow: ControlPlaneUnitOfWork = Depends(get_uow),
        principal: OperatorPrincipal = Depends(require_operator),
    ):
        try:
            result = await ParentDelivery(uow, ParentDeliveryGateway()).start(
                resolve_company(body.company_id),
                work_item_id,
                body,
                principal.actor_id,
            )
            await uow.commit()
            return result
        except ExecutionDenied as exc:
            raise_control_plane_api_error(status_code=exc.status_code, detail=exc.reason)

    @router.post("/complete")
    async def complete_parent_delivery(
        work_item_id: str,
        body: ParentDeliverySelector,
        uow: ControlPlaneUnitOfWork = Depends(get_uow),
        principal: OperatorPrincipal = Depends(require_operator),
    ):
        try:
            result = await ParentDelivery(uow, ParentDeliveryGateway()).complete(
                resolve_company(body.company_id),
                work_item_id,
                body,
                principal.actor_id,
            )
            await uow.commit()
            return result
        except ExecutionDenied as exc:
            raise_control_plane_api_error(status_code=exc.status_code, detail=exc.reason)

    return router
