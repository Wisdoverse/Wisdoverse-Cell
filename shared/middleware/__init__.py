"""
Production middleware stack — Security, Tracing, Access Logging, Rate Limiting.

Shared across all agent services. Extracted from the requirement manager agent
middleware pattern.
"""

import time
import uuid

import structlog
from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware

from shared.api import ApiErrorCode, error_response
from shared.config import settings
from shared.observability.privacy import hash_identifier
from shared.utils.logger import get_logger

logger = get_logger("middleware")

_HTTP_METHODS = frozenset({"CONNECT", "DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT", "TRACE"})


def request_observability_labels(request: Request) -> tuple[str, str]:
    """Return bounded labels from the HTTP method and registered route."""
    method = request.method if request.method in _HTTP_METHODS else "OTHER"
    path = getattr(request.scope.get("route"), "path", None)
    return method, path if isinstance(path, str) else "unmatched"


def _is_production() -> bool:
    return settings.app_env.lower() in {"production", "prod"}


def _resolve_trace_id(request: Request) -> str:
    return (
        request.headers.get("X-Trace-ID")
        or request.headers.get("X-Request-ID")
        or uuid.uuid4().hex
    )


def _request_id_headers(request: Request, trace_id: str) -> dict[str, str]:
    return {"X-Request-ID": request.headers.get("X-Request-ID", trace_id)}


class APIKeyMiddleware(BaseHTTPMiddleware):
    """Validate X-API-Key header for non-public endpoints."""

    SKIP_PATHS = {
        "/health",
        "/health/ready",
        "/metrics",
        "/docs",
        "/openapi.json",
        "/webhook/feishu",
        "/api/feishu/webhook",
        "/api/wecom/webhook",
    }

    _auth_disabled_logged: bool = False
    _auth_misconfigured_logged: bool = False

    async def dispatch(self, request: Request, call_next):
        # Skip validation for public paths
        if request.url.path in self.SKIP_PATHS:
            return await call_next(request)

        if not settings.pm_api_key:
            if _is_production():
                if not APIKeyMiddleware._auth_misconfigured_logged:
                    logger.error("api_key_auth_misconfigured", reason="pm_api_key is empty")
                    APIKeyMiddleware._auth_misconfigured_logged = True
                trace_id = _resolve_trace_id(request)
                return error_response(
                    status_code=503,
                    code=ApiErrorCode.API_KEY_AUTH_NOT_CONFIGURED,
                    message="API key authentication is not configured",
                    trace_id=trace_id,
                    headers=_request_id_headers(request, trace_id),
                )
            if not APIKeyMiddleware._auth_disabled_logged:
                logger.warning(
                    "api_key_auth_disabled", reason="pm_api_key is empty, all requests allowed"
                )
                APIKeyMiddleware._auth_disabled_logged = True
            return await call_next(request)

        api_key = request.headers.get("X-API-Key", "")
        if not api_key or api_key != settings.pm_api_key:
            method, path = request_observability_labels(request)
            logger.warning(
                "api_key_rejected",
                method=method,
                path=path,
                client_ip_hash=hash_identifier(
                    request.client.host if request.client else "unknown"
                ),
            )
            trace_id = _resolve_trace_id(request)
            return error_response(
                status_code=401,
                code=ApiErrorCode.API_KEY_INVALID_OR_MISSING,
                message="Invalid or missing API key",
                trace_id=trace_id,
                headers=_request_id_headers(request, trace_id),
            )

        return await call_next(request)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Inject OWASP security headers into every response."""

    HEADERS = {
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "X-XSS-Protection": "1; mode=block",
        "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
        "Referrer-Policy": "strict-origin-when-cross-origin",
        "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    }

    async def dispatch(self, request: Request, call_next):
        response: Response = await call_next(request)
        for header, value in self.HEADERS.items():
            response.headers[header] = value
        return response


class RequestTracingMiddleware(BaseHTTPMiddleware):
    """Propagate or generate request_id / trace_id for every request."""

    async def dispatch(self, request: Request, call_next):
        request_id = (
            request.headers.get("X-Request-ID")
            or request.headers.get("X-Trace-ID")
            or uuid.uuid4().hex
        )
        trace_id = request.headers.get("X-Trace-ID", request_id)

        structlog.contextvars.bind_contextvars(request_id=request_id, trace_id=trace_id)

        request.state.request_id = request_id
        request.state.trace_id = trace_id

        try:
            response: Response = await call_next(request)
            response.headers["X-Request-ID"] = request_id
            response.headers["X-Trace-ID"] = trace_id
            return response
        finally:
            structlog.contextvars.unbind_contextvars("request_id", "trace_id")


class AccessLogMiddleware(BaseHTTPMiddleware):
    """Structured access log with latency, status, and content-length."""

    SKIP_PATHS = {"/health", "/health/ready", "/metrics"}

    async def dispatch(self, request: Request, call_next):
        if request.url.path in self.SKIP_PATHS:
            return await call_next(request)

        start = time.perf_counter()
        status = 500
        content_length = 0

        try:
            response: Response = await call_next(request)
            status = response.status_code
            content_length = response.headers.get("content-length", 0)
            return response
        finally:
            latency_ms = round((time.perf_counter() - start) * 1000, 2)
            client_ip = request.client.host if request.client else "unknown"

            method, path = request_observability_labels(request)
            log_data = dict(
                method=method,
                path=path,
                status=status,
                latency_ms=latency_ms,
                content_length=content_length,
                client_ip_hash=hash_identifier(client_ip),
            )

            if status < 400:
                logger.info("access", **log_data)
            elif status < 500:
                logger.warning("access", **log_data)
            else:
                logger.error("access", **log_data)


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Per-client-IP rate limiting with Redis backend (in-memory fallback)."""

    EXEMPT_PATHS = {"/health", "/health/ready", "/metrics"}

    def __init__(self, app):
        super().__init__(app)
        self._requests_per_window = settings.rate_limit_requests
        self._window_seconds = settings.rate_limit_window_seconds
        # In-memory fallback
        self._requests: dict[str, list[float]] = {}
        self._last_gc = time.time()
        self._gc_interval = 300
        # Redis (lazy init on first request, retry on transient failure)
        self._redis = None
        self._redis_next_retry: float = 0  # monotonic timestamp for next retry

    async def _get_redis(self):
        now = time.monotonic()
        if self._redis is not None:
            return self._redis
        if now < self._redis_next_retry:
            return None
        try:
            import redis.asyncio as aioredis

            client = aioredis.from_url(
                settings.redis_url,
                decode_responses=True,
            )
            await client.ping()
            self._redis = client
            return self._redis
        except Exception as exc:
            logger.info("rate_limit_redis_unavailable", error_type=type(exc).__name__)
            self._redis_next_retry = now + 30  # Retry after 30s
            return None

    async def _is_allowed_redis(self, key: str) -> tuple[bool, int]:
        """Check rate limit via Redis INCR + EXPIRE. Returns (allowed, retry_after)."""
        r = await self._get_redis()
        if r is None:
            allowed = self._is_allowed_memory(key)
            retry_after = 0 if allowed else self._retry_after_memory(key)
            return allowed, retry_after
        try:
            window = int(time.time()) // self._window_seconds
            redis_key = f"ratelimit:{key}:{window}"
            count = await r.incr(redis_key)
            if count == 1:
                await r.expire(redis_key, self._window_seconds)
            if count > self._requests_per_window:
                retry_after = self._window_seconds - (int(time.time()) % self._window_seconds)
                return False, max(1, retry_after)
            return True, 0
        except Exception as exc:
            logger.warning("rate_limit_redis_error", error_type=type(exc).__name__)
            allowed = self._is_allowed_memory(key)
            retry_after = 0 if allowed else self._retry_after_memory(key)
            return allowed, retry_after

    # ── In-memory fallback ─────────────────────────────────────────────────

    def _maybe_gc(self, now: float) -> None:
        if now - self._last_gc < self._gc_interval:
            return
        self._last_gc = now
        window_start = now - self._window_seconds
        stale = [k for k, v in self._requests.items() if not v or v[-1] <= window_start]
        for k in stale:
            del self._requests[k]

    def _is_allowed_memory(self, key: str) -> bool:
        now = time.time()
        self._maybe_gc(now)
        window_start = now - self._window_seconds
        if key not in self._requests:
            self._requests[key] = []
        self._requests[key] = [t for t in self._requests[key] if t > window_start]
        if len(self._requests[key]) >= self._requests_per_window:
            return False
        self._requests[key].append(now)
        return True

    def _retry_after_memory(self, key: str) -> int:
        if key not in self._requests or not self._requests[key]:
            return 0
        oldest = self._requests[key][0]
        return max(1, int(oldest + self._window_seconds - time.time()) + 1)

    async def dispatch(self, request: Request, call_next):
        if request.url.path in self.EXEMPT_PATHS:
            return await call_next(request)

        client_ip = request.client.host if request.client else "unknown"

        allowed, retry_after = await self._is_allowed_redis(client_ip)
        if not allowed:
            logger.warning(
                "rate_limited",
                client_ip_hash=hash_identifier(client_ip),
                retry_after=retry_after,
            )
            return Response(
                content='{"detail":"Too many requests"}',
                status_code=429,
                media_type="application/json",
                headers={"Retry-After": str(retry_after)},
            )

        return await call_next(request)
