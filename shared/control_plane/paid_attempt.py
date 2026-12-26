"""Own the Control Plane transactions for one wrapper invocation."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import TYPE_CHECKING
from uuid import uuid4

from shared.config import settings
from shared.core.identifiers import CompanyId
from shared.utils.logger import get_logger

from .budget_guard import BudgetExceededError, BudgetGuard
from .context import get_current_run_context, native_paid_attempt_active
from .domain.budget_hold import BudgetHold, budget_hold_amount, validate_budget_hold_token_count
from .models import BudgetPeriod, BudgetScope
from .unit_of_work import ControlPlaneUnitOfWork

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    SessionProvider = Callable[[], AbstractAsyncContextManager[AsyncSession]]

logger = get_logger("control_plane.paid_attempt")
_COMMAND_TIMEOUT = 5.0
_PUBLISH_TIMEOUT = 2.0


def _valid_identifier(value: str | None, limit: int) -> bool:
    return value is None or (
        isinstance(value, str)
        and 0 < len(value) <= limit
        and value == value.strip()
        and "\x00" not in value
    )


class PaidAttempt:
    """Reserve each dispatch and record its known charge."""

    def __init__(
        self,
        *,
        company_id: str | None,
        source_agent_id: str,
        run_id: str | None,
        trace_id: str | None,
        scope: str,
        scope_id: str | None,
        period: str,
        enforced: bool,
        goal_id: str | None = None,
        work_item_id: str | None = None,
        session_provider: SessionProvider | None = None,
    ) -> None:
        current = get_current_run_context()
        current_run = current.run_id if current else None
        current_goal = current.goal_id if current else None
        current_work_item = current.work_item_id if current else None
        self.company_id = company_id if company_id is not None else (
            current.company_id if current else settings.control_plane_company_id
        )
        self.run_id = run_id if run_id is not None else current_run
        self.trace_id = trace_id if trace_id is not None else (current.trace_id if current else None)
        self.source_agent_id = source_agent_id
        self._scope = scope
        self._period = period
        bound_scope_id = {
            BudgetScope.AGENT.value: source_agent_id,
            BudgetScope.GOAL.value: goal_id if goal_id is not None else current_goal,
            BudgetScope.WORK_ITEM.value: work_item_id if work_item_id is not None else current_work_item,
        }.get(scope)
        self._scope_id = scope_id if scope_id is not None else bound_scope_id
        self._enforced = enforced
        self._admitted = not enforced
        self._hold: BudgetHold | None = None
        self._borrowed = not enforced and session_provider is not None
        self._session_provider: SessionProvider | None = None

        context_conflict = current is not None and (
            current.agent_id != source_agent_id
            or any(
                supplied is not None and bound is not None and supplied != bound
                for supplied, bound in (
                    (company_id, current.company_id),
                    (run_id, current_run),
                    (goal_id, current_goal),
                    (work_item_id, current_work_item),
                )
            )
        )
        identifiers_valid = all(
            _valid_identifier(value, limit)
            for value, limit in (
                (self.company_id, 48),
                (source_agent_id, 64),
                (self.run_id, 48),
                (self.trace_id, 96),
                (goal_id, 48),
                (work_item_id, 48),
            )
        )
        if enforced and native_paid_attempt_active.get():
            raise PermissionError("budget_native_nested_attempt")
        if context_conflict or not identifiers_valid or not self.company_id or not source_agent_id:
            if enforced:
                raise BudgetExceededError("budget_context_invalid")
            return
        if enforced and scope_id is not None and bound_scope_id not in (None, scope_id):
            raise BudgetExceededError("invalid_budget_scope")
        if not enforced and self.run_id is None:
            return

        if self._borrowed:
            self._session_provider = session_provider
        else:
            try:
                from .database import control_plane_db_manager

                primary = control_plane_db_manager.async_session
            except Exception as exc:
                logger.warning("budget_session_factory_unavailable", error_type=type(exc).__name__)
                if enforced:
                    raise PermissionError("budget_admission_unavailable") from None
                return
            if session_provider is not None and session_provider is not primary:
                raise PermissionError("budget_session_provider_invalid")
            self._session_provider = primary

    @asynccontextmanager
    async def _command(self, provider: SessionProvider) -> AsyncIterator[ControlPlaneUnitOfWork]:
        async with asyncio.timeout(_COMMAND_TIMEOUT), provider() as session:
            if not self._borrowed and session.get_bind().dialect.name == "postgresql":
                await session.connection(execution_options={"isolation_level": "READ COMMITTED"})
            uow = ControlPlaneUnitOfWork(session)
            with session.no_autoflush:
                yield uow
            if not self._borrowed:
                await uow.commit()

    async def reserve(
        self,
        *,
        model: str,
        estimated_cost_usd: float,
        required_budget_id: str | None = None,
        validate_route: Callable[[str], None] | None = None,
    ) -> BudgetHold | None:
        if not self._enforced:
            return None

        self._admitted = False
        self._hold = None
        provider = self._session_provider
        if provider is None:
            raise PermissionError("budget_admission_unavailable")
        try:
            scope = BudgetScope(self._scope)
            period = BudgetPeriod(self._period)
        except ValueError:
            raise BudgetExceededError("invalid_budget_scope_or_period") from None
        route_refusal = None
        try:
            async with self._command(provider) as uow:
                hold = await BudgetGuard(uow.stores.budget_guard).reserve(
                    attempt_id=uuid4().hex,
                    company_id=self.company_id,
                    source_agent_id=self.source_agent_id,
                    scope=scope,
                    period=period,
                    scope_id=self._scope_id,
                    estimated_cost_usd=estimated_cost_usd,
                    model=model,
                    run_id=self.run_id,
                    trace_id=self.trace_id,
                    required_budget_id=required_budget_id,
                )
                if hold is not None and validate_route is not None:
                    try:
                        validate_route(model)
                    except PermissionError as exc:
                        route_refusal = exc
                        raise
        except BudgetExceededError:
            raise
        except Exception as exc:
            if exc is route_refusal:
                raise
            logger.warning("budget_admission_failed", error_type=type(exc).__name__)
            raise PermissionError("budget_admission_unavailable") from None
        self._hold = hold
        self._admitted = True
        return hold

    async def record(
        self,
        *,
        hold: BudgetHold | None,
        cost_usd: float,
        input_tokens: int = 0,
        output_tokens: int = 0,
        publish: Callable[..., Awaitable[object]],
    ) -> None:
        provider = self._session_provider
        if not self._admitted or provider is None or hold is not self._hold:
            return

        try:
            if hold is None:
                await self._record_run_usage(provider, cost_usd, input_tokens, output_tokens)
                return

            async with self._command(provider) as uow:
                settlement = await BudgetGuard(uow.stores.budget_guard).settle(
                    company_id=hold.company_id,
                    attempt_id=hold.attempt_id,
                    cost_usd=cost_usd,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cost_is_estimate=True,
                )
        except Exception as exc:
            logger.warning("budget_usage_record_failed", error_type=type(exc).__name__)
            return

        usage = settlement.usage
        receipt = settlement.hold
        if settlement.applied and usage is not None:
            try:
                async with asyncio.timeout(_PUBLISH_TIMEOUT):
                    await publish(
                        company_id=receipt.company_id,
                        usage_id=usage.usage_id,
                        budget_id=receipt.budget_id,
                        cost_usd=usage.cost_usd,
                        model=receipt.model,
                        source_agent_id=receipt.source_agent_id,
                        input_tokens=usage.input_tokens,
                        output_tokens=usage.output_tokens,
                        run_id=receipt.run_id,
                        trace_id=receipt.trace_id,
                    )
            except Exception as exc:
                logger.warning("budget_usage_publish_failed", error_type=type(exc).__name__)

    async def _record_run_usage(
        self,
        provider: SessionProvider,
        cost_usd: float,
        input_tokens: int,
        output_tokens: int,
    ) -> None:
        run_id = self.run_id
        if run_id is None:
            return
        amount = budget_hold_amount(cost_usd).as_float()
        validate_budget_hold_token_count(input_tokens)
        validate_budget_hold_token_count(output_tokens)
        company = CompanyId(self.company_id)

        async with self._command(provider) as uow:
            store = uow.stores.budget_guard
            if await store.lock_company(company) and await store.get_budget_hold_run(
                company, self.source_agent_id, run_id
            ):
                await store.add_agent_run_usage(
                    run_id, cost_usd=amount, input_tokens=input_tokens, output_tokens=output_tokens
                )
