"""Application use cases for confirmed Bitable card operations."""
from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol
from unicodedata import category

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


def _format_fields_display(fields: dict[str, Any]) -> str:
    """Render the reviewed values as JSON in the card's plain-text element."""
    rendered = json.dumps(fields, ensure_ascii=False, sort_keys=True, indent=2)
    return "".join(
        json.dumps(char)[1:-1]
        if char != "\n" and category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"}
        else char
        for char in rendered
    )


def sanitize_fields(fields: dict[str, Any]) -> dict[str, Any]:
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
                    if not isinstance(item, dict):
                        raise ValueError("Invalid Bitable record link")
                    ids = item.get("record_ids")
                    if ids is None:
                        continue
                    if not isinstance(ids, list) or not all(isinstance(item, str) for item in ids):
                        raise ValueError("Invalid Bitable record link")
                    all_ids.extend(ids)
                if all_ids:
                    cleaned[key] = all_ids
                continue
            if "id" in first and str(first.get("id", "")).startswith("ou_"):
                if any(not isinstance(item, dict) or "id" not in item for item in value):
                    raise ValueError("Invalid Bitable person value")
                cleaned[key] = [{"id": item["id"]} for item in value]
                continue

        cleaned[key] = value
    return cleaned


class BitableLinkResolutionError(Exception):
    """The provider cannot establish the exact linked records for review."""


async def resolve_duplex_links(
    fields: dict[str, Any],
    table_id: str,
    *,
    bitable: BitableTablePort,
    config: ChatAgentCoreConfig,
) -> dict[str, Any]:
    """Resolve member references before the approval card displays them."""
    member_table = config.feishu_bitable_member_table_id
    if not member_table:
        return fields

    person_fields = {
        key: value
        for key, value in fields.items()
        if isinstance(value, list) and any(
            isinstance(item, dict) and str(item.get("id", "")).startswith("ou_")
            for item in value
        )
    }
    if not person_fields:
        return fields

    try:
        field_list = await bitable.list_fields(
            app_token=config.feishu_bitable_app_token,
            table_id=table_id,
        )
        field_types = {field["field_name"]: field["type"] for field in field_list}
        duplex_fields = {
            key: value for key, value in person_fields.items() if field_types[key] in (20, 21)
        }
    except Exception:
        raise BitableLinkResolutionError from None

    if not duplex_fields:
        return fields

    to_resolve: dict[str, list[str]] = {}
    for key, people in duplex_fields.items():
        open_ids: list[str] = []
        for person in people:
            oid = person.get("id") if isinstance(person, dict) else None
            if not isinstance(oid, str) or not oid.startswith("ou_"):
                raise BitableLinkResolutionError
            open_ids.append(oid)
        to_resolve[key] = open_ids

    # Check every page so duplicates on later pages cannot change the approved target.
    requested_ids = {oid for ids in to_resolve.values() for oid in ids}
    member_records: dict[str, str] = {}
    page_token = None
    seen_page_tokens: set[str] = set()
    try:
        while True:
            page = await bitable.list_records(
                app_token=config.feishu_bitable_app_token,
                table_id=member_table,
                page_size=100,
                page_token=page_token,
            )
            for record in page["items"]:
                for value in record["fields"].values():
                    if not isinstance(value, list):
                        continue
                    for person in value:
                        oid = person.get("id") if isinstance(person, dict) else None
                        if not isinstance(oid, str) or oid not in requested_ids:
                            continue
                        record_id = record["record_id"]
                        if not isinstance(record_id, str) or not record_id.strip():
                            raise BitableLinkResolutionError
                        if member_records.setdefault(oid, record_id) != record_id:
                            raise BitableLinkResolutionError
            if not page.get("has_more"):
                break
            page_token = page.get("page_token")
            if not isinstance(page_token, str) or not page_token or page_token in seen_page_tokens:
                raise BitableLinkResolutionError
            seen_page_tokens.add(page_token)
    except Exception:
        raise BitableLinkResolutionError from None

    if requested_ids - member_records.keys():
        raise BitableLinkResolutionError
    return {
        **fields,
        **{key: [member_records[oid] for oid in ids] for key, ids in to_resolve.items()},
    }


class BitableOperationUseCase:
    """Application boundary for confirmed Bitable write operations."""

    async def confirm_update(
        self,
        command: BitableConfirmCommand,
        *,
        bitable: BitableTablePort,
        claim_pending: PendingOperationClaim,
        renderer: ToolCardRendererPort,
    ) -> BitableOperationResult:
        pending = await claim_pending(command.action_id, command.user_id, "update")
        if pending is None or pending.record_id is None:
            return BitableOperationResult(card=renderer.build_bitable_operation_unavailable())

        record_id = pending.record_id
        fields = pending.approved_fields
        table_id = pending.table_id
        try:
            await bitable.update_record(record_id, fields, table_id=table_id)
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
    ) -> BitableOperationResult:
        pending = await claim_pending(command.action_id, command.user_id, "create")
        if pending is None:
            return BitableOperationResult(card=renderer.build_bitable_operation_unavailable())

        fields = pending.approved_fields
        table_id = pending.table_id
        try:
            record_id = await bitable.create_record(fields, table_id=table_id)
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
                fields=pending.approved_fields,
            ),
            denial_tracking_failed=denial_tracking_failed,
        )
