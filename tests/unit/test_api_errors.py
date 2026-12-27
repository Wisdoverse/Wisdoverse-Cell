"""Shared API error contract tests."""

from inspect import signature

import pytest
from fastapi import HTTPException

import shared.api as api
from shared.api import (
    ERROR_CODE_HEADER,
    ApiErrorCode,
    raise_a2a_auth_invalid_token,
    raise_a2a_missing_required_scope,
    raise_a2a_rate_limit_exceeded,
    raise_a2a_task_not_found,
    raise_control_plane_api_error,
    raise_dsar_approval_required,
    raise_pm_decomposition_forbidden,
    raise_pm_decomposition_retry_failed,
    raise_pm_decomposition_unavailable,
    raise_qa_run_failed,
    raise_wecom_security_not_configured,
)

STATIC_ERROR_CASES = {
    "raise_requirement_not_found": (404, "Requirement not found", "requirement.not_found", None),
    "raise_a2a_not_enabled": (
        501,
        "A2A protocol not enabled for this agent",
        "a2a.not_enabled",
        None,
    ),
    "raise_a2a_auth_token_expired": (401, "Token has expired", "a2a.auth.token_expired", "Bearer"),
    "raise_a2a_auth_missing_or_invalid": (
        401,
        "Missing or invalid authentication",
        "a2a.auth.missing_or_invalid",
        "Bearer",
    ),
    "raise_question_not_found": (404, "Question not found", "question.not_found", None),
    "raise_session_not_found": (
        404,
        "Session not found or has no messages",
        "session.not_found",
        None,
    ),
    "raise_agent_not_found": (404, "agent_not_found", "agent.not_found", None),
    "raise_analysis_daily_report_failed": (
        500,
        "Daily report generation failed. Please retry later.",
        "analysis.daily_report_failed",
        None,
    ),
    "raise_analysis_weekly_report_failed": (
        500,
        "Weekly report generation failed. Please retry later.",
        "analysis.weekly_report_failed",
        None,
    ),
    "raise_analysis_risk_check_failed": (
        500,
        "Risk check failed. Please retry later.",
        "analysis.risk_check_failed",
        None,
    ),
    "raise_dev_agent_not_ready": (503, "Agent not ready", "dev.agent_not_ready", None),
    "raise_feishu_signature_key_not_configured": (
        401,
        "Signature verification key is not configured",
        "feishu.signature_key_not_configured",
        None,
    ),
    "raise_feishu_invalid_signature": (401, "Invalid signature", "feishu.invalid_signature", None),
    "raise_feishu_invalid_json": (400, "Invalid JSON", "feishu.invalid_json", None),
    "raise_internal_auth_not_configured": (
        503,
        "Internal service authentication is not configured",
        "internal_auth.not_configured",
        None,
    ),
    "raise_internal_auth_unauthorized": (401, "Unauthorized", "internal_auth.unauthorized", None),
    "raise_mcp_invalid_json": (400, "Invalid JSON", "mcp.invalid_json", None),
    "raise_mcp_tool_name_required": (400, "Tool name is required", "mcp.tool_name_required", None),
    "raise_mcp_tool_not_found": (404, "Tool not found", "mcp.tool_not_found", None),
    "raise_mcp_tool_execution_failed": (
        500,
        "Tool execution failed",
        "mcp.tool_execution_failed",
        None,
    ),
    "raise_mcp_resource_not_found": (404, "Resource not found", "mcp.resource_not_found", None),
    "raise_mcp_prompt_not_found": (404, "Prompt not found", "mcp.prompt_not_found", None),
    "raise_outbound_adapter_not_found": (
        404,
        "Adapter not found",
        "outbound.adapter_not_found",
        None,
    ),
    "raise_wecom_invalid_encoding_aes_key_length": (
        503,
        "Invalid WeCom EncodingAESKey length",
        "wecom.invalid_encoding_aes_key_length",
        None,
    ),
    "raise_wecom_invalid_encoding_aes_key": (
        503,
        "Invalid WeCom EncodingAESKey",
        "wecom.invalid_encoding_aes_key",
        None,
    ),
    "raise_wecom_invalid_ciphertext": (
        403,
        "Invalid WeCom ciphertext",
        "wecom.invalid_ciphertext",
        None,
    ),
    "raise_wecom_invalid_padding": (403, "Invalid WeCom padding", "wecom.invalid_padding", None),
    "raise_wecom_invalid_payload": (403, "Invalid WeCom payload", "wecom.invalid_payload", None),
    "raise_wecom_invalid_message_length": (
        403,
        "Invalid WeCom message length",
        "wecom.invalid_message_length",
        None,
    ),
    "raise_wecom_corp_id_mismatch": (403, "WeCom corp_id mismatch", "wecom.corp_id_mismatch", None),
    "raise_wecom_invalid_signature": (
        403,
        "Invalid WeCom signature",
        "wecom.invalid_signature",
        None,
    ),
    "raise_wecom_missing_encrypted_payload": (
        400,
        "Missing encrypted WeCom payload",
        "wecom.missing_encrypted_payload",
        None,
    ),
    "raise_wecom_missing_message_type": (
        400,
        "Missing WeCom message type",
        "wecom.missing_message_type",
        None,
    ),
    "raise_wecom_invalid_xml_payload": (
        400,
        "Invalid WeCom XML payload",
        "wecom.invalid_xml_payload",
        None,
    ),
    "raise_qa_run_not_found": (404, "QA acceptance run not found", "qa.run_not_found", None),
    "raise_qa_run_timeout": (504, "QA acceptance run timed out", "qa.run_timeout", None),
    "raise_qa_run_list_failed": (
        500,
        "Failed to list QA acceptance runs",
        "qa.run_list_failed",
        None,
    ),
    "raise_qa_run_detail_failed": (
        500,
        "Failed to get QA acceptance run details",
        "qa.run_detail_failed",
        None,
    ),
    "raise_qa_stats_failed": (
        500,
        "Failed to get QA acceptance statistics",
        "qa.stats_failed",
        None,
    ),
    "raise_pm_decomposition_not_found": (
        404,
        "Record not found",
        "pm.decomposition_not_found",
        None,
    ),
    "raise_pm_config_failed": (
        500,
        "Failed to get PM configuration. Please retry later.",
        "pm.config_failed",
        None,
    ),
    "raise_pm_config_refresh_failed": (
        500,
        "Failed to refresh PM configuration. Please retry later.",
        "pm.config_refresh_failed",
        None,
    ),
    "raise_pm_alerts_failed": (
        500,
        "Failed to get PM alerts. Please retry later.",
        "pm.alerts_failed",
        None,
    ),
    "raise_pm_daily_report_failed": (
        500,
        "Failed to generate daily report. Please retry later.",
        "pm.daily_report_failed",
        None,
    ),
    "raise_pm_weekly_report_failed": (
        500,
        "Failed to generate weekly report. Please retry later.",
        "pm.weekly_report_failed",
        None,
    ),
}


@pytest.mark.parametrize("helper_name", STATIC_ERROR_CASES)
def test_static_error_contract(helper_name):
    status_code, detail, code, challenge = STATIC_ERROR_CASES[helper_name]
    assert helper_name in api.__all__
    raise_error = getattr(api, helper_name)
    assert raise_error.__name__ == helper_name
    assert not signature(raise_error).parameters
    expected_headers = {"X-Error-Code": code}
    if challenge is not None:
        expected_headers["WWW-Authenticate"] = challenge

    with pytest.raises(HTTPException) as first:
        raise_error()

    assert first.value.status_code == status_code
    assert first.value.detail == detail
    assert first.value.headers == expected_headers
    first.value.headers["X-Error-Code"] = "changed"

    with pytest.raises(HTTPException) as second:
        raise_error()

    assert second.value is not first.value
    assert second.value.status_code == status_code
    assert second.value.detail == detail
    assert second.value.headers == expected_headers


def test_control_plane_error_preserves_detail_and_sets_namespaced_error_code():
    with pytest.raises(HTTPException) as exc_info:
        raise_control_plane_api_error(status_code=409, detail="company_already_exists")

    exc = exc_info.value
    assert exc.status_code == 409
    assert exc.detail == "company_already_exists"
    assert exc.headers[ERROR_CODE_HEADER] == "control_plane.company_already_exists"


def test_control_plane_error_sanitizes_dynamic_detail_for_error_code():
    with pytest.raises(HTTPException) as exc_info:
        raise_control_plane_api_error(status_code=404, detail="Agent not found")

    exc = exc_info.value
    assert exc.status_code == 404
    assert exc.detail == "Agent not found"
    assert exc.headers[ERROR_CODE_HEADER] == "control_plane.agent_not_found"


def test_a2a_task_not_found_preserves_detail_and_sets_error_code():
    with pytest.raises(HTTPException) as exc_info:
        raise_a2a_task_not_found("task-123")

    exc = exc_info.value
    assert exc.status_code == 404
    assert exc.detail == "Task not found: task-123"
    assert exc.headers[ERROR_CODE_HEADER] == ApiErrorCode.A2A_TASK_NOT_FOUND.value


def test_a2a_auth_invalid_token_preserves_headers_and_sets_error_code():
    with pytest.raises(HTTPException) as exc_info:
        raise_a2a_auth_invalid_token("Not enough segments")

    exc = exc_info.value
    assert exc.status_code == 401
    assert exc.detail == "Invalid token: Not enough segments"
    assert exc.headers["WWW-Authenticate"] == "Bearer"
    assert exc.headers[ERROR_CODE_HEADER] == ApiErrorCode.A2A_AUTH_INVALID_TOKEN.value


def test_a2a_missing_required_scope_preserves_detail_and_sets_error_code():
    with pytest.raises(HTTPException) as exc_info:
        raise_a2a_missing_required_scope("a2a:write")

    exc = exc_info.value
    assert exc.status_code == 403
    assert exc.detail == "Missing required scope: a2a:write"
    assert exc.headers[ERROR_CODE_HEADER] == ApiErrorCode.A2A_MISSING_REQUIRED_SCOPE.value


def test_a2a_rate_limit_exceeded_preserves_retry_after_and_sets_error_code():
    with pytest.raises(HTTPException) as exc_info:
        raise_a2a_rate_limit_exceeded(9)

    exc = exc_info.value
    assert exc.status_code == 429
    assert exc.detail == "Rate limit exceeded"
    assert exc.headers["Retry-After"] == "9"
    assert exc.headers[ERROR_CODE_HEADER] == ApiErrorCode.A2A_RATE_LIMIT_EXCEEDED.value


def test_dsar_approval_required_preserves_detail_and_sets_error_code():
    with pytest.raises(HTTPException) as exc_info:
        raise_dsar_approval_required("control_plane_approval_required")

    exc = exc_info.value
    assert exc.status_code == 403
    assert exc.detail == "control_plane_approval_required"
    assert exc.headers[ERROR_CODE_HEADER] == ApiErrorCode.DSAR_APPROVAL_REQUIRED.value


def test_wecom_security_not_configured_preserves_detail_and_sets_error_code():
    with pytest.raises(HTTPException) as exc_info:
        raise_wecom_security_not_configured(["WECOM_TOKEN", "WECOM_CORP_ID"])

    exc = exc_info.value
    assert exc.status_code == 503
    assert (
        exc.detail
        == "WeCom webhook security is not configured: WECOM_TOKEN, WECOM_CORP_ID"
    )
    assert exc.headers[ERROR_CODE_HEADER] == ApiErrorCode.WECOM_SECURITY_NOT_CONFIGURED.value


def test_qa_run_failed_preserves_detail_and_sets_error_code():
    with pytest.raises(HTTPException) as exc_info:
        raise_qa_run_failed("QA acceptance run failed: runner crashed")

    exc = exc_info.value
    assert exc.status_code == 500
    assert exc.detail == "QA acceptance run failed: runner crashed"
    assert exc.headers[ERROR_CODE_HEADER] == ApiErrorCode.QA_RUN_FAILED.value


def test_pm_decomposition_retry_failed_preserves_detail_and_sets_error_code():
    with pytest.raises(HTTPException) as exc_info:
        raise_pm_decomposition_retry_failed(status_code=404, message="Retry failed")

    exc = exc_info.value
    assert exc.status_code == 404
    assert exc.detail == "Retry failed"
    assert exc.headers[ERROR_CODE_HEADER] == ApiErrorCode.PM_DECOMPOSITION_RETRY_FAILED.value


def test_pm_decomposition_forbidden_preserves_detail_and_sets_error_code():
    with pytest.raises(HTTPException) as exc_info:
        raise_pm_decomposition_forbidden("approved_by required")

    exc = exc_info.value
    assert exc.status_code == 403
    assert exc.detail == "approved_by required"
    assert exc.headers[ERROR_CODE_HEADER] == ApiErrorCode.PM_DECOMPOSITION_FORBIDDEN.value


def test_pm_decomposition_unavailable_preserves_detail_and_sets_error_code():
    with pytest.raises(HTTPException) as exc_info:
        raise_pm_decomposition_unavailable(status_code=400)

    exc = exc_info.value
    assert exc.status_code == 400
    assert exc.detail == "Record not found or status is not pending"
    assert exc.headers[ERROR_CODE_HEADER] == ApiErrorCode.PM_DECOMPOSITION_UNAVAILABLE.value
