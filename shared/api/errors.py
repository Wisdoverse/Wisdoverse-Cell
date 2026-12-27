"""Shared API error helpers.

The compatibility contract keeps FastAPI's existing ``detail`` field while
adding the structured ``code`` / ``message`` / ``trace_id`` envelope expected
by the backend API guidelines.
"""

import re
from collections.abc import Callable
from enum import StrEnum
from typing import Any, NoReturn

from fastapi import HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from shared.schemas.error import ErrorResponse

ERROR_CODE_HEADER = "X-Error-Code"
TRACE_ID_HEADER = "X-Trace-ID"
_ERROR_CODE_FRAGMENT_RE = re.compile(r"[^a-z0-9_.-]+")


class ApiErrorCode(StrEnum):
    """Stable API error codes for HTTP clients and operators."""

    A2A_NOT_ENABLED = "a2a.not_enabled"
    A2A_AUTH_INVALID_TOKEN = "a2a.auth.invalid_token"
    A2A_AUTH_MISSING_OR_INVALID = "a2a.auth.missing_or_invalid"
    A2A_AUTH_TOKEN_EXPIRED = "a2a.auth.token_expired"
    A2A_MISSING_REQUIRED_SCOPE = "a2a.auth.missing_required_scope"
    A2A_RATE_LIMIT_EXCEEDED = "a2a.rate_limit_exceeded"
    A2A_TASK_NOT_FOUND = "a2a.task_not_found"
    AGENT_NOT_FOUND = "agent.not_found"
    ANALYSIS_DAILY_REPORT_FAILED = "analysis.daily_report_failed"
    ANALYSIS_RISK_CHECK_FAILED = "analysis.risk_check_failed"
    ANALYSIS_WEEKLY_REPORT_FAILED = "analysis.weekly_report_failed"
    API_KEY_AUTH_NOT_CONFIGURED = "api_key.auth.not_configured"
    API_KEY_INVALID_OR_MISSING = "api_key.auth.invalid_or_missing"
    DEV_AGENT_NOT_READY = "dev.agent_not_ready"
    DSAR_APPROVAL_REQUIRED = "dsar.approval_required"
    FEISHU_INVALID_JSON = "feishu.invalid_json"
    FEISHU_INVALID_SIGNATURE = "feishu.invalid_signature"
    HTTP_ERROR = "http.error"
    INTERNAL_ERROR = "internal.error"
    FEISHU_SIGNATURE_KEY_NOT_CONFIGURED = "feishu.signature_key_not_configured"
    INTERNAL_AUTH_NOT_CONFIGURED = "internal_auth.not_configured"
    INTERNAL_AUTH_UNAUTHORIZED = "internal_auth.unauthorized"
    MCP_INVALID_JSON = "mcp.invalid_json"
    MCP_PROMPT_NOT_FOUND = "mcp.prompt_not_found"
    MCP_RESOURCE_NOT_FOUND = "mcp.resource_not_found"
    MCP_TOOL_EXECUTION_FAILED = "mcp.tool_execution_failed"
    MCP_TOOL_NAME_REQUIRED = "mcp.tool_name_required"
    MCP_TOOL_NOT_FOUND = "mcp.tool_not_found"
    OUTBOUND_ADAPTER_NOT_FOUND = "outbound.adapter_not_found"
    WECOM_CORP_ID_MISMATCH = "wecom.corp_id_mismatch"
    WECOM_INVALID_CIPHERTEXT = "wecom.invalid_ciphertext"
    WECOM_INVALID_ENCODING_AES_KEY = "wecom.invalid_encoding_aes_key"
    WECOM_INVALID_ENCODING_AES_KEY_LENGTH = "wecom.invalid_encoding_aes_key_length"
    WECOM_INVALID_MESSAGE_LENGTH = "wecom.invalid_message_length"
    WECOM_INVALID_PADDING = "wecom.invalid_padding"
    WECOM_INVALID_PAYLOAD = "wecom.invalid_payload"
    WECOM_INVALID_SIGNATURE = "wecom.invalid_signature"
    WECOM_INVALID_XML_PAYLOAD = "wecom.invalid_xml_payload"
    WECOM_MISSING_ENCRYPTED_PAYLOAD = "wecom.missing_encrypted_payload"
    WECOM_MISSING_MESSAGE_TYPE = "wecom.missing_message_type"
    WECOM_SECURITY_NOT_CONFIGURED = "wecom.security_not_configured"
    PM_ALERTS_FAILED = "pm.alerts_failed"
    PM_CONFIG_FAILED = "pm.config_failed"
    PM_CONFIG_REFRESH_FAILED = "pm.config_refresh_failed"
    PM_DAILY_REPORT_FAILED = "pm.daily_report_failed"
    PM_DECOMPOSITION_FORBIDDEN = "pm.decomposition_forbidden"
    PM_DECOMPOSITION_NOT_FOUND = "pm.decomposition_not_found"
    PM_DECOMPOSITION_RETRY_FAILED = "pm.decomposition_retry_failed"
    PM_DECOMPOSITION_UNAVAILABLE = "pm.decomposition_unavailable"
    PM_WEEKLY_REPORT_FAILED = "pm.weekly_report_failed"
    QA_RUN_DETAIL_FAILED = "qa.run_detail_failed"
    QA_RUN_FAILED = "qa.run_failed"
    QA_RUN_LIST_FAILED = "qa.run_list_failed"
    QA_RUN_NOT_FOUND = "qa.run_not_found"
    QA_RUN_TIMEOUT = "qa.run_timeout"
    QA_STATS_FAILED = "qa.stats_failed"
    REQUEST_VALIDATION_FAILED = "request.validation_failed"
    REQUIREMENT_NOT_FOUND = "requirement.not_found"
    QUESTION_NOT_FOUND = "question.not_found"
    SESSION_NOT_FOUND = "session.not_found"


def _code_value(code: ApiErrorCode | str) -> str:
    return code.value if isinstance(code, ApiErrorCode) else code


def _header_lookup(headers: dict[str, str] | None, name: str) -> str | None:
    if not headers:
        return None
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return None


def trace_id_from_request(request: Request) -> str:
    """Return the trace id already attached by middleware or an inbound header."""
    return str(
        getattr(request.state, "trace_id", "")
        or request.headers.get(TRACE_ID_HEADER)
        or request.headers.get("X-Request-ID")
        or ""
    )


def error_headers(
    *,
    code: ApiErrorCode | str,
    trace_id: str = "",
    headers: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build response headers for the API error compatibility contract."""
    response_headers = dict(headers or {})
    response_headers[ERROR_CODE_HEADER] = _code_value(code)
    if trace_id:
        response_headers[TRACE_ID_HEADER] = trace_id
    return response_headers


def error_content(
    *,
    code: ApiErrorCode | str,
    message: str,
    trace_id: str = "",
    details: dict[str, Any] | None = None,
    detail: Any | None = None,
) -> dict[str, Any]:
    """Build a structured error body while preserving FastAPI's legacy detail."""
    error = ErrorResponse(
        code=_code_value(code),
        message=message,
        trace_id=trace_id,
        details=details,
    )
    content = error.model_dump()
    if detail is not None:
        content["detail"] = jsonable_encoder(detail)
    return jsonable_encoder(content)


def error_response(
    *,
    status_code: int,
    code: ApiErrorCode | str,
    message: str,
    trace_id: str = "",
    details: dict[str, Any] | None = None,
    detail: Any | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    """Create a JSONResponse following the shared API error envelope."""
    return JSONResponse(
        status_code=status_code,
        content=error_content(
            code=code,
            message=message,
            trace_id=trace_id,
            details=details,
            detail=detail if detail is not None else message,
        ),
        headers=error_headers(code=code, trace_id=trace_id, headers=headers),
    )


def http_exception_error_response(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    """Translate FastAPI HTTPException into the shared API error envelope."""
    code = _header_lookup(exc.headers, ERROR_CODE_HEADER) or ApiErrorCode.HTTP_ERROR.value
    trace_id = trace_id_from_request(request)
    detail = exc.detail
    message = detail if isinstance(detail, str) else "HTTP error"
    return error_response(
        status_code=exc.status_code,
        code=code,
        message=message,
        trace_id=trace_id,
        detail=detail,
        headers=exc.headers,
    )


def validation_error_response(
    *,
    request: Request,
    errors: list[Any],
) -> JSONResponse:
    """Translate request validation failures into the shared API error envelope."""
    trace_id = trace_id_from_request(request)
    return error_response(
        status_code=422,
        code=ApiErrorCode.REQUEST_VALIDATION_FAILED,
        message="Request validation failed",
        trace_id=trace_id,
        details={"errors": jsonable_encoder(errors)},
        detail=errors,
    )


def internal_error_response(request: Request) -> JSONResponse:
    """Return the shared envelope for unexpected server errors."""
    trace_id = trace_id_from_request(request)
    return error_response(
        status_code=500,
        code=ApiErrorCode.INTERNAL_ERROR,
        message="Internal service error. Please try again later.",
        trace_id=trace_id,
        detail="Internal service error. Please try again later.",
    )


def raise_api_error(
    *,
    status_code: int,
    code: ApiErrorCode | str,
    message: str,
    headers: dict[str, str] | None = None,
) -> NoReturn:
    """Raise a FastAPI HTTPException with a stable error-code header."""
    raise HTTPException(
        status_code=status_code,
        detail=message,
        headers=error_headers(code=code, headers=headers),
    )


def _control_plane_error_code(detail: str) -> str:
    normalized = _ERROR_CODE_FRAGMENT_RE.sub("_", detail.strip().lower()).strip("_.-")
    return f"control_plane.{normalized or 'operation_failed'}"


def raise_control_plane_api_error(*, status_code: int, detail: str) -> NoReturn:
    """Raise a control-plane API error with a stable namespaced error code."""
    raise_api_error(
        status_code=status_code,
        code=_control_plane_error_code(detail),
        message=detail,
    )


def _fixed_error(
    status_code: int,
    code: ApiErrorCode,
    message: str,
    *,
    challenge: str | None = None,
) -> Callable[[], NoReturn]:
    def raise_error() -> NoReturn:
        headers = {"WWW-Authenticate": challenge} if challenge is not None else None
        raise_api_error(status_code=status_code, code=code, message=message, headers=headers)

    # The public bindings follow the enum member names.
    raise_error.__name__ = raise_error.__qualname__ = f"raise_{code.name.lower()}"
    raise_error.__doc__ = f'Raise HTTP {status_code} with the message "{message}".'
    return raise_error


raise_requirement_not_found = _fixed_error(
    404, ApiErrorCode.REQUIREMENT_NOT_FOUND, "Requirement not found"
)

raise_a2a_not_enabled = _fixed_error(
    501, ApiErrorCode.A2A_NOT_ENABLED, "A2A protocol not enabled for this agent"
)

raise_a2a_auth_token_expired = _fixed_error(
    401, ApiErrorCode.A2A_AUTH_TOKEN_EXPIRED, "Token has expired", challenge="Bearer"
)


def raise_a2a_auth_invalid_token(message: str) -> NoReturn:
    """Raise the canonical A2A invalid-token error."""
    raise_api_error(
        status_code=401,
        code=ApiErrorCode.A2A_AUTH_INVALID_TOKEN,
        message=f"Invalid token: {message}",
        headers={"WWW-Authenticate": "Bearer"},
    )


raise_a2a_auth_missing_or_invalid = _fixed_error(
    401,
    ApiErrorCode.A2A_AUTH_MISSING_OR_INVALID,
    "Missing or invalid authentication",
    challenge="Bearer",
)


def raise_a2a_missing_required_scope(required_scope: str) -> NoReturn:
    """Raise the canonical A2A missing required scope error."""
    raise_api_error(
        status_code=403,
        code=ApiErrorCode.A2A_MISSING_REQUIRED_SCOPE,
        message=f"Missing required scope: {required_scope}",
    )


def raise_a2a_rate_limit_exceeded(retry_after: int) -> NoReturn:
    """Raise the canonical A2A rate-limit error."""
    raise_api_error(
        status_code=429,
        code=ApiErrorCode.A2A_RATE_LIMIT_EXCEEDED,
        message="Rate limit exceeded",
        headers={"Retry-After": str(retry_after)},
    )


def raise_a2a_task_not_found(task_id: str) -> NoReturn:
    """Raise the canonical A2A task not-found error."""
    raise_api_error(
        status_code=404,
        code=ApiErrorCode.A2A_TASK_NOT_FOUND,
        message=f"Task not found: {task_id}",
    )


raise_question_not_found = _fixed_error(404, ApiErrorCode.QUESTION_NOT_FOUND, "Question not found")

raise_session_not_found = _fixed_error(
    404, ApiErrorCode.SESSION_NOT_FOUND, "Session not found or has no messages"
)

raise_analysis_daily_report_failed = _fixed_error(
    500,
    ApiErrorCode.ANALYSIS_DAILY_REPORT_FAILED,
    "Daily report generation failed. Please retry later.",
)

raise_analysis_weekly_report_failed = _fixed_error(
    500,
    ApiErrorCode.ANALYSIS_WEEKLY_REPORT_FAILED,
    "Weekly report generation failed. Please retry later.",
)

raise_analysis_risk_check_failed = _fixed_error(
    500, ApiErrorCode.ANALYSIS_RISK_CHECK_FAILED, "Risk check failed. Please retry later."
)

raise_agent_not_found = _fixed_error(404, ApiErrorCode.AGENT_NOT_FOUND, "agent_not_found")

raise_dev_agent_not_ready = _fixed_error(503, ApiErrorCode.DEV_AGENT_NOT_READY, "Agent not ready")


def raise_dsar_approval_required(message: str) -> NoReturn:
    """Raise the canonical DSAR delete approval-required error."""
    raise_api_error(
        status_code=403,
        code=ApiErrorCode.DSAR_APPROVAL_REQUIRED,
        message=message,
    )


raise_feishu_signature_key_not_configured = _fixed_error(
    401,
    ApiErrorCode.FEISHU_SIGNATURE_KEY_NOT_CONFIGURED,
    "Signature verification key is not configured",
)

raise_feishu_invalid_signature = _fixed_error(
    401, ApiErrorCode.FEISHU_INVALID_SIGNATURE, "Invalid signature"
)

raise_feishu_invalid_json = _fixed_error(400, ApiErrorCode.FEISHU_INVALID_JSON, "Invalid JSON")

raise_internal_auth_not_configured = _fixed_error(
    503,
    ApiErrorCode.INTERNAL_AUTH_NOT_CONFIGURED,
    "Internal service authentication is not configured",
)

raise_internal_auth_unauthorized = _fixed_error(
    401, ApiErrorCode.INTERNAL_AUTH_UNAUTHORIZED, "Unauthorized"
)

raise_mcp_invalid_json = _fixed_error(400, ApiErrorCode.MCP_INVALID_JSON, "Invalid JSON")

raise_mcp_tool_name_required = _fixed_error(
    400, ApiErrorCode.MCP_TOOL_NAME_REQUIRED, "Tool name is required"
)

raise_mcp_tool_not_found = _fixed_error(404, ApiErrorCode.MCP_TOOL_NOT_FOUND, "Tool not found")

raise_mcp_tool_execution_failed = _fixed_error(
    500, ApiErrorCode.MCP_TOOL_EXECUTION_FAILED, "Tool execution failed"
)

raise_mcp_resource_not_found = _fixed_error(
    404, ApiErrorCode.MCP_RESOURCE_NOT_FOUND, "Resource not found"
)

raise_mcp_prompt_not_found = _fixed_error(
    404, ApiErrorCode.MCP_PROMPT_NOT_FOUND, "Prompt not found"
)

raise_outbound_adapter_not_found = _fixed_error(
    404, ApiErrorCode.OUTBOUND_ADAPTER_NOT_FOUND, "Adapter not found"
)


def raise_wecom_security_not_configured(missing: list[str]) -> NoReturn:
    """Raise the canonical WeCom missing webhook security configuration error."""
    raise_api_error(
        status_code=503,
        code=ApiErrorCode.WECOM_SECURITY_NOT_CONFIGURED,
        message=f"WeCom webhook security is not configured: {', '.join(missing)}",
    )


raise_wecom_invalid_encoding_aes_key_length = _fixed_error(
    503, ApiErrorCode.WECOM_INVALID_ENCODING_AES_KEY_LENGTH, "Invalid WeCom EncodingAESKey length"
)

raise_wecom_invalid_encoding_aes_key = _fixed_error(
    503, ApiErrorCode.WECOM_INVALID_ENCODING_AES_KEY, "Invalid WeCom EncodingAESKey"
)

raise_wecom_invalid_ciphertext = _fixed_error(
    403, ApiErrorCode.WECOM_INVALID_CIPHERTEXT, "Invalid WeCom ciphertext"
)

raise_wecom_invalid_padding = _fixed_error(
    403, ApiErrorCode.WECOM_INVALID_PADDING, "Invalid WeCom padding"
)

raise_wecom_invalid_payload = _fixed_error(
    403, ApiErrorCode.WECOM_INVALID_PAYLOAD, "Invalid WeCom payload"
)

raise_wecom_invalid_message_length = _fixed_error(
    403, ApiErrorCode.WECOM_INVALID_MESSAGE_LENGTH, "Invalid WeCom message length"
)

raise_wecom_corp_id_mismatch = _fixed_error(
    403, ApiErrorCode.WECOM_CORP_ID_MISMATCH, "WeCom corp_id mismatch"
)

raise_wecom_invalid_signature = _fixed_error(
    403, ApiErrorCode.WECOM_INVALID_SIGNATURE, "Invalid WeCom signature"
)

raise_wecom_missing_encrypted_payload = _fixed_error(
    400, ApiErrorCode.WECOM_MISSING_ENCRYPTED_PAYLOAD, "Missing encrypted WeCom payload"
)

raise_wecom_missing_message_type = _fixed_error(
    400, ApiErrorCode.WECOM_MISSING_MESSAGE_TYPE, "Missing WeCom message type"
)

raise_wecom_invalid_xml_payload = _fixed_error(
    400, ApiErrorCode.WECOM_INVALID_XML_PAYLOAD, "Invalid WeCom XML payload"
)

raise_qa_run_not_found = _fixed_error(
    404, ApiErrorCode.QA_RUN_NOT_FOUND, "QA acceptance run not found"
)

raise_qa_run_timeout = _fixed_error(504, ApiErrorCode.QA_RUN_TIMEOUT, "QA acceptance run timed out")


def raise_qa_run_failed(message: str) -> NoReturn:
    """Raise the canonical QA run execution failure error."""
    raise_api_error(
        status_code=500,
        code=ApiErrorCode.QA_RUN_FAILED,
        message=message,
    )


raise_qa_run_list_failed = _fixed_error(
    500, ApiErrorCode.QA_RUN_LIST_FAILED, "Failed to list QA acceptance runs"
)

raise_qa_run_detail_failed = _fixed_error(
    500, ApiErrorCode.QA_RUN_DETAIL_FAILED, "Failed to get QA acceptance run details"
)

raise_qa_stats_failed = _fixed_error(
    500, ApiErrorCode.QA_STATS_FAILED, "Failed to get QA acceptance statistics"
)

raise_pm_decomposition_not_found = _fixed_error(
    404, ApiErrorCode.PM_DECOMPOSITION_NOT_FOUND, "Record not found"
)

raise_pm_config_failed = _fixed_error(
    500, ApiErrorCode.PM_CONFIG_FAILED, "Failed to get PM configuration. Please retry later."
)

raise_pm_config_refresh_failed = _fixed_error(
    500,
    ApiErrorCode.PM_CONFIG_REFRESH_FAILED,
    "Failed to refresh PM configuration. Please retry later.",
)

raise_pm_alerts_failed = _fixed_error(
    500, ApiErrorCode.PM_ALERTS_FAILED, "Failed to get PM alerts. Please retry later."
)

raise_pm_daily_report_failed = _fixed_error(
    500, ApiErrorCode.PM_DAILY_REPORT_FAILED, "Failed to generate daily report. Please retry later."
)

raise_pm_weekly_report_failed = _fixed_error(
    500,
    ApiErrorCode.PM_WEEKLY_REPORT_FAILED,
    "Failed to generate weekly report. Please retry later.",
)


def raise_pm_decomposition_retry_failed(
    *,
    status_code: int = 400,
    message: str = "Failed to retry decomposition. Please retry later.",
) -> NoReturn:
    """Raise the canonical PM decomposition retry failure error."""
    raise_api_error(
        status_code=status_code,
        code=ApiErrorCode.PM_DECOMPOSITION_RETRY_FAILED,
        message=message,
    )


def raise_pm_decomposition_forbidden(message: str) -> NoReturn:
    """Raise the canonical PM decomposition forbidden-state error."""
    raise_api_error(
        status_code=403,
        code=ApiErrorCode.PM_DECOMPOSITION_FORBIDDEN,
        message=message,
    )


def raise_pm_decomposition_unavailable(*, status_code: int = 404) -> NoReturn:
    """Raise the canonical PM decomposition unavailable-state error."""
    raise_api_error(
        status_code=status_code,
        code=ApiErrorCode.PM_DECOMPOSITION_UNAVAILABLE,
        message="Record not found or status is not pending",
    )
