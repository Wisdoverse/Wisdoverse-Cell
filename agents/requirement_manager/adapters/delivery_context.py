"""Read-only HTTP verification against the independently owned Control Plane."""

from typing import Any
from urllib.parse import quote

import httpx

from ..core.domain.delivery_handoff import DeliveryHandoffCommand, DeliveryIntakeScope


class HttpDeliveryContextVerifier:
    def __init__(
        self,
        base_url: str,
        *,
        authorization: str,
        internal_key: str = "",
        api_key: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not base_url:
            raise ValueError("delivery_context_endpoint_required")
        self._base_url = base_url.rstrip("/")
        self._authorization = authorization
        self._internal_key = internal_key
        self._api_key = api_key
        self._transport = transport

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self._base_url,
            timeout=10,
            follow_redirects=False,
            transport=self._transport,
            headers={
                "X-Control-Plane-Operator-Token": self._authorization,
                "X-Internal-Key": self._internal_key,
                **({"X-API-Key": self._api_key} if self._api_key else {}),
            },
        )

    async def get_intake_run(self, scope: DeliveryIntakeScope) -> dict[str, Any]:
        try:
            async with self._client() as client:
                response = await client.get(
                    f"/api/v1/control-plane/runs/{scope.control_plane_run_id}",
                    params={"company_id": scope.company_id},
                )
                response.raise_for_status()
                run = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ValueError("delivery_intake_run_unavailable") from exc
        if not isinstance(run, dict):
            raise ValueError("delivery_intake_run_unavailable")
        return run

    async def verify(self, command: DeliveryHandoffCommand | DeliveryIntakeScope) -> None:
        try:
            async with self._client() as client:
                goal = await client.get(f"/api/v1/control-plane/goals/{quote(command.goal_id, safe='')}")
                work = await client.get(
                    f"/api/v1/control-plane/work-items/{quote(command.work_item_id, safe='')}"
                )
                goal.raise_for_status()
                work.raise_for_status()
                try:
                    goal_data, work_data = goal.json(), work.json()
                except ValueError as exc:
                    raise ValueError("delivery_context_unavailable") from exc
            if not isinstance(goal_data, dict) or not isinstance(work_data, dict):
                raise ValueError("delivery_context_unavailable")
            if (
                goal_data.get("company_id") != command.company_id
                or goal_data.get("goal_id") != command.goal_id
                or work_data.get("company_id") != command.company_id
                or work_data.get("work_item_id") != command.work_item_id
                or work_data.get("goal_id") != command.goal_id
                or work_data.get("status") not in {
                    "queued",
                    "ready",
                    "running",
                    "blocked",
                    "awaiting_approval",
                    "failed",
                }
            ):
                raise ValueError("delivery_context_mismatch")
        except (httpx.HTTPError, TypeError) as exc:
            raise ValueError("delivery_context_unavailable") from exc
