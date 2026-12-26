"""Budget HTTP routes for the Control Plane API."""

import json
from collections.abc import Awaitable, Callable
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi import status as http_status
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from shared.api import raise_control_plane_api_error

from ..api_serialization import row_to_dict
from ..budget_guard import BudgetGuard, BudgetHold, BudgetHoldConflict, BudgetHoldNotFound
from ..budget_guard_ports import BudgetHoldCursorError
from ..budget_use_cases import (
    ActiveBudgetPolicyConflictError,
    BudgetPolicyNotFoundError,
    create_budget_policy_with_audit,
    update_budget_policy_with_audit,
)
from ..budget_use_cases import get_budget_policy as get_budget_policy_from_store
from ..budget_use_cases import list_budget_policies as list_budget_policies_from_store
from ..budget_use_cases import list_budget_usage as list_budget_usage_from_store
from ..domain.budget_amount import BudgetAmount
from ..domain.budget_policy import (
    BUDGET_POLICY_STATUS_ACTIVE,
    InvalidBudgetPolicyError,
    InvalidBudgetPolicyTransitionError,
    is_budget_policy_status,
    normalize_budget_policy_status,
)
from ..models import BudgetPeriod, BudgetPolicy, BudgetScope, BudgetUsage
from ..operator_auth import OperatorPrincipal, require_operator
from ..store_factory import ControlPlaneStores
from ..unit_of_work import ControlPlaneUnitOfWork
from .dependencies import (
    CompanyResolver,
    StoresDependency,
    UnitOfWorkDependency,
    clean_string_list,
)


class BudgetPolicyCreateRequest(BaseModel):
    company_id: str | None = Field(default=None, min_length=1, max_length=48)
    scope: BudgetScope
    period: BudgetPeriod
    limit_usd: float = Field(gt=0)
    scope_id: str | None = Field(default=None, max_length=64)
    warning_threshold: float = Field(default=0.8, gt=0, le=1)
    status: str = Field(default=BUDGET_POLICY_STATUS_ACTIVE, min_length=1, max_length=32)
    model_allowlist: list[str] = Field(default_factory=list, max_length=100)
    created_by: str = Field(default="api", min_length=1, max_length=128)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("scope_id", mode="before")
    @classmethod
    def _clean_optional_string(cls, value: Any) -> str | None:
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned or None

    @field_validator("status", mode="before")
    @classmethod
    def _clean_status(cls, value: Any) -> str:
        return normalize_budget_policy_status(str(value or ""))

    @field_validator("created_by", mode="before")
    @classmethod
    def _clean_created_by(cls, value: Any) -> str:
        return str(value or "api").strip() or "api"

    @field_validator("status")
    @classmethod
    def _validate_status(cls, value: str) -> str:
        if not is_budget_policy_status(value):
            raise ValueError("budget policy status must be active, paused, or archived")
        return value

    @field_validator("model_allowlist", mode="before")
    @classmethod
    def _clean_model_allowlist(cls, value: Any) -> list[str]:
        return clean_string_list(value)

    @model_validator(mode="after")
    def _validate_scope_id(self) -> "BudgetPolicyCreateRequest":
        if self.scope == BudgetScope.COMPANY:
            if self.scope_id is not None:
                raise ValueError("company budget policies must not set scope_id")
        elif not self.scope_id:
            raise ValueError("goal, agent, and work_item budget policies require scope_id")
        return self


class BudgetPolicyUpdateRequest(BaseModel):
    limit_usd: float | None = Field(default=None, gt=0)
    warning_threshold: float | None = Field(default=None, gt=0, le=1)
    status: str | None = Field(default=None, min_length=1, max_length=32)
    model_allowlist: list[str] | None = Field(default=None, max_length=100)
    actor_id: str = Field(default="api", min_length=1, max_length=128)
    metadata: dict[str, Any] | None = None

    @field_validator("status", mode="before")
    @classmethod
    def _clean_optional_status(cls, value: Any) -> str | None:
        if value is None:
            return None
        return normalize_budget_policy_status(str(value or ""))

    @field_validator("status")
    @classmethod
    def _validate_status(cls, value: str | None) -> str | None:
        if value is not None and not is_budget_policy_status(value):
            raise ValueError("budget policy status must be active, paused, or archived")
        return value

    @field_validator("actor_id", mode="before")
    @classmethod
    def _clean_actor_id(cls, value: Any) -> str:
        return str(value or "api").strip() or "api"

    @field_validator("model_allowlist", mode="before")
    @classmethod
    def _clean_optional_model_allowlist(cls, value: Any) -> list[str] | None:
        if value is None:
            return None
        return clean_string_list(value)

    @model_validator(mode="after")
    def _require_change(self) -> "BudgetPolicyUpdateRequest":
        if (
            self.limit_usd is None
            and self.warning_threshold is None
            and self.status is None
            and self.model_allowlist is None
            and self.metadata is None
        ):
            raise ValueError("at least one budget policy field must be provided")
        return self


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("duplicate JSON key")
    return values


class BudgetHoldReconcileRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        json_schema_extra={
            "oneOf": [
                {
                    "properties": {"action": {"const": "charge"}, "cost_usd": {"type": "number"}},
                    "required": ["cost_usd"],
                },
                {
                    "properties": {
                        "action": {"const": "release"},
                        "cost_usd": False,
                        "input_tokens": False,
                        "output_tokens": False,
                    },
                },
            ],
        },
    )

    company_id: str = Field(min_length=1, max_length=48)
    action: Literal["charge", "release"]
    reason: str = Field(min_length=1)
    evidence_ref: str = Field(min_length=1)
    dispatcher_stopped: Literal[True]
    cost_usd: float | None = Field(default=None, ge=0)
    input_tokens: int = Field(default=0, ge=0, lt=2**31)
    output_tokens: int = Field(default=0, ge=0, lt=2**31)

    @field_validator("company_id", "reason", "evidence_ref")
    @classmethod
    def _validate_text(cls, value: str) -> str:
        if not value.strip() or "\x00" in value:
            raise ValueError("invalid reconciliation text")
        value.encode("utf-8")
        return value

    @field_validator("dispatcher_stopped", mode="before")
    @classmethod
    def _require_stopped_dispatcher(cls, value: object) -> Literal[True]:
        if value is not True:
            raise ValueError("dispatcher must be stopped")
        return True

    @field_validator("cost_usd", mode="before")
    @classmethod
    def _exact_cost(cls, value: object) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
            raise ValueError("cost must be a JSON number")
        amount = BudgetAmount.non_negative_usd(value)
        cost = amount.as_float()
        if BudgetAmount.non_negative_usd(cost) != amount:
            raise ValueError("cost must round-trip through the ledger")
        return cost

    @model_validator(mode="after")
    def _validate_usage(self) -> "BudgetHoldReconcileRequest":
        if self.action == "charge":
            if self.cost_usd is None:
                raise ValueError("charge requires a verified cost")
        elif self.model_fields_set & {"cost_usd", "input_tokens", "output_tokens"}:
            raise ValueError("release cannot include usage fields")
        return self


class BudgetHoldListResponse(BaseModel):
    items: list[BudgetHold]
    next_cursor: str | None


class BudgetHoldReceipt(BaseModel):
    attempt_id: str
    state: Literal["charged", "released"]
    usage_id: str | None


def create_budget_router(
    *,
    get_stores: StoresDependency,
    get_uow: UnitOfWorkDependency,
    resolve_company: CompanyResolver,
    publish_usage: Callable[[BudgetUsage, str], Awaitable[None]],
) -> APIRouter:
    router = APIRouter()

    @router.get("/budgets/holds")
    async def list_budget_holds(
        company_id: str | None = Query(
            default=None, min_length=1, max_length=48, pattern=r"^[^\x00]+$",
        ),
        cursor: str | None = Query(default=None, min_length=1, max_length=64, pattern=r"^[^\x00]+$"),
        limit: int = Query(default=50, ge=1, le=100),
        stores: ControlPlaneStores = Depends(get_stores),
        principal: OperatorPrincipal = Depends(require_operator),
    ) -> BudgetHoldListResponse:
        company = resolve_company(company_id)
        principal.require("control-plane:read", company)
        try:
            holds = await BudgetGuard(stores.budget_guard).list_open_holds(
                company_id=company, limit=limit, cursor=cursor,
            )
        except BudgetHoldCursorError as exc:
            raise_control_plane_api_error(status_code=400, detail=str(exc))
        return BudgetHoldListResponse(
            items=holds, next_cursor=holds[-1].attempt_id if len(holds) == limit else None,
        )

    @router.post(
        "/budgets/holds/{attempt_id}/reconcile",
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {"schema": BudgetHoldReconcileRequest.model_json_schema()},
                },
            },
        },
    )
    async def reconcile_budget_hold(
        request: Request,
        attempt_id: str,
        company_id: str | None = None,
        uow: ControlPlaneUnitOfWork = Depends(get_uow),
        principal: OperatorPrincipal = Depends(require_operator),
    ) -> BudgetHoldReceipt:
        actor_id = principal.actor_id
        if not actor_id or actor_id != actor_id.strip() or actor_id == "development:board":
            raise_control_plane_api_error(status_code=403, detail="budget_hold_operator_required")

        # Preserve exact amounts and keep private input out of automatic validation errors.
        try:
            raw = json.loads(
                await request.body(),
                parse_float=Decimal,
                object_pairs_hook=_reject_duplicate_json_keys,
            )
        except (ValueError, InvalidOperation):
            raw = None
        if not isinstance(raw, dict):
            raise_control_plane_api_error(
                status_code=422, detail="budget_hold_invalid_reconciliation",
            )
        body_company = raw.get("company_id")
        if isinstance(body_company, str) and body_company:
            principal.require("budget:write", body_company)
        if company_id is not None:
            query_companies = request.query_params.getlist("company_id")
            for selector in query_companies:
                principal.require("budget:write", selector)
            if any(selector != body_company for selector in query_companies):
                raise_control_plane_api_error(
                    status_code=422, detail="budget_hold_company_mismatch",
                )
        body: BudgetHoldReconcileRequest | None
        try:
            body = BudgetHoldReconcileRequest.model_validate(raw)
        except (ValueError, InvalidOperation):
            body = None
        if body is None:
            raise_control_plane_api_error(
                status_code=422, detail="budget_hold_invalid_reconciliation",
            )

        try:
            settlement = await BudgetGuard(uow.stores.budget_guard).settle(
                company_id=body.company_id,
                attempt_id=attempt_id,
                cost_usd=body.cost_usd,
                input_tokens=body.input_tokens,
                output_tokens=body.output_tokens,
                operator_id=actor_id,
                reason=body.reason,
                evidence_ref=body.evidence_ref,
                dispatcher_stopped=body.dispatcher_stopped,
            )
        except BudgetHoldNotFound:
            raise_control_plane_api_error(status_code=404, detail="budget_hold_not_found")
        except BudgetHoldConflict:
            raise_control_plane_api_error(status_code=409, detail="budget_hold_settlement_conflict")
        except ValueError:
            raise_control_plane_api_error(
                status_code=422, detail="budget_hold_invalid_reconciliation",
            )
        await uow.commit()
        if settlement.applied and settlement.usage is not None:
            await publish_usage(settlement.usage, settlement.hold.source_agent_id)
        return BudgetHoldReceipt.model_validate(settlement.hold, from_attributes=True)

    @router.get("/budgets/policies")
    async def list_budget_policies(
        company_id: str | None = None,
        scope: BudgetScope | None = None,
        scope_id: str | None = None,
        period: BudgetPeriod | None = None,
        status: str | None = None,
        limit: int = Query(default=100, ge=1, le=500),
        stores: ControlPlaneStores = Depends(get_stores),
    ):
        status = normalize_budget_policy_status(status) if status is not None else None
        if status is not None and not is_budget_policy_status(status):
            raise_control_plane_api_error(status_code=400, detail="invalid_budget_policy_status")
        store = stores.budgets
        rows = await list_budget_policies_from_store(
            store,
            company_id=resolve_company(company_id),
            scope=scope,
            scope_id=scope_id,
            period=period,
            status=status,
            limit=limit,
        )
        return {
            "budget_policies": [row_to_dict(row) for row in rows],
            "total": len(rows),
        }

    @router.post(
        "/budgets/policies",
        status_code=http_status.HTTP_201_CREATED,
    )
    async def create_budget_policy(
        body: BudgetPolicyCreateRequest,
        uow: ControlPlaneUnitOfWork = Depends(get_uow),
    ):
        stores = uow.stores
        store = stores.budgets
        company_id = resolve_company(body.company_id)
        try:
            row = await create_budget_policy_with_audit(
                store,
                BudgetPolicy(
                    company_id=company_id,
                    scope=body.scope,
                    scope_id=body.scope_id,
                    period=body.period,
                    limit_usd=body.limit_usd,
                    warning_threshold=body.warning_threshold,
                    status=body.status,
                    model_allowlist=body.model_allowlist,
                    metadata=body.metadata,
                ),
                created_by=body.created_by,
            )
        except ActiveBudgetPolicyConflictError:
            raise_control_plane_api_error(
                status_code=409,
                detail="active_budget_policy_exists",
            )
        except InvalidBudgetPolicyError:
            raise_control_plane_api_error(status_code=400, detail="invalid_budget_policy")
        await uow.commit()
        return row_to_dict(row)

    @router.get("/budgets/policies/{budget_id}")
    async def get_budget_policy(
        budget_id: str,
        company_id: str | None = None,
        stores: ControlPlaneStores = Depends(get_stores),
    ):
        store = stores.budgets
        try:
            row = await get_budget_policy_from_store(
                store,
                company_id=resolve_company(company_id),
                budget_id=budget_id,
            )
        except BudgetPolicyNotFoundError:
            raise_control_plane_api_error(status_code=404, detail="budget_policy_not_found")
        return row_to_dict(row)

    @router.patch("/budgets/policies/{budget_id}")
    async def update_budget_policy(
        budget_id: str,
        body: BudgetPolicyUpdateRequest,
        company_id: str | None = None,
        uow: ControlPlaneUnitOfWork = Depends(get_uow),
    ):
        stores = uow.stores
        store = stores.budgets
        resolved_company_id = resolve_company(company_id)
        update_values = body.model_dump(exclude_unset=True)
        update_values.pop("actor_id", None)
        try:
            row = await update_budget_policy_with_audit(
                store,
                company_id=resolved_company_id,
                budget_id=budget_id,
                limit_usd=body.limit_usd,
                warning_threshold=body.warning_threshold,
                status=body.status,
                model_allowlist=body.model_allowlist,
                metadata=body.metadata,
                actor_id=body.actor_id,
                changed_fields=list(update_values),
            )
        except BudgetPolicyNotFoundError:
            raise_control_plane_api_error(status_code=404, detail="budget_policy_not_found")
        except ActiveBudgetPolicyConflictError:
            raise_control_plane_api_error(
                status_code=409,
                detail="active_budget_policy_exists",
            )
        except InvalidBudgetPolicyTransitionError:
            raise_control_plane_api_error(
                status_code=400,
                detail="invalid_budget_policy_transition",
            )
        except InvalidBudgetPolicyError:
            raise_control_plane_api_error(status_code=400, detail="invalid_budget_policy")
        await uow.commit()
        return row_to_dict(row)

    @router.get("/budgets/usage")
    async def list_budget_usage(
        company_id: str | None = None,
        budget_id: str | None = None,
        run_id: str | None = None,
        trace_id: str | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        stores: ControlPlaneStores = Depends(get_stores),
    ):
        store = stores.budgets
        rows = await list_budget_usage_from_store(
            store,
            company_id=resolve_company(company_id),
            budget_id=budget_id,
            run_id=run_id,
            trace_id=trace_id,
            limit=limit,
        )
        return {"usage": [row_to_dict(row) for row in rows]}

    return router
