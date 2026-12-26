"""
BitableService - Feishu Bitable operation service.

Provides Bitable CRUD operations through the lark-oapi SDK.
"""
import hashlib
import json
from typing import Any

from shared.config import settings
from shared.core.integration_ports import BitableCreateRejected
from shared.utils.logger import get_logger

from .client import _check_response, _http_status, _prepare_sdk, _provider_code, get_feishu_client
from .errors import FeishuAPIError

logger = get_logger("feishu.bitable")
_CREATE_REJECTION_CODES = {
    1254040, 1254041, 1254045,  # Base, table, or field name not found.
    1254060, 1254061, 1254062, 1254063, 1254064, 1254065, 1254066, 1254067,  # Field conversion.
    1254302,  # Access denied.
}


class BitableService:
    """Feishu Bitable service."""

    def __init__(self):
        self.app_token = settings.feishu_bitable_app_token
        self.table_id = settings.feishu_bitable_table_id

    @property
    def projection_target(self) -> str:
        domain = get_feishu_client().base_url.removesuffix("/open-apis")
        return hashlib.sha256(json.dumps([domain, self.app_token, self.table_id]).encode()).hexdigest()

    async def list_tables(self, app_token: str | None = None) -> list[dict]:
        """List all tables in a Bitable app."""
        await _prepare_sdk()
        from lark_oapi.api.bitable.v1 import ListAppTableRequest

        token = app_token or self.app_token
        req = ListAppTableRequest.builder().app_token(token).build()
        client = get_feishu_client()
        resp = await client._call(client._sdk.bitable.v1.app_table.alist, req, "list_tables")
        _check_response(resp, "list_tables")
        return [
            {"table_id": t.table_id, "name": t.name}
            for t in (resp.data.items or [])
        ]

    async def list_records(
        self,
        app_token: str | None = None,
        table_id: str | None = None,
        page_size: int = 100,
        page_token: str | None = None,
        filter_expr: str | None = None,
    ) -> dict[str, Any]:
        """Query Bitable records."""
        await _prepare_sdk()
        from lark_oapi.api.bitable.v1 import ListAppTableRecordRequest

        token = app_token or self.app_token
        tid = table_id or self.table_id

        builder = (
            ListAppTableRecordRequest.builder()
            .app_token(token)
            .table_id(tid)
            .page_size(page_size)
        )
        if page_token:
            builder.page_token(page_token)
        if filter_expr:
            builder.filter(filter_expr)

        client = get_feishu_client()
        resp = await client._call(
            client._sdk.bitable.v1.app_table_record.alist, builder.build(), "list_records"
        )
        _check_response(resp, "list_records")

        items = []
        for record in resp.data.items or []:
            items.append({
                "record_id": record.record_id,
                "fields": record.fields,
            })

        return {
            "items": items,
            "page_token": resp.data.page_token,
            "has_more": resp.data.has_more,
            "total": resp.data.total,
        }

    async def create_record(
        self,
        fields: dict[str, Any],
        app_token: str | None = None,
        table_id: str | None = None,
    ) -> str:
        """Create a record and return its record_id."""
        await _prepare_sdk()
        from lark_oapi.api.bitable.v1 import AppTableRecord, CreateAppTableRecordRequest

        token = app_token or self.app_token
        tid = table_id or self.table_id

        req = (
            CreateAppTableRecordRequest.builder()
            .app_token(token)
            .table_id(tid)
            .request_body(AppTableRecord.builder().fields(fields).build())
            .build()
        )
        client = get_feishu_client()
        resp = await client._call(client._sdk.bitable.v1.app_table_record.acreate, req, "create_record")
        code = _provider_code(resp)
        if code in _CREATE_REJECTION_CODES and _http_status(resp) in (200, 400, 403, 404):
            raise BitableCreateRejected(f"create_record failed: provider rejected with code {code}")
        _check_response(resp, "create_record")
        record = getattr(getattr(resp, "data", None), "record", None)
        record_id = getattr(record, "record_id", None)
        if not isinstance(record_id, str) or not record_id.strip():
            raise FeishuAPIError(message="create_record failed: missing or invalid record ID")
        return record_id

    async def update_record(
        self,
        record_id: str,
        fields: dict[str, Any],
        app_token: str | None = None,
        table_id: str | None = None,
    ) -> bool:
        """Update a record."""
        await _prepare_sdk()
        from lark_oapi.api.bitable.v1 import AppTableRecord, UpdateAppTableRecordRequest

        token = app_token or self.app_token
        tid = table_id or self.table_id

        req = (
            UpdateAppTableRecordRequest.builder()
            .app_token(token)
            .table_id(tid)
            .record_id(record_id)
            .request_body(AppTableRecord.builder().fields(fields).build())
            .build()
        )
        client = get_feishu_client()
        resp = await client._call(client._sdk.bitable.v1.app_table_record.aupdate, req, "update_record")
        _check_response(resp, "update_record")
        return True

    async def list_all_records(
        self,
        app_token: str | None = None,
        table_id: str | None = None,
        filter_expr: str | None = None,
    ) -> list[dict]:
        """Fetch all records across pages."""
        all_items = []
        page_token = None
        while True:
            result = await self.list_records(
                app_token=app_token,
                table_id=table_id,
                page_size=100,
                page_token=page_token,
                filter_expr=filter_expr,
            )
            all_items.extend(result.get("items", []))
            if not result.get("has_more"):
                break
            page_token = result.get("page_token")
        return all_items

    async def list_fields(
        self,
        app_token: str | None = None,
        table_id: str | None = None,
    ) -> list[dict]:
        """List all fields for a table."""
        await _prepare_sdk()
        from lark_oapi.api.bitable.v1 import ListAppTableFieldRequest

        token = app_token or self.app_token
        tid = table_id or self.table_id
        req = (
            ListAppTableFieldRequest.builder()
            .app_token(token)
            .table_id(tid)
            .build()
        )
        client = get_feishu_client()
        resp = await client._call(client._sdk.bitable.v1.app_table_field.alist, req, "list_fields")
        _check_response(resp, "list_fields")
        return [
            {"field_id": f.field_id, "field_name": f.field_name, "type": f.type}
            for f in (resp.data.items or [])
        ]

    async def create_field(
        self,
        field_name: str,
        field_type: int = 1,
        app_token: str | None = None,
        table_id: str | None = None,
    ) -> dict:
        """Create a field. Types: 1=text, 2=number, 3=single-select, 4=multi-select, 5=date, 7=checkbox, 11=user, 15=url."""
        await _prepare_sdk()
        from lark_oapi.api.bitable.v1 import AppTableField, CreateAppTableFieldRequest

        token = app_token or self.app_token
        tid = table_id or self.table_id

        req = (
            CreateAppTableFieldRequest.builder()
            .app_token(token)
            .table_id(tid)
            .request_body(
                AppTableField.builder()
                .field_name(field_name)
                .type(field_type)
                .build()
            )
            .build()
        )
        client = get_feishu_client()
        resp = await client._call(client._sdk.bitable.v1.app_table_field.acreate, req, "create_field")
        _check_response(resp, "create_field")
        return {
            "field_id": resp.data.field.field_id,
            "field_name": resp.data.field.field_name,
            "type": resp.data.field.type,
        }


def get_bitable_service() -> BitableService:
    """Return the BitableService singleton."""
    return _bitable_service


_bitable_service = BitableService()
bitable_service = _bitable_service
