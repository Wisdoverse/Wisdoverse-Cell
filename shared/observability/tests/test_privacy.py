"""Tests for PII-safe observability helpers."""

from itertools import product

from shared.observability.privacy import (
    hash_identifier,
    redact_for_observability,
    redact_sensitive_text,
)
from shared.utils.logger import get_logger, redact_log_event, setup_logging


def test_hash_identifier_is_stable_and_non_reversible() -> None:
    raw = "ou_raw_user"

    result = hash_identifier(raw)

    assert result == hash_identifier(raw)
    assert result != raw
    assert len(result) == 12


def test_hash_identifier_handles_empty_values() -> None:
    assert hash_identifier("") == ""
    assert hash_identifier(None) == ""


def test_redact_sensitive_text_masks_direct_pii_and_secrets() -> None:
    raw = (
        "Email user@example.com or +1 (415) 555-0199. "
        "OpenID ou_1234567890abcdef. "
        "Use Authorization: Bearer eyJabc.def.ghi and api_key=sk-1234567890abcdefghijklmnop. "
        "Also CLIENT-SECRET='plain-secret' and harmless_key=visible. "
        "Database postgresql://user:plain-db-pass@db/wisdoverse_cell. "
        "See https://example.com/path?token=raw-token"
    )

    redacted = redact_sensitive_text(raw)

    assert "user@example.com" not in redacted
    assert "+1 (415) 555-0199" not in redacted
    assert "ou_1234567890abcdef" not in redacted
    assert "eyJabc.def.ghi" not in redacted
    assert "sk-1234567890abcdefghijklmnop" not in redacted
    assert "plain-secret" not in redacted
    assert "plain-db-pass" not in redacted
    assert "raw-token" not in redacted
    assert "harmless_key=visible" in redacted
    assert "[REDACTED_EMAIL]" in redacted
    assert "[REDACTED_PHONE]" in redacted
    assert "[REDACTED_PLATFORM_ID]" in redacted
    assert "[REDACTED_SECRET]" in redacted


def test_redact_for_observability_masks_sensitive_keys_and_nested_values() -> None:
    redacted = redact_for_observability(
        {
            "event": "provider error for admin@example.com",
            "input_tokens": 42,
            "api_key": "sk-1234567890abcdefghijklmnop",
            "nested": {
                "database_url": "postgresql://user:pg-secret@db/wisdoverse_cell",
                "items": ["contact ou_1234567890abcdef"],
            },
        }
    )

    assert redacted["input_tokens"] == 42
    assert redacted["api_key"] == "[REDACTED_SECRET]"
    assert "admin@example.com" not in redacted["event"]
    assert "pg-secret" not in redacted["nested"]["database_url"]
    assert "ou_1234567890abcdef" not in redacted["nested"]["items"][0]


def test_redact_log_event_sanitizes_structlog_event_dict() -> None:
    processed = redact_log_event(
        None,
        "error",
        {
            "event": "request failed for user@example.com",
            "error": "invalid token=raw-secret",
            "input_tokens": 12,
        },
    )

    assert processed["input_tokens"] == 12
    assert "user@example.com" not in processed["event"]
    assert "raw-secret" not in processed["error"]


def test_log_redaction_preserves_nested_diagnostic_context() -> None:
    processed = redact_log_event(
        None,
        "warning",
        {
            "event": "connection check",
            "details": [
                {
                    "messages": [
                        "WECOM_ENCODING_AES_KEY=synthetic-platform-key mode=readonly",
                        "connection postgresql://reader:synthetic-db-pass@db/reports",
                    ],
                    "input_tokens": 12,
                }
            ],
        },
    )

    assert processed == {
        "event": "connection check",
        "details": [
            {
                "messages": [
                    "WECOM_ENCODING_AES_KEY=[REDACTED_SECRET] mode=readonly",
                    "connection postgresql://reader:[REDACTED_SECRET]@db/reports",
                ],
                "input_tokens": 12,
            }
        ],
    }


def test_redaction_preserves_diagnostics_across_nested_containers() -> None:
    raw = {
        "ENCODING-AES-KEY": "fixture key",
        "service_token": "fixture token",
        "input_tokens": 12,
        "message": "WECOM_ENCODING_AES_KEY=fixture-key mode=readonly",
        "connection": "postgresql://reader:fixture-pass@db/reports",
    }
    expected = {
        "ENCODING-AES-KEY": "[REDACTED_SECRET]",
        "service_token": "[REDACTED_SECRET]",
        "input_tokens": 12,
        "message": "WECOM_ENCODING_AES_KEY=[REDACTED_SECRET] mode=readonly",
        "connection": "postgresql://reader:[REDACTED_SECRET]@db/reports",
    }
    wrappers = {
        "dict": lambda child: {"detail": child, "status": "ready"},
        "list": lambda child: [child, 42],
        "tuple": lambda child: (True, child),
    }

    for depth in range(4):
        for shape in product(wrappers, repeat=depth):
            value, redacted = raw, expected
            for container in shape:
                wrap = wrappers[container]
                value, redacted = wrap(value), wrap(redacted)
            assert redact_for_observability(value) == redacted, shape


def test_configured_logger_redacts_exc_info_traceback(capsys) -> None:
    raw_secret = "token=raw-secret user@example.com"
    try:
        setup_logging(level="INFO", json_format=True)
        logger = get_logger("privacy-test")
        try:
            raise ValueError(raw_secret)
        except ValueError as exc:
            logger.error(
                "request failed for admin@example.com",
                error=str(exc),
                exc_info=True,
            )

        rendered = capsys.readouterr().out
    finally:
        setup_logging()

    assert raw_secret not in rendered
    assert "raw-secret" not in rendered
    assert "user@example.com" not in rendered
    assert "[REDACTED_SECRET]" in rendered
    assert "[REDACTED_EMAIL]" in rendered
