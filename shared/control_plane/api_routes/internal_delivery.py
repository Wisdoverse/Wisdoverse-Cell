"""Owner-only read of live native child authorization."""

from fastapi import APIRouter, Depends, Request, Response

from shared.api import raise_control_plane_api_error, raise_internal_auth_not_configured
from shared.config import settings
from shared.middleware.internal_auth import verify_internal_key
from shared.schemas.native_delivery import NativeChildAuthorization

from ..database import control_plane_db_manager
from ..domain.execution_policy import ExecutionDenied
from ..parent_delivery_gateway import ParentDeliveryGateway
from ..parent_delivery_use_cases import ParentDelivery
from ..unit_of_work import ControlPlaneUnitOfWork


def create_internal_delivery_router(session_provider=None) -> APIRouter:
    router = APIRouter(prefix="/api/v1/internal/native-delivery", include_in_schema=False)
    provider = session_provider or control_plane_db_manager.async_session

    async def get_uow():
        async with provider() as session:
            yield ControlPlaneUnitOfWork(session)

    @router.post("/authorize", status_code=204)
    async def authorize_child(
        body: NativeChildAuthorization, request: Request,
        uow: ControlPlaneUnitOfWork = Depends(get_uow),
    ) -> Response:
        if not settings.internal_service_key.strip():
            raise_internal_auth_not_configured()
        await verify_internal_key(request)
        try:
            await ParentDelivery(uow, ParentDeliveryGateway()).authorize_child(body)
            await uow.commit()
        except ExecutionDenied as exc:
            raise_control_plane_api_error(status_code=exc.status_code, detail=exc.reason)
        return Response(status_code=204)

    return router
