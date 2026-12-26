"""
Logger - centralized logging configuration.

Uses structlog for structured logs that are easier to analyze.
"""
import logging
import sys
from typing import Optional

import structlog

from shared.observability.privacy import (
    configure_http_client_logging,
    hash_identifier,
    redact_for_observability,
)


def redact_log_event(logger, method_name: str, event_dict: dict) -> dict:
    """Structlog processor that redacts secrets and direct PII before rendering."""
    safe_event = redact_for_observability(event_dict)
    for field in ("request_id", "trace_id"):
        value = event_dict.get(field)
        if isinstance(value, str):
            safe_event[field] = hash_identifier(value)
    return safe_event


def _drop_uvicorn_request_log(record: logging.LogRecord) -> bool:
    return False


def _filter_uvicorn_error(record: logging.LogRecord) -> bool:
    # Protocol trace logs and WebSocket debug logs include request data.
    if record.levelno <= logging.DEBUG:
        return False

    message = record.msg
    if isinstance(message, str) and message.startswith('%s - "WebSocket %s"'):
        return False

    if message == "ASGI callable should return None, but returned '%s'.":
        record.msg = "ASGI callable returned an unexpected value."
        record.args = ()

    if message in (
        "Exception in ASGI application\n",
        "opening handshake failed",
        "closing handshake failed",
        "connection handler failed",
        "data transfer failed",
        "keepalive ping failed",
        "parser failed",
    ):
        record.exc_info = None
        record.exc_text = None
        record.stack_info = None
    return True


def configure_uvicorn_logging() -> None:
    """Keep server diagnostics and use application logs for request access."""
    logging.getLogger("uvicorn.access").addFilter(_drop_uvicorn_request_log)
    logging.getLogger("uvicorn.asgi").addFilter(_drop_uvicorn_request_log)
    logging.getLogger("uvicorn.error").addFilter(_filter_uvicorn_error)


def get_logger(name: Optional[str] = None) -> structlog.BoundLogger:
    """
    Return a configured logger instance.

    Args:
        name: Logger name, usually a module name or agent ID.

    Returns:
        Configured structlog logger.
    """
    return structlog.get_logger(name)


def setup_logging(
    level: str = "INFO",
    json_format: bool = False,
    log_file: Optional[str] = None
):
    """
    Configure global logging.

    Args:
        level: Log level (DEBUG, INFO, WARNING, ERROR).
        json_format: Whether to output JSON-formatted logs.
        log_file: Optional log file path.
    """
    # Set standard-library logging level.
    logging.basicConfig(
        format="%(message)s",
        stream=sys.stdout,
        level=getattr(logging, level.upper(), logging.INFO),
    )
    configure_http_client_logging()

    # Minimal processor list.
    processors = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        structlog.processors.UnicodeDecoder(),
        redact_log_event,
    ]

    if json_format:
        processors.append(structlog.processors.JSONRenderer())
    else:
        processors.append(
            structlog.dev.ConsoleRenderer(
                exception_formatter=structlog.dev.plain_traceback,
            )
        )

    structlog.configure(
        processors=processors,  # type: ignore[arg-type]
        wrapper_class=structlog.make_filtering_bound_logger(
            getattr(logging, level.upper(), logging.INFO)
        ),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=True,
    )


# Default configuration
setup_logging()
