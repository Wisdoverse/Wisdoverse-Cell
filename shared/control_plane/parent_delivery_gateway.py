"""Bounded read-through to the owners of PJM rosters and Dev evidence."""

import asyncio
from typing import Literal, TypeVar

import httpx
from pydantic import BaseModel, ConfigDict, Field

from shared.config import settings
from shared.schemas.native_delivery import (
    BoundedId,
    Digest,
    EventId,
    NativeChildProjectionRequest,
    NativeChildProjectionResponse,
    WorkPackageNumber,
)

from .domain.execution_policy import ExecutionDenied

Response = TypeVar("Response", bound=BaseModel)


class PJMDeliveryProjection(BaseModel):
    model_config = ConfigDict(strict=True)

    status: Literal[
        "pending_approval",
        "ready_for_release",
        "writing",
        "rejected",
        "reconciliation_required",
        "released",
    ]
    delivery_context: dict
    parent_wp_id: WorkPackageNumber
    wbs_approval_id: BoundedId | None
    dev_handoff_event_id: EventId | None = None
    child_wp_ids: list[WorkPackageNumber] = Field(max_length=100)
    child_task_hashes: dict[str, Digest] = Field(default_factory=dict, max_length=100)


class ParentDeliveryGateway:
    async def get_roster(self, parent_wp_id: int, scope: dict) -> PJMDeliveryProjection:
        return await self._request(
            "GET",
            f"{settings.pjm_agent_url.rstrip('/')}/api/v1/pm/decompose/{parent_wp_id}/delivery",
            PJMDeliveryProjection,
            params=scope,
            pjm=True,
        )

    async def release_roster(self, parent_wp_id: int, scope: dict) -> PJMDeliveryProjection:
        return await self._request(
            "POST",
            f"{settings.pjm_agent_url.rstrip('/')}/api/v1/pm/decompose/{parent_wp_id}/delivery/release",
            PJMDeliveryProjection,
            payload=scope,
            pjm=True,
        )

    async def get_children(
        self, request: NativeChildProjectionRequest
    ) -> NativeChildProjectionResponse:
        return await self._request(
            "POST",
            f"{settings.delivery_native_dev_base_url.rstrip('/')}/api/v1/dev/native-delivery/children",
            NativeChildProjectionResponse,
            payload=request.model_dump(mode="json"),
        )

    async def _request(
        self,
        method: str,
        url: str,
        response_model: type[Response],
        *,
        params: dict | None = None,
        payload: dict | None = None,
        pjm: bool = False,
    ) -> Response:
        if not settings.internal_service_key.strip() or (
            pjm and not settings.delivery_release_api_key.strip()
        ):
            raise ExecutionDenied("delivery_service_auth_not_configured", 503)
        headers = {"X-Internal-Key": settings.internal_service_key, "X-API-Key": settings.pm_api_key}
        if pjm:
            headers["X-Delivery-Release-Key"] = settings.delivery_release_api_key.strip()
        try:
            async with (
                asyncio.timeout(30),
                httpx.AsyncClient(timeout=30, follow_redirects=False, trust_env=False) as client,
            ):
                async with client.stream(
                    method, url, params=params, json=payload, headers=headers
                ) as response:
                    if response.status_code == 404:
                        raise ExecutionDenied("delivery_scope_not_found", 404)
                    if response.status_code == 409:
                        raise ExecutionDenied("delivery_owner_conflict")
                    response.raise_for_status()
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > 1_000_000:
                            raise ExecutionDenied("delivery_owner_contract_invalid", 502)
            return response_model.model_validate_json(body)
        except (httpx.HTTPError, TimeoutError) as exc:
            raise ExecutionDenied("delivery_owner_unavailable", 502) from exc
        except ValueError as exc:
            if isinstance(exc, ExecutionDenied):
                raise
            raise ExecutionDenied("delivery_owner_contract_invalid", 502) from exc
