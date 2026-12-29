"""Route endpoints for the requirement manager agent."""

from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.routing import APIRoute
from starlette.responses import RedirectResponse
from starlette.routing import Match
from starlette.types import Scope


class _LegacyAPIRoute(APIRoute):
    def matches(self, scope: Scope) -> tuple[Match, Scope]:
        match, child_scope = super().matches(scope)
        if match is not Match.NONE:
            first_segment = child_scope["path_params"].get("path", "").partition("/")[0]
            if first_segment == "v1":
                return Match.NONE, {}
        return match, child_scope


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


@api_v1_redirect_router.api_route("/api", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
@api_v1_redirect_router.api_route("/api/", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
@api_v1_redirect_router.api_route(
    "/api/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH"]
)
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

    new_url = request.url.replace(path=quote(target_path, safe="/:@!$&'()*+,;="))
    return RedirectResponse(url=str(new_url), status_code=307)
