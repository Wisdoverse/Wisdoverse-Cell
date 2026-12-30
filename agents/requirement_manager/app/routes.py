"""Route endpoints for the requirement manager agent."""

from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.routing import APIRoute
from starlette.datastructures import URL
from starlette.exceptions import HTTPException
from starlette.responses import RedirectResponse
from starlette.routing import Match
from starlette.types import Receive, Scope, Send

_LEGACY_METHODS = ("GET", "POST", "PUT", "DELETE", "PATCH")


class _LegacyAPIRoute(APIRoute):
    def matches(self, scope: Scope) -> tuple[Match, Scope]:
        match, child_scope = super().matches(scope)
        if match is not Match.NONE:
            first_segment = child_scope["path_params"].get("path", "").partition("/")[0]
            if first_segment == "v1":
                return Match.NONE, {}
        return match, child_scope

    async def handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().handle(scope, receive, send)
        except HTTPException as exc:
            # The first partial route match supplies Allow.
            if exc.status_code == 405 and exc.headers and "Allow" in exc.headers:
                methods = set(exc.headers["Allow"].split(", ")).union(_LEGACY_METHODS)
                exc.headers = {**exc.headers, "Allow": ", ".join(sorted(methods))}
            raise


api_info_router = APIRouter()
api_v1_redirect_router = APIRouter(
    route_class=_LegacyAPIRoute,
    default_response_class=RedirectResponse,
    responses={
        307: {
            "description": "Temporary Redirect",
            "headers": {"Location": {"schema": {"type": "string"}}},
        },
    },
)


@api_info_router.get("/api/v1", response_model=None)
async def api_info() -> dict[str, str | dict[str, str]]:
    """API information endpoint."""
    return {
        "name": "Requirement Manager Agent",
        "version": "2.0.0",
        "api_version": "v1",
        "endpoints": {
            "ingest": "/api/v1/ingest/upload, /api/v1/ingest/feishu",
            "requirements": "/api/v1/requirements, /api/v1/requirements/search",
            "feedback": "/api/v1/requirements/{id}/confirm, /api/v1/requirements/{id}/reject",
            "conflict": "/api/v1/requirements/check-conflict",
            "export": "/api/v1/export/prd, /api/v1/export/questions",
            "questions": "/api/v1/questions/open, /api/v1/questions/{id}/answer",
            "admin": "/api/v1/admin/llm-usage, /api/v1/admin/circuit-breaker",
        },
    }


async def api_v1_redirect(request: Request, path: str = "") -> RedirectResponse:
    """Redirect unversioned /api/* to /api/v1/* for backward compatibility."""
    captured_path = request.path_params.get("path", "")
    normalized_path = captured_path.lstrip("/")

    if not normalized_path:
        target_path = "/api/v1"
    elif normalized_path == "v1" or normalized_path.startswith("v1/"):
        target_path = f"/api/{normalized_path}"
    else:
        target_path = f"/api/v1/{normalized_path}"

    # Build from the scope because decoded identifiers can contain URL delimiters.
    encoded_path = quote(target_path, safe="/:@!$&'()*+,;=")
    new_url = URL(scope={**request.scope, "path": encoded_path})
    return RedirectResponse(url=str(new_url), status_code=307)


# Preserve the operation IDs published in the OpenAPI snapshot.
for path, suffix in (
    ("/api/{path:path}", "b9108f717c16"),
    ("/api/", "4d3a663efc0a"),
    ("/api", "702acf7c08d3"),
):
    for method in _LEGACY_METHODS:
        api_v1_redirect_router.add_api_route(
            path,
            api_v1_redirect,
            methods=[method],
            operation_id=f"api_v1_redirect_{method.lower()}_{suffix}",
        )
