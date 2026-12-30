"""PostgreSQL dispatch ledger. Locks are released before calling an executor."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from typing import Any
from uuid import uuid4

from sqlalchemy import and_, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.expression import ScalarSelect

from shared.core.identifiers import CompanyId, WorkItemId
from shared.schemas.event import EventTypes

from .adapter_registry import DEFAULT_ADAPTER_REGISTRY
from .approval_store import SqlAlchemyControlPlaneApprovalStore
from .audit_event_store import SqlAlchemyControlPlaneAuditEventStore
from .budget_store import (
    accumulate_budget_groups,
    accumulate_execution_reservations,
    budget_charge_groups,
    build_budget_usage_row,
    open_call_hold_groups,
)
from .domain.agent_wakeup_adapter import (
    DEFAULT_AGENT_WAKEUP_ACTION,
    HEARTBEAT_REVIEW_VERSION,
    SCHEDULED_HEARTBEAT,
    AgentWakeupAdapterConfig,
    canonical_heartbeat_slot,
    legacy_heartbeat_key,
    requires_heartbeat_review_confirmation,
    scheduled_http_wakeup_review_hash,
)
from .domain.approval_request import WORK_ITEM_EXECUTION_REVIEW, reviewed_execution_work_owner
from .domain.audit_retention import audit_detail_for_storage
from .domain.budget_amount import BUDGET_AMOUNT_CONTEXT
from .domain.execution_policy import (
    MANUAL_WAKEUP,
    ExecutionDenied,
    authorize_adapter,
    execution_identifier,
    intent_hash,
    period_start,
)
from .domain.work_item import WORK_ITEM_CLOSE_STATUSES
from .domain.work_item import WorkItem as WorkItemAggregate
from .domain_event_audit import DomainEventAuditContext, append_control_plane_domain_event_audits
from .domain_records import agent_role_record, work_item_record
from .execution_control_use_cases import validate_execution_control
from .execution_models import ExecutionLeaseTable, ExecutionReservationTable
from .execution_ports import ExecutionTicket
from .models import (
    ApprovalCategory,
    ApprovalRequest,
    ApprovalStatus,
    AuditEvent,
    BudgetUsage,
    WorkItemStatus,
)
from .tables import (
    AgentRoleTable,
    AgentRunTable,
    ApprovalRequestTable,
    AuditEventTable,
    BudgetPolicyTable,
    BudgetUsageTable,
    CompanyContextTable,
    WorkItemTable,
)
from .work_item_store import SqlAlchemyControlPlaneWorkItemStore


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _known_adapter_type(value: object) -> str:
    if isinstance(value, str) and DEFAULT_ADAPTER_REGISTRY.is_registered(value):
        return value
    return "unknown"


def _bound_intent(
    digest: str, key: str, actor_id: str, *, scheduled_heartbeat: bool
) -> str:
    value = f"{digest}:{key}:{actor_id}"
    if scheduled_heartbeat:
        value = f"{SCHEDULED_HEARTBEAT}:{value}"
    return hashlib.sha256(value.encode()).hexdigest()


def _heartbeat_run_input(
    lease: ExecutionLeaseTable, run: AgentRunTable | None, agent_id: str
) -> dict[str, Any] | None:
    if (
        run is None
        or run.company_id != lease.company_id
        or run.run_id != lease.run_id
        or lease.resource_id != f"agent:{agent_id}"
        or run.agent_id != agent_id
        or run.work_item_id is not None
        or run.goal_id is not None
    ):
        return None
    event = run.input_event
    if not isinstance(event, dict) or event.get("event_type") != EventTypes.AGENT_WAKEUP_REQUESTED:
        return None
    payload = event.get("payload")
    if (
        not isinstance(payload, dict)
        or payload.get("trigger") != SCHEDULED_HEARTBEAT
        or not isinstance(event.get("source_agent"), str)
        or payload.get("actor_id") != event.get("source_agent")
        or payload.get("company_id") != run.company_id
        or payload.get("agent_id") != run.agent_id
        or payload.get("run_id") != run.run_id
    ):
        return None
    slot = canonical_heartbeat_slot(agent_id, payload.get("input"))
    if slot is None:
        return None
    key, canonical_payload = slot
    if lease.execution_id in {
        execution_identifier(run.company_id, key, namespace=SCHEDULED_HEARTBEAT),
        execution_identifier(run.company_id, legacy_heartbeat_key(agent_id, canonical_payload)),
    }:
        return canonical_payload
    return None


class SqlAlchemyExecutionGovernanceStore:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_unresolved(
        self, *, company_id: str, cursor: str | None, limit: int
    ) -> tuple[list[dict[str, Any]], str | None]:
        lease = ExecutionLeaseTable
        run = AgentRunTable
        captured_at = datetime.now(UTC)
        query = (
            select(
                lease.run_id,
                lease.resource_id,
                run.agent_id,
                lease.state,
                lease.created_at,
                lease.expires_at,
                (lease.expires_at <= captured_at).label("expired"),
            )
            .select_from(lease)
            .outerjoin(run, and_(run.company_id == lease.company_id, run.run_id == lease.run_id))
            .where(lease.company_id == company_id, lease.unresolved_at(captured_at))
        )
        if cursor is not None:
            created_at = await self._session.scalar(
                select(lease.created_at).where(lease.company_id == company_id, lease.run_id == cursor)
            )
            if created_at is None:
                raise ExecutionDenied("execution_cursor_invalid", status_code=400)
            query = query.where(tuple_(lease.created_at, lease.run_id) > (created_at, cursor))

        result = await self._session.execute(
            query.order_by(lease.created_at, lease.run_id).limit(limit + 1)
        )
        rows = result.mappings().all()
        items: list[dict[str, Any]] = [
            dict(row, created_at=_utc(row["created_at"]), expires_at=_utc(row["expires_at"]))
            for row in rows[:limit]
        ]
        return items, items[-1]["run_id"] if len(rows) > limit else None

    async def checkpoint(self) -> None:
        await self._session.commit()

    async def rollback(self) -> None:
        await self._session.rollback()

    async def _lock_company(self, company_id: str | ScalarSelect[str]) -> bool:
        # Lock the company before leases and budgets while allowing foreign-key checks.
        locked_id = await self._session.scalar(
            select(CompanyContextTable.company_id)
            .where(CompanyContextTable.company_id == company_id)
            .with_for_update(key_share=True)
        )
        return locked_id is not None

    async def claim(
        self,
        agent: Any,
        *,
        run_id: str,
        payload: dict[str, Any],
        work_item_id: str | None,
        goal_id: str | None,
        actor_id: str,
        idempotency_key: str,
        lease_duration: timedelta = timedelta(seconds=1000),
        namespace: str = "",
        scheduled_heartbeat: bool = False,
        work_owner: tuple[str | None, str | None] | None = None,
        require_open_work_item: bool = False,
    ) -> ExecutionTicket:
        try:
            return await self._claim(
                agent,
                run_id=run_id,
                payload=payload,
                work_item_id=work_item_id,
                goal_id=goal_id,
                actor_id=actor_id,
                idempotency_key=idempotency_key,
                lease_duration=lease_duration,
                namespace=namespace,
                scheduled_heartbeat=scheduled_heartbeat,
                work_owner=work_owner,
                require_open_work_item=require_open_work_item,
            )
        except ExecutionDenied as exc:
            if exc.reason in {"execution_approval_owned_by_another_actor", "heartbeat_occurrence_closed"}:
                await self.checkpoint()
            elif await self._session.get(CompanyContextTable, agent.company_id) is not None:
                resource = f"work:{work_item_id}" if work_item_id else f"agent:{agent.agent_id}"
                await self._audit(
                    agent.company_id,
                    resource,
                    "execution.denied",
                    actor_id,
                    {"reason": exc.reason, "external_dispatch": False},
                )
                await self.checkpoint()
            raise

    async def _claim(
        self,
        agent: Any,
        *,
        run_id: str,
        payload: dict[str, Any],
        work_item_id: str | None,
        goal_id: str | None,
        actor_id: str,
        idempotency_key: str,
        lease_duration: timedelta = timedelta(seconds=1000),
        namespace: str = "",
        scheduled_heartbeat: bool = False,
        work_owner: tuple[str | None, str | None] | None = None,
        require_open_work_item: bool,
    ) -> ExecutionTicket:
        if not await self._lock_company(agent.company_id):
            raise ExecutionDenied("company_not_found", 404)
        if require_open_work_item and not work_item_id:
            raise ExecutionDenied("work_item_not_found", 404)
        row = await self._session.scalar(
            select(AgentRoleTable)
            .where(
                AgentRoleTable.company_id == agent.company_id,
                AgentRoleTable.agent_id == agent.agent_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if row is None:
            raise ExecutionDenied("agent_not_found", 404)
        now = datetime.now(UTC)
        current = agent_role_record(row)
        ceiling = authorize_adapter(current)
        manual_wakeup = namespace == MANUAL_WAKEUP
        intent_payload = payload
        if manual_wakeup:
            work_owner = None
            intent_payload = {
                "execution_namespace": namespace,
                "execution_key": idempotency_key,
                "actor_id": actor_id,
                "goal_id": goal_id,
                "input": payload,
            }
        digest = intent_hash(current, intent_payload, work_item_id)
        if digest != intent_hash(agent, intent_payload, work_item_id):
            raise ExecutionDenied("execution_configuration_changed")
        heartbeat_review = None
        http_wakeup_ceiling = None
        if scheduled_heartbeat:
            config = AgentWakeupAdapterConfig.from_agent_role(current)
            if not config.heartbeat_enabled():
                raise ExecutionDenied("heartbeat_disabled")
            if (
                namespace or work_item_id is not None or goal_id is not None
                or canonical_heartbeat_slot(agent.agent_id, payload) != (idempotency_key, payload)
                or payload["heartbeat_interval_seconds"] != config.heartbeat_interval_seconds()
            ):
                raise ExecutionDenied("invalid_heartbeat_intent", 400)
            namespace = SCHEDULED_HEARTBEAT
            if (
                config.adapter_type == "http"
                and config.action() == DEFAULT_AGENT_WAKEUP_ACTION
                and current.escalation_policy.get("approval_required") is True
            ):
                http_wakeup_ceiling = f"{ceiling.copy_abs():.6f}"
            if row.heartbeat_approval_id:
                heartbeat_review = await self._heartbeat_review(
                    row, current, actor_id=actor_id, candidate_key=idempotency_key,
                    http_wakeup_ceiling=http_wakeup_ceiling,
                )
                if heartbeat_review is not None:
                    _, idempotency_key, payload = heartbeat_review
                    digest = intent_hash(current, payload, None)

        if not manual_wakeup:
            digest = _bound_intent(
                digest, idempotency_key, actor_id, scheduled_heartbeat=scheduled_heartbeat
            )
        execution_id = execution_identifier(agent.company_id, idempotency_key, namespace=namespace)
        existing = await self._session.get(
            ExecutionLeaseTable, execution_id, with_for_update=True, populate_existing=True
        )
        if existing is None and scheduled_heartbeat:
            # The historical quotient also aliases other intervals and manual keys.
            legacy_key = legacy_heartbeat_key(agent.agent_id, payload)
            legacy_id = execution_identifier(agent.company_id, legacy_key)
            legacy = await self._session.get(
                ExecutionLeaseTable, legacy_id, with_for_update=True, populate_existing=True
            )
            if legacy is not None:
                run = await self._session.get(AgentRunTable, legacy.run_id, populate_existing=True)
                if _heartbeat_run_input(legacy, run, agent.agent_id) == payload:
                    existing = legacy
                    digest = _bound_intent(
                        intent_hash(current, payload, None),
                        legacy_key,
                        actor_id,
                        scheduled_heartbeat=False,
                    )
        if existing:
            if existing.intent_hash != digest:
                raise ExecutionDenied("idempotency_key_conflict")
            if existing.state in {"succeeded", "failed"}:
                return ExecutionTicket(
                    existing.execution_id, existing.run_id, existing.owner_id, ceiling, True
                )
            await self._deny_lease(
                existing, current.agent_id, now, scheduled_heartbeat=scheduled_heartbeat
            )
        approval_namespace = ApprovalRequestTable.metadata_json["execution_namespace"].as_string()
        manual_reviews = []
        if manual_wakeup:
            # A live review reserves the key before any lease exists.
            reviews = await self._session.scalars(
                select(ApprovalRequestTable)
                .where(
                    ApprovalRequestTable.company_id == agent.company_id,
                    approval_namespace == MANUAL_WAKEUP,
                    ApprovalRequestTable.metadata_json["execution_key"].as_string() == idempotency_key,
                    ApprovalRequestTable.status.in_(["pending", "approved"]),
                    ApprovalRequestTable.expires_at > now,
                )
                .execution_options(populate_existing=True)
            )
            manual_reviews = [
                review for review in reviews if not review.metadata_json.get("consumed_execution_id")
            ]
            if any(review.metadata_json.get("execution_intent_hash") != digest for review in manual_reviews):
                raise ExecutionDenied("idempotency_key_conflict")
        resource = f"work:{work_item_id}" if work_item_id else f"agent:{agent.agent_id}"
        active = await self._session.scalar(
            select(ExecutionLeaseTable)
            .where(
                ExecutionLeaseTable.company_id == agent.company_id,
                ExecutionLeaseTable.resource_id == resource,
                ExecutionLeaseTable.state.in_(["running", "recovery_required"]),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if active:
            await self._deny_lease(
                active, current.agent_id, now, scheduled_heartbeat=scheduled_heartbeat
            )
        if payload.get("trigger") == "heartbeat":
            latest = await self._session.scalar(
                select(AgentRunTable)
                .where(
                    AgentRunTable.company_id == agent.company_id,
                    AgentRunTable.agent_id == agent.agent_id,
                )
                .order_by(AgentRunTable.started_at.desc(), AgentRunTable.run_id.desc())
                .limit(1)
            )
            interval = AgentWakeupAdapterConfig.from_agent_role(
                current
            ).heartbeat_interval_seconds()
            if (
                latest
                and (now - _utc(latest.completed_at or latest.started_at)).total_seconds()
                < interval
            ):
                raise ExecutionDenied("heartbeat_interval_not_elapsed")
        work = (
            await self._session.get(WorkItemTable, work_item_id, populate_existing=True)
            if work_item_id
            else None
        )
        if work_item_id and (work is None or work.company_id != agent.company_id):
            raise ExecutionDenied("work_item_not_found", 404)
        if work and work.status in WORK_ITEM_CLOSE_STATUSES and (
            require_open_work_item or work.status != WorkItemStatus.FAILED
        ):
            raise ExecutionDenied("work_item_closed")
        if work and (work.metadata_json or {}).get("native_delivery_run_id"):
            raise ExecutionDenied("work_item_bound_to_native_delivery")
        if work and work.dependencies:
            dependency_ids = [WorkItemId(dependency_id) for dependency_id in work.dependencies]
            work_items = SqlAlchemyControlPlaneWorkItemStore(self._session)
            statuses = await work_items.get_work_item_statuses(
                CompanyId(work.company_id), dependency_ids
            )
            if any(
                statuses.get(dependency_id) != WorkItemStatus.COMPLETED
                for dependency_id in dependency_ids
            ):
                raise ExecutionDenied("work_item_dependency_not_accepted", 403)
        if work and work.goal_id is not None and goal_id is not None and goal_id != work.goal_id:
            raise ExecutionDenied("link_mismatch", 400)
        # Approval binds the reviewed configuration and concrete input, not a label.
        requires_approval = (
            bool(work and work.approval_required)
            or current.escalation_policy.get("approval_required") is True
        )
        approved = None
        if requires_approval:
            if scheduled_heartbeat:
                # Only the role's current scheduler review can authorize this slot.
                review = heartbeat_review[0] if heartbeat_review else None
                approved = review if review is not None and review.status == "approved" else None
                needs_review = review is None
            else:
                if manual_wakeup:
                    current_owner = (
                        (work.owner_agent_id, work.owner_user_id) if work is not None else None
                    )
                    valid = [
                        review for review in manual_reviews
                        if review.source_agent_id == agent.agent_id
                        and review.work_item_id == work_item_id
                        and review.goal_id == goal_id
                        and reviewed_execution_work_owner(review.metadata_json) == current_owner
                    ]
                else:
                    approvals = await self._session.scalars(
                        select(ApprovalRequestTable).where(
                            ApprovalRequestTable.company_id == agent.company_id,
                            ApprovalRequestTable.source_agent_id == agent.agent_id,
                            ApprovalRequestTable.metadata_json["execution_intent_hash"].as_string()
                            == digest,
                            approval_namespace.is_distinct_from(MANUAL_WAKEUP),
                        )
                    )
                    valid = [a for a in approvals if a.expires_at and _utc(a.expires_at) > now]
                approved = next(
                    (
                        a
                        for a in valid
                        if a.status == "approved"
                        and not (a.metadata_json or {}).get("consumed_execution_id")
                    ),
                    None,
                )
                needs_review = not any(a.status == "pending" for a in valid)
            if approved is None:
                if needs_review:
                    approvals_store = SqlAlchemyControlPlaneApprovalStore(self._session)
                    metadata: dict[str, Any] = {
                        "execution_intent_hash": digest,
                        "execution_key": idempotency_key,
                        "reviewed_parameters": audit_detail_for_storage(payload),
                        "reviewed_adapter_type": current.adapter_type,
                        "cost_ceiling_usd": str(ceiling),
                    }
                    if work is not None:
                        owner_agent_id, owner_user_id = (
                            work_owner
                            if work_owner is not None
                            else (work.owner_agent_id, work.owner_user_id)
                        )
                        owner = {
                            "owner_agent_id": owner_agent_id,
                            "owner_user_id": owner_user_id,
                        }
                        metadata["execution_work_owner"] = audit_detail_for_storage(owner)
                        if manual_wakeup and metadata["execution_work_owner"] != owner:
                            raise ExecutionDenied("work_item_owner_unreviewable")
                        if work_owner is not None and metadata["execution_work_owner"] == owner:
                            metadata["execution_namespace"] = WORK_ITEM_EXECUTION_REVIEW
                    if manual_wakeup:
                        metadata["execution_namespace"] = MANUAL_WAKEUP
                    if scheduled_heartbeat:
                        metadata["execution_namespace"] = SCHEDULED_HEARTBEAT
                        if http_wakeup_ceiling is not None:
                            metadata.update(
                                heartbeat_review_version=HEARTBEAT_REVIEW_VERSION,
                                reviewed_action=DEFAULT_AGENT_WAKEUP_ACTION,
                                cost_ceiling_usd=http_wakeup_ceiling,
                            )
                        elif current.adapter_type == "http":
                            metadata["heartbeat_custom_action"] = True
                    requested = await approvals_store.request_approval(
                        ApprovalRequest(
                            company_id=agent.company_id,
                            category=ApprovalCategory.TECHNICAL,
                            requested_by=actor_id,
                            source_agent_id=agent.agent_id,
                            proposed_action=f"Execute {resource} using {agent.adapter_type}",
                            reason="Review the bound dispatch intent before any executor call.",
                            risk="The executor can produce external effects and incur the declared cost ceiling.",
                            rollback_note="Pause the role; uncertain external effects require reconciliation.",
                            affected_resources=[resource],
                            work_item_id=work_item_id,
                            goal_id=goal_id,
                            expires_at=now + timedelta(hours=24),
                            metadata=metadata,
                        )
                    )
                    if scheduled_heartbeat:
                        row.heartbeat_approval_id = requested.approval_id
                if work and (needs_review or not manual_wakeup):
                    await self._transition_work(work, "awaiting_approval", actor_id)
                await self._audit(
                    agent.company_id,
                    resource,
                    "execution.approval_required",
                    actor_id,
                    {"intent_hash": digest},
                )
                await self.checkpoint()
                raise ExecutionDenied("execution_approval_required", 403)
        if (
            work_owner is not None
            and work is not None
            and work_owner != (work.owner_agent_id, work.owner_user_id)
        ):
            raise ExecutionDenied("work_item_owner_changed")
        lease = ExecutionLeaseTable(
            execution_id=execution_id,
            company_id=agent.company_id,
            resource_id=resource,
            intent_hash=digest,
            run_id=run_id,
            owner_id=uuid4().hex,
            state="running",
            expires_at=now + lease_duration,
            created_at=now,
        )
        selected = list(
            await self._session.scalars(
                select(BudgetPolicyTable)
                .where(
                    BudgetPolicyTable.company_id == agent.company_id,
                    BudgetPolicyTable.status == "active",
                    or_(
                        BudgetPolicyTable.scope == "company",
                        and_(
                            BudgetPolicyTable.scope == "agent",
                            BudgetPolicyTable.scope_id == agent.agent_id,
                        ),
                        and_(
                            BudgetPolicyTable.scope == "work_item",
                            BudgetPolicyTable.scope_id == work_item_id,
                        ),
                        and_(
                            BudgetPolicyTable.scope == "goal",
                            BudgetPolicyTable.scope_id == goal_id,
                        ),
                        BudgetPolicyTable.budget_id == current.budget_policy_id,
                    ),
                )
                .order_by(BudgetPolicyTable.budget_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        if ceiling > 0 and not selected:
            raise ExecutionDenied("execution_budget_required", 403)
        if current.budget_policy_id and not any(
            p.budget_id == current.budget_policy_id for p in selected
        ):
            raise ExecutionDenied("execution_budget_inactive", 403)
        if selected:
            model = str(
                current.adapter_config.get("model")
                or current.adapter_config.get("target_model")
                or ""
            )
            await self._check_budget_amounts(selected, model, now, ceiling)
        self._session.add(lease)
        if approved is not None:
            approved.metadata_json = {
                **approved.metadata_json,
                "consumed_execution_id": execution_id,
            }
            approved.run_id = run_id
        if scheduled_heartbeat:
            row.heartbeat_approval_id = None
        await self._session.flush()
        self._session.add_all(
            ExecutionReservationTable(
                execution_id=execution_id,
                budget_id=policy.budget_id,
                amount_usd=ceiling,
                state="reserved",
                created_at=now,
            )
            for policy in selected
        )
        if work:
            await self._transition_work(work, "running", actor_id)
            metadata = dict(work.metadata_json or {})
            metadata.pop("acceptance_id", None)
            metadata.pop("accepted_artifact_id", None)
            work.metadata_json = metadata
        await self._audit(
            agent.company_id,
            resource,
            "execution.claimed",
            actor_id,
            {"execution_id": execution_id, "intent_hash": digest, "ceiling_usd": str(ceiling)},
        )
        return ExecutionTicket(
            execution_id, run_id, lease.owner_id, ceiling,
            heartbeat_payload=payload if scheduled_heartbeat else None,
        )

    async def _check_budget_amounts(
        self, policies: list[BudgetPolicyTable], model: str, now: datetime, ceiling: Decimal
    ) -> None:
        with localcontext(BUDGET_AMOUNT_CONTEXT):
            for offset in range(0, len(policies), 512):
                eligible: list[BudgetPolicyTable] = []
                windows: dict[datetime, list[str]] = {}
                denial = None
                for policy in policies[offset : offset + 512]:
                    try:
                        if policy.model_allowlist and model not in policy.model_allowlist:
                            raise ExecutionDenied("execution_model_not_allowed", 403)
                        start = period_start(policy.period, now)
                    except ExecutionDenied as exc:
                        # Earlier policies still take precedence over this denial.
                        denial = exc
                        break
                    windows.setdefault(start, []).append(policy.budget_id)
                    eligible.append(policy)

                totals = await self._budget_totals(eligible, windows) if eligible else {}
                for policy in eligible:
                    total = totals[policy.budget_id]
                    limit = Decimal(str(policy.limit_usd))
                    if total is None or not limit.is_finite() or total + ceiling > limit:
                        raise ExecutionDenied("execution_budget_exceeded", 403)
                if denial is not None:
                    raise denial

    async def _budget_totals(
        self, policies: list[BudgetPolicyTable], windows: dict[datetime, list[str]]
    ) -> dict[str, Decimal | None]:
        usage = BudgetUsageTable
        totals: dict[str, Decimal | None] = dict.fromkeys(
            (policy.budget_id for policy in policies), Decimal(0)
        )
        charges = budget_charge_groups(
            or_(
                *(
                    and_(usage.budget_id.in_(ids), usage.created_at >= start)
                    for start, ids in windows.items()
                )
            )
        )
        await accumulate_budget_groups(self._session, charges.union_all(open_call_hold_groups(totals)), totals)
        await accumulate_execution_reservations(self._session, totals)
        return totals

    async def _heartbeat_review(
        self,
        row: AgentRoleTable,
        agent: Any,
        *,
        actor_id: str,
        candidate_key: str,
        http_wakeup_ceiling: str | None,
    ) -> tuple[ApprovalRequestTable, str, dict[str, Any]] | None:
        approvals = SqlAlchemyControlPlaneApprovalStore(self._session)
        slot = await approvals.lock_heartbeat_review(row)
        if slot is None:
            return None
        review, key, payload = slot
        now = datetime.now(UTC)
        if await approvals.heartbeat_review_closed(review, now=now):
            if key == candidate_key:
                raise ExecutionDenied("heartbeat_occurrence_closed")
            return None
        if review.status not in {"pending", "approved"}:
            return None
        metadata = review.metadata_json
        needs_confirmation = (
            http_wakeup_ceiling is not None or requires_heartbeat_review_confirmation(metadata)
        )
        if review.expires_at is None and not needs_confirmation:
            return None
        digest = _bound_intent(
            intent_hash(agent, payload, None), key, review.requested_by, scheduled_heartbeat=True
        )
        matches_intent = digest == metadata.get("execution_intent_hash")
        if review.requested_by != actor_id and (
            matches_intent or needs_confirmation or agent.adapter_type == "http"
        ):
            raise ExecutionDenied("execution_approval_owned_by_another_actor", 403)
        custom_action = agent.adapter_type == "http" and http_wakeup_ceiling is None
        marked_custom = (
            metadata.get("reviewed_adapter_type") == "http"
            and metadata.get("heartbeat_custom_action") is True
        )
        if not matches_intent or marked_custom != custom_action or (
            needs_confirmation
            and (
                http_wakeup_ceiling is None
                or review.expires_at is None
                or scheduled_http_wakeup_review_hash(agent.agent_id, metadata) != digest
                or metadata.get("cost_ceiling_usd") != http_wakeup_ceiling
                or "consumed_execution_id" in metadata
                or (
                    metadata.get("reviewed_intent_hash") != digest
                    if review.status == "approved"
                    else "reviewed_intent_hash" in metadata
                )
            )
        ):
            await approvals.close_pending_heartbeat_review(review, ApprovalStatus.CANCELLED, now=now)
            row.heartbeat_approval_id = None
            return None
        return slot

    async def _deny_lease(
        self, lease: ExecutionLeaseTable, agent_id: str, now: datetime, *, scheduled_heartbeat: bool
    ) -> None:
        run_id = None
        if scheduled_heartbeat:
            run = await self._session.get(AgentRunTable, lease.run_id, populate_existing=True)
            if _heartbeat_run_input(lease, run, agent_id) is None:
                raise ExecutionDenied("execution_in_progress")
            run_id = lease.run_id
        await self._mark_abandoned(lease, now)
        raise ExecutionDenied(
            "execution_recovery_required" if lease.state == "recovery_required" else "execution_in_progress",
            run_id=run_id,
        )

    async def heartbeat_recovery_required(
        self, *, company_id: str, agent_id: str, run_id: str
    ) -> bool:
        now = datetime.now(UTC)
        if not await self._lock_company(company_id):
            return False
        result = await self._session.execute(
            select(ExecutionLeaseTable, AgentRunTable)
            .join(AgentRunTable, AgentRunTable.run_id == ExecutionLeaseTable.run_id)
            .where(
                ExecutionLeaseTable.run_id == run_id,
                ExecutionLeaseTable.company_id == company_id,
                ExecutionLeaseTable.resource_id == f"agent:{agent_id}",
                AgentRunTable.company_id == company_id,
                AgentRunTable.agent_id == agent_id,
                AgentRunTable.status == "running",
                AgentRunTable.work_item_id.is_(None),
                AgentRunTable.goal_id.is_(None),
                AgentRunTable.input_event["payload"]["trigger"].as_string() == SCHEDULED_HEARTBEAT,
                ExecutionLeaseTable.unresolved_at(now),
            )
            .with_for_update(of=ExecutionLeaseTable)
            .execution_options(populate_existing=True)
        )
        candidate = result.one_or_none()
        if candidate is None:
            return False
        lease, run = candidate
        if _heartbeat_run_input(lease, run, agent_id) is None:
            return False
        await self._mark_abandoned(lease, now)
        await self.checkpoint()
        return True

    async def control_action(self, ticket: ExecutionTicket) -> str:
        statement = select(ExecutionLeaseTable.control_action).where(
            ExecutionLeaseTable.execution_id == ticket.execution_id,
            ExecutionLeaseTable.owner_id == ticket.owner_id,
        )
        if self._session.in_transaction():
            value = await self._session.scalar(statement)
        else:
            # Return the connection before the next process poll.
            async with self._session.begin():
                value = await self._session.scalar(statement)
        return str(value or "terminate")

    async def mark_uncertain(self, ticket: ExecutionTicket) -> None:
        lease = await self._session.get(
            ExecutionLeaseTable, ticket.execution_id, with_for_update=True, populate_existing=True
        )
        if lease is None or (
            lease.owner_id, lease.run_id, lease.state
        ) != (ticket.owner_id, ticket.run_id, "running"):
            raise ExecutionDenied("execution_owner_lost")
        lease.state = "recovery_required"
        lease.expires_at = datetime.now(UTC)
        await self._audit(
            lease.company_id,
            lease.resource_id,
            "execution.effects_uncertain",
            "system",
            {"run_id": ticket.run_id, "automatic_replay": False},
        )
        await self.checkpoint()

    async def _run_adapter_type(self, run: AgentRunTable, current_adapter_type: str) -> str:
        metadata = run.metadata_json
        if not isinstance(metadata, dict):
            return "unknown"
        if "adapter_type" in metadata:
            return _known_adapter_type(metadata["adapter_type"])

        started = (await self._session.scalars(
            select(AuditEventTable.detail)
            .where(
                AuditEventTable.company_id == run.company_id,
                AuditEventTable.run_id == run.run_id,
                AuditEventTable.target_id == run.run_id,
                AuditEventTable.target_type == "agent_run",
                AuditEventTable.action == EventTypes.AGENT_RUN_STARTED,
                AuditEventTable.actor_type == "user",
            )
            .limit(2)
        )).all()
        if started:
            if len(started) != 1 or not isinstance(started[0], dict):
                return "unknown"
            return _known_adapter_type(started[0].get("adapter_type"))

        event = run.input_event
        if isinstance(event, dict) and event.get("event_type") == EventTypes.AGENT_WAKEUP_REQUESTED:
            return "unknown"
        return current_adapter_type

    async def request_control(
        self, *, run_id: str, company_id: str, action: str, reason: str, actor_id: str
    ) -> dict[str, Any]:
        lease = await self._session.scalar(
            select(ExecutionLeaseTable)
            .where(
                ExecutionLeaseTable.company_id == company_id, ExecutionLeaseTable.run_id == run_id
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        run = await self._session.get(AgentRunTable, run_id, populate_existing=True)
        if lease is None or run is None or run.company_id != lease.company_id:
            raise ExecutionDenied("execution_not_found", 404)
        agent = await self._session.scalar(
            select(AgentRoleTable).where(
                AgentRoleTable.company_id == company_id, AgentRoleTable.agent_id == run.agent_id
            ).execution_options(populate_existing=True)
        )
        if agent is None:
            raise ExecutionDenied("agent_not_found", 404)
        adapter_type = await self._run_adapter_type(run, agent.adapter_type)
        validate_execution_control(adapter_type, action, lease.state)
        lease.control_action = action
        await self._audit(
            company_id,
            lease.resource_id,
            f"execution.{action}_requested",
            actor_id,
            {"run_id": run_id, "reason": reason},
        )
        return {"run_id": run_id, "requested_action": action, "state": "requested"}

    async def recover(
        self, *, run_id: str, company_id: str, reason: str, actor_id: str
    ) -> dict[str, Any]:
        if not await self._lock_company(company_id):
            raise ExecutionDenied("execution_not_found", 404)
        lease = await self._session.scalar(
            select(ExecutionLeaseTable)
            .where(
                ExecutionLeaseTable.company_id == company_id, ExecutionLeaseTable.run_id == run_id
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if lease is None:
            raise ExecutionDenied("execution_not_found", 404)
        if lease.state not in {"running", "recovery_required"} or _utc(
            lease.expires_at
        ) > datetime.now(UTC):
            raise ExecutionDenied("execution_not_abandoned")
        lease.state = "running"
        lease.owner_id = uuid4().hex
        reservations = (
            await self._session.scalars(
                select(ExecutionReservationTable).where(
                    ExecutionReservationTable.execution_id == lease.execution_id
                )
            )
        ).all()
        ceiling = max((r.amount_usd for r in reservations), default=Decimal(0))
        await self._settle(
            ExecutionTicket(lease.execution_id, lease.run_id, lease.owner_id, ceiling),
            cost_usd=ceiling,
            failed=True,
            estimated=True,
        )
        run = await self._session.get(AgentRunTable, run_id, populate_existing=True)
        if run and run.status == "running":
            from .agent_operation_store import SqlAlchemyControlPlaneAgentOperationStore
            from .domain.lifecycle.agent_run_lifecycle import fail_agent_wakeup_run

            agent = await self._session.scalar(
                select(AgentRoleTable).where(
                    AgentRoleTable.company_id == company_id, AgentRoleTable.agent_id == run.agent_id
                ).execution_options(populate_existing=True)
            )
            if agent is None:
                raise ExecutionDenied("recovery_agent_required")
            adapter_type = await self._run_adapter_type(run, agent.adapter_type)
            await fail_agent_wakeup_run(
                SqlAlchemyControlPlaneAgentOperationStore(self._session),
                agent_role_record(agent).model_copy(update={"adapter_type": adapter_type}),
                run_id=run_id,
                input_event=run.input_event or {},
                actor_id=actor_id,
                trace_id=run.trace_id,
                goal_id=run.goal_id,
                work_item_id=run.work_item_id,
                trigger="operator_reconciliation",
                error_category="operator_reconciled_abandoned_execution",
                error_message="external_effects_reviewed",
            )
        if lease.resource_id.startswith("work:"):
            work = await self._session.get(WorkItemTable, lease.resource_id.removeprefix("work:"))
            if work:
                await self._transition_work(work, "failed", actor_id)
        await self._audit(
            company_id,
            lease.resource_id,
            "execution.reconciled",
            actor_id,
            {"run_id": run_id, "reason": reason, "automatic_replay": False},
        )
        return {"run_id": run_id, "state": "failed", "handoff": "operator_reviewed_retry"}

    async def _mark_abandoned(self, lease: ExecutionLeaseTable, now: datetime) -> None:
        if lease.state == "running" and _utc(lease.expires_at) <= now:
            lease.state = "recovery_required"
            await self._audit(
                lease.company_id,
                lease.resource_id,
                "execution.recovery_required",
                "system",
                {"execution_id": lease.execution_id, "run_id": lease.run_id, "automatic_replay": False},
            )

    async def settle(
        self, ticket: ExecutionTicket, *, cost_usd: Decimal, failed: bool, estimated: bool = False
    ) -> None:
        company_id = (
            select(ExecutionLeaseTable.company_id)
            .where(ExecutionLeaseTable.execution_id == ticket.execution_id)
            .scalar_subquery()
        )
        if not await self._lock_company(company_id):
            raise ExecutionDenied("execution_owner_lost")
        await self._settle(ticket, cost_usd=cost_usd, failed=failed, estimated=estimated)

    async def _settle(
        self, ticket: ExecutionTicket, *, cost_usd: Decimal, failed: bool, estimated: bool
    ) -> None:
        lease = await self._session.get(
            ExecutionLeaseTable, ticket.execution_id, with_for_update=True, populate_existing=True
        )
        if lease is None or (
            lease.owner_id, lease.run_id, lease.state
        ) != (ticket.owner_id, ticket.run_id, "running"):
            raise ExecutionDenied("execution_owner_lost")
        reservations = (
            await self._session.scalars(
                select(ExecutionReservationTable)
                .where(ExecutionReservationTable.execution_id == ticket.execution_id)
                .with_for_update()
            )
        ).all()
        usage_rows: list[BudgetUsageTable] = []
        for reservation in reservations:
            if reservation.state != "reserved":
                raise ExecutionDenied("execution_already_settled")
            usage_rows.append(
                build_budget_usage_row(
                    BudgetUsage(
                        company_id=lease.company_id,
                        budget_id=reservation.budget_id,
                        cost_usd=float(cost_usd),
                        model="executor",
                        run_id=ticket.run_id,
                        metadata={
                            "execution_id": ticket.execution_id,
                            "failed_attempt": failed,
                            "charged_ceiling": estimated,
                        },
                    )
                )
            )
        if usage_rows:
            for reservation in reservations:
                reservation.state = "settled"
            self._session.add_all(usage_rows)
            await self._session.flush()
        run = await self._session.scalar(
            select(AgentRunTable)
            .where(
                AgentRunTable.run_id == ticket.run_id,
                AgentRunTable.company_id == lease.company_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if run is None:
            raise ExecutionDenied("execution_run_not_found")
        run.cost_usd = float(cost_usd)
        run.metadata_json = {**(run.metadata_json or {}), "cost_is_estimate": estimated}
        lease.state = "failed" if failed else "succeeded"
        await self._session.flush()

    async def _audit(
        self, company_id: str, resource: str, action: str, actor_id: str, detail: dict[str, Any]
    ) -> None:
        await SqlAlchemyControlPlaneAuditEventStore(self._session).append_audit_event(
            AuditEvent(
                company_id=company_id,
                target_type="execution",
                target_id=resource,
                action=action,
                actor_type="operator",
                actor_id=actor_id,
                detail=detail,
            )
        )

    async def _transition_work(self, work: WorkItemTable, state: str, actor_id: str) -> None:
        aggregate = WorkItemAggregate.from_record(work_item_record(work))
        aggregate.transition_to(state)
        work.status = aggregate.status.value
        work.updated_at = datetime.now(UTC)
        await append_control_plane_domain_event_audits(
            SqlAlchemyControlPlaneAuditEventStore(self._session),
            aggregate.pull_events(),
            DomainEventAuditContext(
                actor_type="operator",
                actor_id=actor_id,
                work_item_id=work.work_item_id,
                detail={"status": state},
            ),
        )
