"""
FeishuClient - Feishu API client.

Responsibilities:
1. Manage API calls through the lark-oapi SDK with explicit tenant tokens.
2. Verify request signatures.
3. Wrap Feishu API calls.
"""
import asyncio
import hashlib
import hmac
import json
from functools import cached_property
from importlib import import_module
from time import monotonic_ns
from typing import Optional

from shared.config import settings
from shared.observability.privacy import hash_identifier
from shared.utils.logger import get_logger

from .errors import FeishuAPIError, feishu_error_handler

logger = get_logger("feishu.client")

_sdk_imported = False
_NANOSECONDS = 1_000_000_000
_TOKEN_REFRESH_BUFFER = 600 * _NANOSECONDS


async def _prepare_sdk() -> None:
    global _sdk_imported
    if not _sdk_imported:
        # The SDK imports every generated API. Keep the first import off the event loop.
        await asyncio.to_thread(import_module, "lark_oapi")
        _sdk_imported = True


def _http_status(response) -> int | None:
    status = getattr(getattr(response, "raw", None), "status_code", None)
    return status if type(status) is int else None


def _provider_code(response) -> int | None:
    code = getattr(response, "code", None)
    return code if type(code) is int else None


def _response_succeeded(response) -> bool:
    status = _http_status(response)
    return status is not None and 200 <= status < 300 and _provider_code(response) == 0


def _check_response(response, operation: str) -> None:
    if not _response_succeeded(response):
        raise FeishuAPIError(
            code=_provider_code(response) or 0,
            message=f"{operation} failed: Feishu rejected the request",
        )


def _message_id(response, operation: str) -> str:
    _check_response(response, operation)
    message_id = getattr(getattr(response, "data", None), "message_id", None)
    if not isinstance(message_id, str) or not message_id.strip():
        raise FeishuAPIError(message=f"{operation} failed: missing or invalid message ID")
    return message_id


class FeishuClient:
    """
    Feishu API client based on the lark-oapi SDK.

    Usage:
        client = FeishuClient(app_id, app_secret)
        await client.send_card(chat_id, card)
    """

    def __init__(
        self,
        app_id: Optional[str] = None,
        app_secret: Optional[str] = None,
        base_url: Optional[str] = None,
    ):
        self.app_id = app_id or settings.feishu_app_id
        _secret = settings.feishu_app_secret
        self.app_secret = app_secret or (_secret.get_secret_value() if _secret else "")
        self.base_url = base_url or settings.feishu_api_base_url
        self._tenant_token: tuple[str, int] | None = None
        self._token_lock = asyncio.Lock()

    @cached_property
    def _sdk(self):
        import lark_oapi as lark

        try:
            # Omit credentials so an unsigned request cannot fall back to synchronous auth.
            return (
                lark.Client.builder()
                .domain(self.base_url.removesuffix("/open-apis"))
                .enable_set_token(True)
                .timeout(30)
                .log_level(lark.LogLevel.WARNING)
                .build()
            )
        except Exception:
            raise FeishuAPIError(message="Feishu SDK configuration failed") from None

    async def get_access_token(self) -> str:
        """Fetch a fresh token to validate credentials."""
        token, _ = await self._fetch_tenant_token()
        return token

    async def _fetch_tenant_token(self) -> tuple[str, object]:
        if not self.app_id or not self.app_secret:
            raise FeishuAPIError(message="get_access_token: Feishu credentials are missing")
        await _prepare_sdk()
        from lark_oapi.api.auth.v3 import (
            InternalTenantAccessTokenRequest,
            InternalTenantAccessTokenRequestBody,
        )

        try:
            request = (
                InternalTenantAccessTokenRequest.builder()
                .request_body(
                    InternalTenantAccessTokenRequestBody.builder()
                    .app_id(self.app_id)
                    .app_secret(self.app_secret)
                    .build()
                )
                .build()
            )
            response = await self._sdk.auth.v3.tenant_access_token.ainternal(request)
            _check_response(response, "get_access_token")
            token = getattr(response, "tenant_access_token", None)
            lifetime = getattr(response, "expire", None)
            if token is None or lifetime is None:
                # Some SDK versions leave these fields in the raw JSON response.
                content = getattr(getattr(response, "raw", None), "content", None)
                if isinstance(content, (str, bytes)):
                    body = json.loads(content)
                    if isinstance(body, dict):
                        if token is None:
                            token = body.get("tenant_access_token")
                        if lifetime is None:
                            lifetime = body.get("expire")
        except FeishuAPIError:
            raise
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise FeishuAPIError(message="get_access_token: invalid Feishu response") from None
        except Exception:
            raise FeishuAPIError(message="get_access_token: Feishu request failed") from None

        if not isinstance(token, str) or not token or any(char.isspace() for char in token):
            raise FeishuAPIError(message="get_access_token: missing or invalid tenant access token")
        return token, lifetime

    async def _request_option(self):
        from lark_oapi.core.model import RequestOption

        async with self._token_lock:
            cached = self._tenant_token
            started_at = monotonic_ns()
            if cached and started_at < cached[1]:
                token = cached[0]
            else:
                self._tenant_token = None
                token, lifetime = await self._fetch_tenant_token()
                if type(lifetime) is not int or lifetime <= 0:
                    raise FeishuAPIError(message="get_access_token: invalid tenant token lifetime")
                now = monotonic_ns()
                expires_at = started_at + lifetime * _NANOSECONDS
                if expires_at <= now:
                    raise FeishuAPIError(message="get_access_token: tenant token expired")
                refresh_at = expires_at - _TOKEN_REFRESH_BUFFER
                if now < refresh_at:
                    self._tenant_token = token, refresh_at
        return RequestOption.builder().tenant_access_token(token).build()

    async def _call(self, send, request, operation: str):
        try:
            return await send(request, await self._request_option())
        except FeishuAPIError:
            raise
        except Exception:
            raise FeishuAPIError(message=f"{operation} failed: Feishu request failed") from None

    def verify_signature(
        self,
        timestamp: str,
        nonce: str,
        body: bytes,
        signature: str,
    ) -> bool:
        """
        Verify a Feishu request signature.

        Signature algorithm: SHA256(timestamp + nonce + encrypt_key + body).

        The encrypt_key must be configured when signature verification is used.
        Returning False for missing configuration avoids silently accepting
        callbacks when production configuration drifts.
        """
        encrypt_key = settings.feishu_encrypt_key.get_secret_value()
        if not encrypt_key:
            logger.error("feishu_signature_verification_misconfigured", reason="encrypt_key_not_configured")
            return False

        if not signature:
            logger.warning("feishu_signature_missing")
            return False

        content = f"{timestamp}{nonce}{encrypt_key}".encode() + body
        expected = hashlib.sha256(content).hexdigest()

        if not hmac.compare_digest(expected, signature):
            logger.warning("feishu_signature_mismatch")
            return False

        return True

    # === Message API ===

    @feishu_error_handler("send_card")
    async def send_card(
        self,
        receive_id: str,
        receive_id_type: str,
        card: dict,
    ) -> str:
        """
        Send an interactive card message.

        Args:
            receive_id: Receiver ID.
            receive_id_type: ID type ("open_id" | "chat_id" | "user_id").
            card: Card content.

        Returns:
            message_id

        Raises:
            FeishuAPIError: Raised when sending fails.
        """
        await _prepare_sdk()
        from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

        request = (
            CreateMessageRequest.builder()
            .receive_id_type(receive_id_type)
            .request_body(
                CreateMessageRequestBody.builder()
                .receive_id(receive_id)
                .msg_type("interactive")
                .content(json.dumps(card))
                .build()
            )
            .build()
        )
        response = await self._call(self._sdk.im.v1.message.acreate, request, "send_card")
        message_id = _message_id(response, "send_card")
        logger.info(
            "feishu_card_sent",
            receive_id_hash=hash_identifier(receive_id),
            message_hash=hash_identifier(message_id),
        )
        return message_id

    @feishu_error_handler("send_message")
    async def send_message(
        self,
        receive_id: str,
        receive_id_type: str,
        msg_type: str = "text",
        content: str = "",
    ) -> str:
        """
        Send a generic message such as text, rich text, or card content.

        Args:
            receive_id: Receiver ID.
            receive_id_type: ID type ("open_id" | "chat_id" | "user_id").
            msg_type: Message type ("text" | "interactive" | "post", etc.).
            content: Message content as an encoded JSON string serialized by the caller.

        Returns:
            message_id

        Raises:
            FeishuAPIError: Raised when sending fails.
        """
        await _prepare_sdk()
        from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

        request = (
            CreateMessageRequest.builder()
            .receive_id_type(receive_id_type)
            .request_body(
                CreateMessageRequestBody.builder()
                .receive_id(receive_id)
                .msg_type(msg_type)
                .content(content)
                .build()
            )
            .build()
        )
        response = await self._call(self._sdk.im.v1.message.acreate, request, "send_message")
        message_id = _message_id(response, "send_message")
        logger.info(
            "feishu_message_sent",
            receive_id_hash=hash_identifier(receive_id),
            msg_type=msg_type,
            message_hash=hash_identifier(message_id),
        )
        return message_id

    @feishu_error_handler("update_card")
    async def update_card(
        self,
        message_id: str,
        card: dict,
    ) -> bool:
        """
        Update a sent card.

        Used to update card state after an operation, for example after
        confirmation.

        Raises:
            FeishuAPIError: Raised when updating fails.
        """
        await _prepare_sdk()
        from lark_oapi.api.im.v1 import PatchMessageRequest, PatchMessageRequestBody

        request = (
            PatchMessageRequest.builder()
            .message_id(message_id)
            .request_body(
                PatchMessageRequestBody.builder()
                .content(json.dumps(card))
                .build()
            )
            .build()
        )
        response = await self._call(self._sdk.im.v1.message.apatch, request, "update_card")
        _check_response(response, "update_card")
        logger.info("feishu_card_updated", message_hash=hash_identifier(message_id))
        return True

    @feishu_error_handler("reply_message")
    async def reply_message(
        self,
        message_id: str,
        content: str,
        msg_type: str = "text",
    ) -> str:
        """
        Reply to a message.

        Args:
            message_id: Message ID to reply to.
            content: Reply content.
            msg_type: Message type.

        Returns:
            New message_id.

        Raises:
            FeishuAPIError: Raised when replying fails.
        """
        await _prepare_sdk()
        from lark_oapi.api.im.v1 import ReplyMessageRequest, ReplyMessageRequestBody

        if msg_type == "text":
            encoded_content = json.dumps({"text": content})
        else:
            encoded_content = content

        request = (
            ReplyMessageRequest.builder()
            .message_id(message_id)
            .request_body(
                ReplyMessageRequestBody.builder()
                .msg_type(msg_type)
                .content(encoded_content)
                .build()
            )
            .build()
        )
        response = await self._call(self._sdk.im.v1.message.areply, request, "reply_message")
        return _message_id(response, "reply_message")

    async def add_reaction(self, message_id: str, emoji_type: str = "OnIt") -> bool:
        """
        Add an emoji reaction to a message.

        Args:
            message_id: Message ID.
            emoji_type: Emoji type such as "OnIt", "THUMBSUP", or "HEART".

        Returns:
            Whether the reaction succeeded.
        """
        await _prepare_sdk()
        from lark_oapi.api.im.v1 import (
            CreateMessageReactionRequest,
            CreateMessageReactionRequestBody,
            Emoji,
        )

        try:
            emoji = Emoji.builder().emoji_type(emoji_type).build()
            body = CreateMessageReactionRequestBody.builder().reaction_type(emoji).build()
            request = (
                CreateMessageReactionRequest.builder()
                .message_id(message_id)
                .request_body(body)
                .build()
            )
            response = await self._call(self._sdk.im.v1.message_reaction.acreate, request, "add_reaction")
            if not _response_succeeded(response):
                logger.warning("feishu_add_reaction_failed", code=_provider_code(response))
                return False
            logger.info(
                "feishu_reaction_added",
                message_hash=hash_identifier(message_id),
                emoji=emoji_type,
            )
            return True
        except Exception:
            logger.warning("feishu_add_reaction_error")
            return False

    async def get_user_info(self, open_id: str) -> dict:
        """
        Get user information.

        Converts open_id to a display name. This method does not raise on
        failure; it returns a default value instead.
        """
        try:
            await _prepare_sdk()
            from lark_oapi.api.contact.v3 import GetUserRequest

            request = (
                GetUserRequest.builder()
                .user_id(open_id)
                .user_id_type("open_id")
                .build()
            )
            response = await self._call(self._sdk.contact.v3.user.aget, request, "get_user_info")
            if not _response_succeeded(response):
                logger.warning(
                    "feishu_get_user_error",
                    code=_provider_code(response),
                    open_id_hash=hash_identifier(open_id),
                )
                return {"name": "Unknown", "open_id": open_id}
            user = response.data.user
            return {
                "name": user.name,
                "email": getattr(user, "email", ""),
                "open_id": open_id,
            }
        except Exception:
            logger.warning("feishu_get_user_error", open_id_hash=hash_identifier(open_id))
            return {"name": "Unknown", "open_id": open_id}

    async def lookup_user_ids(
        self,
        *,
        emails: list[str] | None = None,
        mobiles: list[str] | None = None,
    ) -> list[dict[str, str]]:
        """Resolve emails or mobile numbers into Feishu open IDs."""
        await _prepare_sdk()
        from lark_oapi.api.contact.v3 import BatchGetIdUserRequest, BatchGetIdUserRequestBody

        request = (
            BatchGetIdUserRequest.builder()
            .user_id_type("open_id")
            .request_body(
                BatchGetIdUserRequestBody.builder()
                .emails(emails or [])
                .mobiles(mobiles or [])
                .include_resigned(False)
                .build()
            )
            .build()
        )
        response = await self._call(self._sdk.contact.v3.user.abatch_get_id, request, "lookup_user_ids")
        if not _response_succeeded(response) or not response.data:
            return []
        return [
            {"user_id": user.user_id}
            for user in (response.data.user_list or [])
            if user.user_id
        ]


# Global client instance, initialized lazily.
_feishu_client: Optional[FeishuClient] = None


def get_feishu_client() -> FeishuClient:
    """Return the FeishuClient singleton."""
    global _feishu_client
    if _feishu_client is None:
        _feishu_client = FeishuClient()
    return _feishu_client


feishu_client = get_feishu_client
