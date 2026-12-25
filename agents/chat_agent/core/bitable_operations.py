"""Application use cases for confirmed Bitable card operations."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from shared.core import BitableTablePort

from .card_ports import ToolCardRendererPort
from .config import ChatAgentCoreConfig
from .domain.pending_bitable_operation import PendingBitableOperation

PendingOperationClaim = Callable[[str, str, str], Awaitable[PendingBitableOperation | None]]


@dataclass(frozen=True, slots=True)
class BitableConfirmCommand:
    """Command for confirming a Bitable record update."""

    user_id: str = ""
    user_name: str = ""
    action_id: str = ""


@dataclass(frozen=True, slots=True)
class BitableCreateCommand:
    """Command for confirming a Bitable record creation."""

    user_id: str = ""
    user_name: str = ""
    action_id: str = ""


@dataclass(frozen=True, slots=True)
class BitableRejectCommand:
    """Command for rejecting a proposed Bitable operation."""

    action_type: str = ""
    user_id: str = ""
    user_name: str = ""
    action_id: str = ""


@dataclass(frozen=True, slots=True)
class BitableOperationLogCommand:
    """Operation-log request emitted by a confirmed Bitable operation."""

    user_id: str
    user_name: str
    action: str
    result: str
    table_id: str = ""
    record_id: str = ""
    fields: dict[str, Any] | None = None
    error_message: str = ""


@dataclass(frozen=True, slots=True)
class BitableOperationResult:
    """Use-case result for an HTTP adapter to return and record asynchronously."""

    card: dict[str, Any]
    operation_log: BitableOperationLogCommand | None = None
    denial_tracking_failed: bool = False


class BitableDenialTrackerPort(Protocol):
    """Denial-tracking operation needed by Bitable rejection use cases."""

    async def record_denial(
        self,
        *,
        agent_id: str,
        user_id: str,
        action_type: str,
        table_id: str = "",
        reason: str = "",
    ) -> None:
        """Record that a user rejected a proposed action."""


def _format_field_value(v):
    """Format a bitable field value for human-readable card display."""
    if v is None:
        return ""
    # List of dicts → extract names/text
    if isinstance(v, list) and v and all(isinstance(item, dict) for item in v):
        names = []
        for item in v:
            name = item.get("name") or item.get("text") or item.get("id", "")
            if name:
                names.append(str(name))
        return "、".join(names) if names else str(v)
    # Timestamp in ms (10+ digits, reasonable date range)
    if isinstance(v, (int, float)) and 1_000_000_000_000 < v < 3_000_000_000_000:
        try:
            dt = datetime.fromtimestamp(v / 1000, tz=UTC)
            return dt.strftime("%Y-%m-%d")
        except (ValueError, OSError):
            pass
    return str(v)


def _format_fields_display(fields: dict) -> str:
    """Format fields dict into readable markdown lines for card display."""
    return "\n".join(
        f"- {k}: {_format_field_value(v)}"
        for k, v in fields.items()
        if v is not None
    )


def sanitize_fields(fields: dict[str, Any], table_id: str = "") -> dict[str, Any]:
    """Sanitize field values to match Feishu Bitable API requirements."""
    cleaned: dict[str, Any] = {}
    for key, value in fields.items():
        if value is None:
            continue

        if isinstance(value, list) and value and isinstance(value[0], dict):
            first = value[0]
            if "record_ids" in first:
                all_ids: list[str] = []
                for item in value:
                    ids = item.get("record_ids") or []
                    all_ids.extend(ids)
                if all_ids:
                    cleaned[key] = all_ids
                continue
            if "id" in first and str(first.get("id", "")).startswith("ou_"):
                cleaned[key] = [{"id": item["id"]} for item in value if "id" in item]
                continue

        cleaned[key] = value
    return cleaned


class BitableOperationUseCase:
    """Application boundary for confirmed Bitable write operations."""

    async def resolve_duplex_links(
        self,
        fields: dict[str, Any],
        table_id: str = "",
        *,
        bitable: BitableTablePort,
        config: ChatAgentCoreConfig,
    ) -> dict[str, Any]:
        target_table = table_id or config.feishu_bitable_table_id
        member_table = config.feishu_bitable_member_table_id
        if not member_table:
            return fields

        try:
            field_list = await bitable.list_fields(
                app_token=config.feishu_bitable_app_token,
                table_id=target_table,
            )
        except Exception:
            return fields

        duplex_fields = {
            field["field_name"] for field in field_list if field.get("type") in (20, 21)
        }
        if not duplex_fields:
            return fields

        to_resolve: dict[str, list[str]] = {}
        for key, value in fields.items():
            if key not in duplex_fields:
                continue
            if isinstance(value, list) and value and isinstance(value[0], dict):
                open_ids = [
                    item["id"]
                    for item in value
                    if isinstance(item, dict)
                    and str(item.get("id", "")).startswith("ou_")
                ]
                if open_ids:
                    to_resolve[key] = open_ids

        if not to_resolve:
            return fields

        try:
            all_open_ids = {oid for ids in to_resolve.values() for oid in ids}
            records = await bitable.list_records(
                app_token=config.feishu_bitable_app_token,
                table_id=member_table,
                page_size=100,
            )
            oid_to_rec: dict[str, str] = {}
            for record in records.get("items", []):
                for field_value in record.get("fields", {}).values():
                    if isinstance(field_value, list):
                        for item in field_value:
                            if (
                                isinstance(item, dict)
                                and item.get("id") in all_open_ids
                            ):
                                oid_to_rec[item["id"]] = record["record_id"]
        except Exception:
            return fields

        resolved = dict(fields)
        for key, open_ids in to_resolve.items():
            rec_ids = [oid_to_rec[oid] for oid in open_ids if oid in oid_to_rec]
            if rec_ids:
                resolved[key] = rec_ids
        return resolved

    async def confirm_update(
        self,
        command: BitableConfirmCommand,
        *,
        bitable: BitableTablePort,
        claim_pending: PendingOperationClaim,
        renderer: ToolCardRendererPort,
        config: ChatAgentCoreConfig,
    ) -> BitableOperationResult:
        pending = await claim_pending(command.action_id, command.user_id, "update")
        if pending is None or pending.record_id is None:
            return BitableOperationResult(card=renderer.build_bitable_operation_unavailable())

        record_id = pending.record_id
        fields = pending.fields
        table_id = pending.table_id
        try:
            sanitized = sanitize_fields(fields, table_id)
            sanitized = await self.resolve_duplex_links(
                sanitized,
                table_id,
                bitable=bitable,
                config=config,
            )
            await bitable.update_record(record_id, sanitized, table_id=table_id)
            field_lines = _format_fields_display(fields)
            return BitableOperationResult(
                card=renderer.build_bitable_update_success(
                    record_id=record_id,
                    field_lines=field_lines,
                ),
                operation_log=BitableOperationLogCommand(
                    user_id=pending.proposer_id,
                    user_name=command.user_name,
                    action="confirm_update",
                    result="success",
                    table_id=table_id,
                    record_id=record_id,
                    fields=fields,
                ),
            )
        except Exception:
            return BitableOperationResult(
                card=renderer.build_bitable_update_failure(record_id=record_id),
                operation_log=BitableOperationLogCommand(
                    user_id=pending.proposer_id,
                    user_name=command.user_name,
                    action="confirm_update",
                    result="failed",
                    table_id=table_id,
                    record_id=record_id,
                    fields=fields,
                    error_message="The Bitable write result could not be confirmed.",
                ),
            )

    async def create_record(
        self,
        command: BitableCreateCommand,
        *,
        bitable: BitableTablePort,
        claim_pending: PendingOperationClaim,
        renderer: ToolCardRendererPort,
        config: ChatAgentCoreConfig,
    ) -> BitableOperationResult:
        pending = await claim_pending(command.action_id, command.user_id, "create")
        if pending is None:
            return BitableOperationResult(card=renderer.build_bitable_operation_unavailable())

        fields = pending.fields
        table_id = pending.table_id
        try:
            sanitized = sanitize_fields(fields, table_id)
            sanitized = await self.resolve_duplex_links(
                sanitized,
                table_id,
                bitable=bitable,
                config=config,
            )
            record_id = await bitable.create_record(sanitized, table_id=table_id)
            field_lines = _format_fields_display(fields)
            return BitableOperationResult(
                card=renderer.build_bitable_create_success(
                    record_id=record_id,
                    field_lines=field_lines,
                ),
                operation_log=BitableOperationLogCommand(
                    user_id=pending.proposer_id,
                    user_name=command.user_name,
                    action="confirm_create",
                    result="success",
                    table_id=table_id,
                    record_id=record_id,
                    fields=fields,
                ),
            )
        except Exception:
            return BitableOperationResult(
                card=renderer.build_bitable_create_failure(),
                operation_log=BitableOperationLogCommand(
                    user_id=pending.proposer_id,
                    user_name=command.user_name,
                    action="confirm_create",
                    result="failed",
                    table_id=table_id,
                    fields=fields,
                    error_message="The Bitable write result could not be confirmed.",
                ),
            )

    async def reject_operation(
        self,
        command: BitableRejectCommand,
        *,
        claim_pending: PendingOperationClaim,
        renderer: ToolCardRendererPort,
        denial_tracker: BitableDenialTrackerPort,
    ) -> BitableOperationResult:
        pending = await claim_pending(command.action_id, command.user_id, command.action_type)
        if pending is None:
            return BitableOperationResult(card=renderer.build_bitable_operation_unavailable())

        denial_tracking_failed = False
        try:
            await denial_tracker.record_denial(
                agent_id="chat-agent",
                user_id=pending.proposer_id,
                action_type=pending.operation,
                table_id=pending.table_id,
                reason="user_rejected",
            )
        except Exception:
            denial_tracking_failed = True

        return BitableOperationResult(
            card=renderer.build_bitable_rejection(action_type=pending.operation),
            operation_log=BitableOperationLogCommand(
                user_id=pending.proposer_id,
                user_name=command.user_name,
                action=f"reject_{pending.operation}",
                result="rejected",
                table_id=pending.table_id,
                record_id=pending.record_id or "",
                fields=pending.fields,
            ),
            denial_tracking_failed=denial_tracking_failed,
        )
