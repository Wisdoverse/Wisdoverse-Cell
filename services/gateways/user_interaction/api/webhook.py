"""Feishu webhook handling for message intake and deduplication."""
import asyncio
import json

import redis.asyncio as aioredis
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from shared.config import settings
from shared.integrations.feishu.client import get_feishu_client
from shared.utils.logger import get_logger

from ..adapters.chat_agent_client import get_chat_agent_client
from ..core.card_ports import require_tool_card_renderer
from ..core.webhook_intake import FeishuWebhookIntakeUseCase, hash_user_id
from ..core.webhook_processing import (
    WebhookMessageProcessingUseCase,
    WebhookProcessCommand,
)
from .schemas import ChallengeResponse, WebhookResponse

try:
    from ..app.metrics import CHAT_LATENCY, MESSAGE_DEDUP, MESSAGES_RECEIVED, MESSAGES_REPLIED
    _metrics_available = True
except ImportError:
    _metrics_available = False

logger = get_logger("chat_agent.webhook")

router = APIRouter(prefix="/webhook", tags=["webhook"])

_MAX_PENDING_TURNS = 32
_CLAIM_TIMEOUT_SECONDS = 2
_TURN_TIMEOUT_SECONDS = 40
_webhook_turns = asyncio.BoundedSemaphore(_MAX_PENDING_TURNS)
_background_tasks: set[asyncio.Task[None]] = set()

# Redis connection for cross-worker message dedup
_redis: aioredis.Redis | None = None
_webhook_intake = FeishuWebhookIntakeUseCase()
_webhook_processing = WebhookMessageProcessingUseCase()


def _hash_user_id(user_id: str) -> str:
    """Return a short one-way identifier for PII-safe logs."""
    return hash_user_id(user_id)


def _get_redis() -> aioredis.Redis:
    global _redis
    if _redis is None:
        _redis = aioredis.from_url(settings.redis_url, decode_responses=True)
    return _redis


async def _is_duplicate(msg_id: str) -> bool:
    duplicate = await _webhook_intake.is_duplicate(msg_id, _get_redis())
    if duplicate:
        if _metrics_available:
            MESSAGE_DEDUP.inc()
        return True
    return False


@router.post("/feishu", response_model=None)
async def feishu_webhook(request: Request) -> ChallengeResponse | WebhookResponse | JSONResponse:
    """Handle Feishu event callbacks."""
    raw_body = await request.body()

    verify_signature = settings.feishu_verify_signature
    if verify_signature:
        timestamp = request.headers.get("X-Lark-Request-Timestamp", "")
        nonce = request.headers.get("X-Lark-Request-Nonce", "")
        signature = request.headers.get("X-Lark-Signature", "")
        if not (
            timestamp
            and nonce
            and signature
            and signature.isascii()
            and get_feishu_client().verify_signature(timestamp, nonce, raw_body, signature)
        ):
            logger.warning("webhook_signature_invalid")
            return JSONResponse(status_code=403, content={"detail": "Invalid signature"})

    try:
        body = json.loads(raw_body.decode("utf-8"))
    except (ValueError, RecursionError):
        return JSONResponse(status_code=400, content={"detail": "Invalid JSON"})
    if not isinstance(body, dict):
        return JSONResponse(status_code=400, content={"detail": "Invalid JSON"})

    if "challenge" in body:
        if not isinstance(body["challenge"], str):
            return JSONResponse(status_code=400, content={"detail": "Invalid challenge"})
        try:
            body["challenge"].encode("utf-8")
        except UnicodeEncodeError:
            return JSONResponse(status_code=400, content={"detail": "Invalid challenge"})
        return ChallengeResponse(challenge=body["challenge"])

    if not verify_signature:
        return WebhookResponse()
    incoming = _webhook_intake.extract_message_event(body)
    if incoming is None or not incoming.is_private_user_message:
        return WebhookResponse()
    text = _webhook_intake.extract_text(incoming)
    if text is None:
        return WebhookResponse()

    if _webhook_turns.locked():
        logger.warning("webhook_capacity_exhausted")
        return JSONResponse(status_code=503, content={"detail": "Webhook unavailable"})
    await _webhook_turns.acquire()
    task = None
    try:
        try:
            async with asyncio.timeout(_CLAIM_TIMEOUT_SECONDS):
                duplicate = await _is_duplicate(incoming.msg_id)
        except Exception:
            logger.warning("webhook_claim_failed")
            return JSONResponse(status_code=503, content={"detail": "Webhook unavailable"})
        if duplicate:
            return WebhookResponse()

        task = asyncio.create_task(
            _process_message(
                incoming.user_id,
                text,
                {"message_id": incoming.msg_id},
                incoming.chat_type,
                chat_id=incoming.chat_id,
                trace_id=getattr(request.state, "trace_id", ""),
            ),
        )
        _background_tasks.add(task)
        task.add_done_callback(_finish_background_task)
    finally:
        if task is None:
            _webhook_turns.release()

    logger.info("msg_received", user_hash=_hash_user_id(incoming.user_id), chat_type=incoming.chat_type)
    if _metrics_available:
        MESSAGES_RECEIVED.labels(chat_type=incoming.chat_type).inc()
    return WebhookResponse()


def _finish_background_task(task: asyncio.Task[None]) -> None:
    """Release capacity and report an unexpected task failure."""
    _background_tasks.discard(task)
    _webhook_turns.release()
    if not task.cancelled() and task.exception() is not None:
        logger.error("background_task_failed")


async def _process_message(
    user_id: str,
    text: str,
    message: dict,
    chat_type: str,
    user_name: str = "",
    chat_id: str = "",
    trace_id: str = "",
) -> None:
    """Process the message and send a reply."""
    user_hash = _hash_user_id(user_id)
    try:
        async with asyncio.timeout(_TURN_TIMEOUT_SECONDS):
            result = await _webhook_processing.process_message(
                WebhookProcessCommand(
                    user_id=user_id,
                    text=text,
                    message=message,
                    chat_type=chat_type,
                    user_name=user_name,
                    chat_id=chat_id,
                    trace_id=trace_id,
                ),
                agent=get_chat_agent_client(),
                messenger=get_feishu_client(),
                build_reply_card=_build_reply_card,
                acknowledge=False,
            )
    except TimeoutError:
        logger.error("msg_process_timeout", user_hash=user_hash)
    else:
        if result.status == "replied":
            logger.info("msg_replied", user_hash=user_hash, elapsed=f"{result.elapsed:.1f}s")
            if _metrics_available:
                MESSAGES_REPLIED.labels(status="success").inc()
                CHAT_LATENCY.observe(result.elapsed)
            return
        if result.status == "no_reply":
            logger.warning("msg_no_reply", user_hash=user_hash)
        else:
            logger.error("msg_process_error", user_hash=user_hash)
    if _metrics_available:
        MESSAGES_REPLIED.labels(status="error").inc()


def _build_reply_card(reply: str, elapsed: float) -> dict:
    """Build an AI reply card."""
    return require_tool_card_renderer().build_ai_reply_card(reply=reply, elapsed=elapsed)
