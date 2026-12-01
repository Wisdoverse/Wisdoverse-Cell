"""Call the control-plane owner for current native dispatch authority."""

import asyncio

import httpx

from shared.config import settings
from shared.schemas.native_delivery import NativeChildAuthorization


async def authorize_native_child(request: NativeChildAuthorization) -> bool:
    if not (settings.native_executor_enabled and settings.delivery_handoff_enabled):
        return False
    if not settings.delivery_context_base_url or not settings.internal_service_key.strip():
        raise RuntimeError("Native child authority is not configured")
    async with (
        asyncio.timeout(10),
        httpx.AsyncClient(follow_redirects=False, trust_env=False) as client,
    ):
        response = await client.post(
            settings.delivery_context_base_url.rstrip("/") + "/api/v1/internal/native-delivery/authorize",
            json=request.model_dump(mode="json"),
            headers={"X-Internal-Key": settings.internal_service_key, "X-API-Key": settings.pm_api_key},
        )
    if response.status_code in {404, 409}:
        return False
    response.raise_for_status()
    return response.status_code == 204
