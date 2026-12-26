"""Application use cases for Feishu webhook message intake."""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Awaitable
from dataclasses import dataclass
from typing import Any, Mapping, Protocol

DEDUP_TTL_SECONDS = 300
USER_INFO_TTL_SECONDS = 3600
_PROVIDER_MENTIONS = re.compile(r"^(?:@_user_[0-9]+(?:\s+|$))+")
# Keep these command prefixes aligned with rust/gateway/src/matcher.rs.
_COMMAND = re.compile(
    r"^(?:/|(?:查看|列出|显示).*(?:需求|待确认)|待确认|(?:确认|拒绝)\s+req_\w+|有什么技能|能做什么|帮助)",
    re.IGNORECASE,
)


class WebhookCachePort(Protocol):
    """Cache operations required by webhook intake."""

    def set(self, key: str, value: str, /, *, nx: bool, ex: int) -> Awaitable[object]:
        """Set a cache value."""

    def get(self, key: str, /) -> Awaitable[str | bytes | None]:
        """Return a cached value."""

    def setex(self, key: str, ttl: int, value: str, /) -> Awaitable[object]:
        """Set a cached value with expiry."""


class FeishuUserDirectoryPort(Protocol):
    """Feishu user lookup operations required by webhook intake."""

    async def get_user_info(self, user_id: str) -> dict[str, Any]:
        """Return Feishu user profile data."""


@dataclass(frozen=True, slots=True)
class FeishuWebhookMessage:
    """Immutable, normalized metadata for one Feishu message event."""

    msg_id: str
    msg_type: str
    chat_type: str
    chat_id: str
    user_id: str
    content: str
    sender_type: str = ""

    @classmethod
    def from_webhook_body(
        cls,
        body: Mapping[str, Any],
    ) -> "FeishuWebhookMessage | None":
        """Translate a Feishu webhook body into local message vocabulary."""
        header = _mapping(body.get("header"))
        event = _mapping(body.get("event"))
        if header.get("event_type", "") != "im.message.receive_v1":
            return None

        message = _mapping(event.get("message"))
        sender = _mapping(event.get("sender"))
        sender_id = _mapping(sender.get("sender_id"))
        return cls(
            msg_id=_text(message.get("message_id")),
            msg_type=_text(message.get("message_type")),
            chat_type=_text(message.get("chat_type")),
            chat_id=_text(message.get("chat_id")),
            user_id=_text(sender_id.get("open_id")),
            content=_text(message.get("content")),
            sender_type=_text(sender.get("sender_type")),
        )

    @property
    def is_text(self) -> bool:
        """Return whether the message is a text message."""
        return self.msg_type == "text"

    @property
    def is_private_user_message(self) -> bool:
        """Return whether the public webhook can process this message."""
        return (
            self.chat_type == "p2p"
            and self.sender_type == "user"
            and all(_valid_id(value) for value in (self.user_id, self.chat_id, self.msg_id))
        )

    def text_content(self) -> str | None:
        """Return normalized text content with bot mention prefixes removed."""
        if not self.is_text:
            return None
        try:
            content = _mapping(json.loads(self.content))
            text = _text(content.get("text")).strip()
            text.encode("utf-8")
        except (ValueError, RecursionError):
            return None

        if self.chat_type == "group" and text.startswith("@"):
            text = text.partition(" ")[2].strip()
        else:
            text = _PROVIDER_MENTIONS.sub("", text)
        return text or None


def hash_user_id(user_id: str) -> str:
    """Return a short one-way identifier for PII-safe logs."""
    return hashlib.sha256(user_id.encode()).hexdigest()[:12]


def user_info_cache_key(user_id: str) -> str:
    """Return the Redis cache key for a Feishu user profile."""
    return f"chat:user_info:{hashlib.sha256(user_id.encode()).hexdigest()[:16]}"


class FeishuWebhookIntakeUseCase:
    """Application boundary for Feishu webhook intake decisions."""

    async def is_duplicate(
        self,
        msg_id: str,
        cache: WebhookCachePort,
        *,
        ttl_seconds: int = DEDUP_TTL_SECONDS,
    ) -> bool:
        was_set = await cache.set(
            f"chat:dedup:{msg_id}",
            "1",
            nx=True,
            ex=ttl_seconds,
        )
        return not bool(was_set)

    def extract_message_event(
        self,
        body: dict[str, Any],
    ) -> FeishuWebhookMessage | None:
        return FeishuWebhookMessage.from_webhook_body(body)

    def extract_text(self, message: FeishuWebhookMessage) -> str | None:
        text = message.text_content()
        return text if text and not _COMMAND.match(text) else None

    async def resolve_user_name(
        self,
        user_id: str,
        *,
        cache: WebhookCachePort,
        user_directory: FeishuUserDirectoryPort,
        ttl_seconds: int = USER_INFO_TTL_SECONDS,
    ) -> str:
        try:
            cache_key = user_info_cache_key(user_id)
            cached = await cache.get(cache_key)
            if isinstance(cached, str) and cached:
                return cached
            user_info = await user_directory.get_user_info(user_id)
            user_name = _text(user_info.get("name"))
            if user_name:
                await cache.setex(cache_key, ttl_seconds, user_name)
            return user_name
        except Exception:
            return ""


def _mapping(value: Any) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    return {}


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _valid_id(value: str) -> bool:
    return (
        bool(value)
        and value.isprintable()
        and value == value.strip()
        and value.lower() not in {"unknown", "anonymous"}
    )
