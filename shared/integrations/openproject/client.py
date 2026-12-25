"""
OpenProject API Client

Async OpenProject REST API client based on httpx, with retry and optimistic lock
support.
"""
import asyncio
from typing import Any, Optional, cast

import httpx

from shared.config import settings
from shared.core.openproject_records import OpenProjectWorkPackage
from shared.utils.logger import get_logger

logger = get_logger("openproject.client")

MAX_RETRIES = 3
RETRY_DELAY = 1.0
RETRY_BACKOFF = 2.0
RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503, 504}


class OpenProjectCollectionError(RuntimeError):
    """OpenProject did not return a complete work-package collection."""


class OpenProjectClient:
    """OpenProject API client with Basic Auth and retry."""

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
    ):
        self.base_url = (base_url or settings.openproject_url).rstrip("/")
        self.api_key = api_key or settings.openproject_api_key.get_secret_value()
        self._client: Optional[httpx.AsyncClient] = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                auth=("apikey", self.api_key),
                headers={"Content-Type": "application/json"},
                timeout=30.0,
            )
        return self._client

    async def close(self):
        if self._client and not self._client.is_closed:
            await self._client.aclose()

    async def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        """Execute HTTP request with retry logic."""
        client = await self._get_client()
        last_exc = None

        for attempt in range(MAX_RETRIES):
            try:
                resp = await client.request(method, path, **kwargs)
                if resp.status_code in RETRYABLE_STATUS_CODES and attempt < MAX_RETRIES - 1:
                    delay = RETRY_DELAY * (RETRY_BACKOFF ** attempt)
                    logger.warning("op_request_retry", method=method, path=path,
                                   status=resp.status_code, attempt=attempt + 1, delay=delay)
                    await asyncio.sleep(delay)
                    continue
                resp.raise_for_status()
                return resp
            except (httpx.TimeoutException, httpx.ConnectError) as e:
                last_exc = e
                if attempt < MAX_RETRIES - 1:
                    delay = RETRY_DELAY * (RETRY_BACKOFF ** attempt)
                    logger.warning("op_request_retry", method=method, path=path,
                                   error=str(e), attempt=attempt + 1, delay=delay)
                    await asyncio.sleep(delay)
                else:
                    logger.error("op_request_failed", method=method, path=path, error=str(e))
            except httpx.HTTPStatusError as e:
                if e.response.status_code not in RETRYABLE_STATUS_CODES:
                    # Include response body for meaningful error messages (e.g. OP 422 details)
                    try:
                        body = e.response.json()
                        msg = body.get("message", e.response.text)
                    except Exception:
                        msg = e.response.text
                    raise httpx.HTTPStatusError(
                        message=f"{method} {path} → {e.response.status_code}: {msg}",
                        request=e.request,
                        response=e.response,
                    ) from None
                last_exc = e

        raise last_exc or Exception(f"Request {method} {path} failed after {MAX_RETRIES} attempts")

    async def get(self, path: str, params: dict | None = None) -> dict[str, Any]:
        resp = await self._request("GET", path, params=params)
        return resp.json()

    async def post(self, path: str, data: dict[str, Any]) -> dict[str, Any]:
        resp = await self._request("POST", path, json=data)
        return resp.json()

    async def patch(self, path: str, data: dict[str, Any]) -> dict[str, Any]:
        resp = await self._request("PATCH", path, json=data)
        return resp.json()

    async def delete(self, path: str) -> None:
        await self._request("DELETE", path)

    # ============ Business methods ============

    async def get_work_packages(
        self,
        project_id: int | None = None,
        filters: str | None = None,
        page_size: int = 100,
    ) -> list[OpenProjectWorkPackage]:
        """Get one page of work packages."""
        params: dict[str, Any] = {"pageSize": page_size}
        if filters:
            params["filters"] = filters
        path = f"/api/v3/projects/{project_id}/work_packages" if project_id else "/api/v3/work_packages"
        result = await self.get(path, params=params)
        return result.get("_embedded", {}).get("elements", [])

    async def get_all_work_packages(
        self,
        *,
        project_id: int | None = None,
        filters: str | None = None,
    ) -> list[OpenProjectWorkPackage]:
        """Get the complete collection using the server's offset metadata."""
        path = "/api/v3/work_packages"
        if project_id is not None:
            path = f"/api/v3/projects/{project_id}/work_packages"
        params: dict[str, Any] = {"sortBy": '[["id","asc"]]'}
        if filters:
            params["filters"] = filters

        work_packages: list[OpenProjectWorkPackage] = []
        seen_ids: set[int] = set()
        expected_total: int | None = None
        page_size = 100
        offset = 1

        while True:
            # HAL links can point outside the requested endpoint.
            try:
                page = await self.get(
                    path, params={**params, "offset": offset, "pageSize": page_size},
                )
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                raise OpenProjectCollectionError(
                    f"OpenProject collection request failed on page {offset} with HTTP {status}."
                ) from None
            except (httpx.HTTPError, ValueError):
                raise OpenProjectCollectionError(
                    f"OpenProject collection request failed on page {offset}."
                ) from None

            if not isinstance(page, dict) or page.get("_type") not in ("Collection", "WorkPackageCollection"):
                raise OpenProjectCollectionError(f"Invalid OpenProject collection on page {offset}.")
            total, count = page.get("total"), page.get("count")
            returned_offset, returned_size = page.get("offset"), page.get("pageSize")
            embedded = page.get("_embedded")
            elements = embedded.get("elements") if isinstance(embedded, dict) else None

            if (
                type(total) is not int
                or total < 0
                or (expected_total is not None and total != expected_total)
                or type(returned_offset) is not int
                or returned_offset != offset
                or type(returned_size) is not int
                or not 1 <= returned_size <= page_size
                or (offset > 1 and returned_size != page_size)
                or type(count) is not int
                or not isinstance(elements, list)
                or count != len(elements)
                or count != min(returned_size, total - len(work_packages))
            ):
                raise OpenProjectCollectionError(f"Inconsistent OpenProject collection on page {offset}.")

            for work_package in elements:
                wp_id = work_package.get("id") if isinstance(work_package, dict) else None
                if type(wp_id) is not int or wp_id <= 0 or wp_id in seen_ids:
                    raise OpenProjectCollectionError(
                        f"Invalid or duplicate work-package ID on page {offset}."
                    )
                seen_ids.add(wp_id)
                work_packages.append(cast(OpenProjectWorkPackage, work_package))

            if len(work_packages) == total:
                return work_packages

            expected_total = total
            page_size = returned_size
            offset += 1

    async def get_work_package(self, wp_id: int) -> dict:
        """Get one work package."""
        return await self.get(f"/api/v3/work_packages/{wp_id}")

    async def update_work_package(self, wp_id: int, data: dict[str, Any]) -> dict:
        """Update a work package and handle lockVersion automatically."""
        current = await self.get_work_package(wp_id)
        data["lockVersion"] = current["lockVersion"]
        return await self.patch(f"/api/v3/work_packages/{wp_id}", data)

    async def create_work_package(self, project_id: int, data: dict[str, Any]) -> dict:
        """Create a work package under a project."""
        return await self.post(f"/api/v3/projects/{project_id}/work_packages", data)

    async def create_work_package_once(self, project_id: int, data: dict[str, Any]) -> dict:
        """Submit a create request once when an uncertain effect requires reconciliation."""
        client = await self._get_client()
        response = await client.post(f"/api/v3/projects/{project_id}/work_packages", json=data)
        response.raise_for_status()
        return response.json()

    async def get_project_type_ids(self, project_id: int) -> frozenset[int]:
        """Get the enabled work package types for one project."""
        result = await self.get(f"/api/v3/projects/{project_id}/types")
        embedded = result.get("_embedded") if isinstance(result, dict) else None
        elements = embedded.get("elements") if isinstance(embedded, dict) else None
        if not isinstance(elements, list):
            raise ValueError("openproject_project_types_invalid")
        type_ids = set()
        for element in elements:
            type_id = element.get("id") if isinstance(element, dict) else None
            if type(type_id) is not int or type_id <= 0 or type_id in type_ids:
                raise ValueError("openproject_project_types_invalid")
            type_ids.add(type_id)
        return frozenset(type_ids)

    async def get_project(self, project_id: int) -> dict:
        """Get project information."""
        return await self.get(f"/api/v3/projects/{project_id}")

    async def test_connection(self) -> bool:
        """Test API connectivity."""
        try:
            await self.get("/api/v3")
            return True
        except Exception:
            return False


def get_op_client() -> OpenProjectClient:
    """Get the OpenProjectClient singleton."""
    return _op_client


_op_client = OpenProjectClient()
