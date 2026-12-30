"""Company-scoped, read-only operational metrics queries."""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import ColumnElement, and_, case, func, or_, select, true, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.sql.selectable import CTE, ScalarSelect, Subquery

from .domain.agent_wakeup_adapter import SCHEDULED_HEARTBEAT
from .domain.approval_request import NATIVE_WBS_REVIEW
from .execution_models import ExecutionLeaseTable, ExecutionReservationTable
from .outcome_models import OutcomeAcceptanceTable
from .tables import (
    AgentRunTable,
    ApprovalRequestTable,
    ArtifactTable,
    BudgetUsageTable,
    ControlPlaneEventOutboxTable,
    GoalTable,
    WorkItemTable,
)

METRICS_EXPORT_RETENTION_DAYS = 90
WORK_ITEM_QUEUE_SAMPLE_LIMIT = 1000
TERMINAL_RUN_STATUSES = ("succeeded", "failed", "cancelled", "timed_out")
# Match String.trim() in the workbench when deciding whether an execution ID is blank.
_TRIM_CHARS = (
    " \t\n\v\f\r\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008"
    "\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _age_seconds(now: datetime, timestamp: datetime | None) -> float | None:
    if timestamp is None:
        return None
    return max(0.0, (now - _utc(timestamp)).total_seconds())


def _p95(values: list[float]) -> float | None:
    if not values:
        return None
    values.sort()
    return values[max(0, math.ceil(0.95 * len(values)) - 1)]


def _approval_blocked(company_id: str, captured_at: datetime) -> ScalarSelect[int]:
    approval = ApprovalRequestTable
    work = WorkItemTable
    run = AgentRunTable
    approval_metadata = approval.metadata_json
    # The -> operator distinguishes a missing key from JSON null.
    approval_key = approval_metadata.op("->")
    owner_path = "execution_work_owner"
    owner = approval_key(owner_path)
    owner_key = owner.op("->")
    owner_matches = and_(
        owner_key("owner_agent_id").is_not(None),
        owner_key("owner_user_id").is_not(None),
        approval_metadata[(owner_path, "owner_agent_id")]
        .as_string()
        .is_not_distinct_from(work.owner_agent_id),
        approval_metadata[(owner_path, "owner_user_id")]
        .as_string()
        .is_not_distinct_from(work.owner_user_id),
    )
    snapshot_path = ("reviewed_parameters", "work_item")
    snapshot = approval_key("reviewed_parameters").op("->")("work_item")
    snapshot_matches = and_(
        approval_metadata[(*snapshot_path, "company_id")].as_string() == work.company_id,
        approval_metadata[(*snapshot_path, "work_item_id")].as_string() == work.work_item_id,
        snapshot.op("->")("owner_agent_id").is_not(None),
        approval_metadata[(*snapshot_path, "owner_agent_id")]
        .as_string()
        .is_not_distinct_from(work.owner_agent_id),
        approval_metadata[(*snapshot_path, "owner_user_id")]
        .as_string()
        .is_not_distinct_from(work.owner_user_id),
    )
    execution_namespace = approval_metadata["execution_namespace"].as_string()
    approval_unexpired = approval.expires_at > captured_at
    intakes = select(run.run_id, run.work_item_id, run.goal_id, run.trace_id).where(
        run.company_id == company_id,
        func.trim(run.trace_id) != "",
        run.agent_id == "requirement-manager",
        run.status == "succeeded",
        run.input_event[("payload", "trigger")].as_string() == "work_item_run",
        run.input_event[("payload", "input", "action")].as_string() == "ingest",
    )
    return (
        select(func.count(approval.work_item_id.distinct()))
        .select_from(approval)
        .join(
            work,
            and_(
                approval.work_item_id == work.work_item_id,
                approval.company_id == work.company_id,
                approval.goal_id.is_not_distinct_from(work.goal_id),
            ),
        )
        .where(
            approval.company_id == company_id,
            approval.status == "pending",
            approval_key("consumed_execution_id").is_(None),
            approval_key("heartbeat_review_version").is_(None),
            execution_namespace.is_distinct_from(SCHEDULED_HEARTBEAT),
            or_(
                and_(
                    work.status == "awaiting_approval",
                    approval.category == "technical",
                    approval_metadata["execution_intent_hash"].as_string() != "",
                    approval_key(NATIVE_WBS_REVIEW).is_(None),
                    approval_unexpired,
                    case(
                        (owner.is_not(None), owner_matches),
                        (snapshot.is_not(None), snapshot_matches),
                        else_=work.owner_agent_id == approval.source_agent_id,
                    ),
                ),
                and_(
                    work.status.in_(("queued", "ready", "running", "blocked", "awaiting_approval")),
                    approval.category == "customer",
                    approval.source_agent_id == "pjm-agent",
                    approval.requested_by == "agent:pjm-agent",
                    approval_key("execution_intent_hash").is_(None),
                    approval_key("reviewed_intent_hash").is_(None),
                    approval_metadata[(NATIVE_WBS_REVIEW, "intent_hash")].as_string() != "",
                    tuple_(
                        approval.run_id, approval.work_item_id, approval.goal_id, approval.trace_id
                    ).in_(intakes),
                    or_(approval.expires_at.is_(None), approval_unexpired),
                ),
            ),
        )
        .correlate(None)
        .scalar_subquery()
    )


def _work_item_totals(company_id: str, captured_at: datetime) -> Subquery:
    work = WorkItemTable
    run = AgentRunTable
    outcome = OutcomeAcceptanceTable
    artifact = ArtifactTable
    ranked_runs = (
        select(
            run.run_id,
            run.work_item_id,
            run.goal_id,
            run.status,
            func.row_number()
            .over(partition_by=run.work_item_id, order_by=(run.started_at.desc(), run.run_id.desc()))
            .label("rank"),
            func.max(case((run.status.in_(("running", *TERMINAL_RUN_STATUSES)), 1), else_=0))
            .over(partition_by=run.work_item_id)
            .label("attempted"),
        )
        .where(run.company_id == company_id, run.work_item_id.is_not(None))
        .subquery()
    )
    latest = ranked_runs.c
    ranked_reviews = (
        select(
            outcome.acceptance_id,
            outcome.company_id,
            outcome.work_item_id,
            outcome.run_id,
            outcome.artifact_id,
            outcome.artifact_hash,
            outcome.verdict,
            func.row_number()
            .over(
                partition_by=outcome.work_item_id,
                order_by=(outcome.created_at.desc(), outcome.acceptance_id.desc()),
            )
            .label("rank"),
        )
        .where(outcome.company_id == company_id)
        .subquery()
    )
    review = ranked_reviews.c
    acceptance_id = work.metadata_json["acceptance_id"].as_string()
    review_id = func.coalesce(work.metadata_json["last_outcome_review_id"].as_string(), acceptance_id)
    current_acceptance = and_(review.verdict == "accepted", review.acceptance_id == acceptance_id)

    return (
        select(
            # Costs retain every current acceptance, including work without a goal.
            func.count().filter(current_acceptance).label("accepted_outcome_count"),
            func.count().filter(latest.attempted == 1).label("attempted"),
            func.count()
            .filter(
                current_acceptance,
                artifact.artifact_id == work.metadata_json["accepted_artifact_id"].as_string(),
                GoalTable.goal_id == latest.goal_id,
                GoalTable.goal_id == artifact.goal_id,
            )
            .label("accepted"),
            func.count()
            .filter(review.verdict == "rejected", artifact.artifact_id.is_not(None))
            .label("rejected"),
            func.count().filter(work.status == "failed").label("failed"),
            func.count().filter(work.status == "cancelled").label("cancelled"),
            _approval_blocked(company_id, captured_at).label("approval_blocked"),
        )
        .select_from(work)
        .outerjoin(ranked_runs, and_(latest.work_item_id == work.work_item_id, latest.rank == 1))
        .outerjoin(
            ranked_reviews,
            and_(
                review.company_id == work.company_id,
                review.work_item_id == work.work_item_id,
                or_(
                    review.acceptance_id == review_id,
                    and_(review_id.is_(None), review.rank == 1),
                ),
                review.run_id == latest.run_id,
                latest.status == "succeeded",
                work.status.not_in(("failed", "cancelled")),
            ),
        )
        .outerjoin(
            artifact,
            and_(
                artifact.artifact_id == review.artifact_id,
                artifact.company_id == work.company_id,
                artifact.work_item_id == work.work_item_id,
                artifact.run_id == review.run_id,
                artifact.content_hash == review.artifact_hash,
                artifact.content_hash != "",
            ),
        )
        .outerjoin(
            GoalTable,
            and_(GoalTable.goal_id == work.goal_id, GoalTable.company_id == work.company_id),
        )
        .where(work.company_id == company_id)
        .subquery()
    )


def _json_flag_is_true(
    metadata: InstrumentedAttribute[dict], key: str, *, postgresql: bool
) -> ColumnElement[bool]:
    if postgresql:
        flag = metadata[key]
        return and_(func.json_typeof(flag) == "boolean", flag.as_string() == "true")
    return func.json_type(metadata, f"$.{key}") == "true"


def _deduplicated_usage(
    company_id: str, *, postgresql: bool, run_filter: ColumnElement[bool] | None = None
) -> CTE:
    usage = BudgetUsageTable
    key = usage.metadata_json["execution_id"]
    text_id = (
        func.json_typeof(key) == "string" if postgresql
        else func.json_type(usage.metadata_json, "$.execution_id") == "text"
    )
    execution_id = key.as_string()
    linked = and_(text_id, func.trim(execution_id, _TRIM_CHARS) != "")
    # An execution ID and an unrelated usage ID can have the same text.
    charge_key = case((linked, "execution:" + execution_id), else_="usage:" + usage.usage_id)
    filters: list[ColumnElement[bool]] = [usage.company_id == company_id]
    estimated = _json_flag_is_true(usage.metadata_json, "charged_ceiling", postgresql=postgresql)
    if run_filter is not None:
        filters.append(run_filter)
        # Work activity also counts estimates from paid calls. Company ceiling totals exclude them.
        estimated = or_(
            estimated,
            _json_flag_is_true(usage.metadata_json, "cost_is_estimate", postgresql=postgresql),
        )
    return (
        select(
            usage.run_id.label("run_id"),
            func.max(usage.cost_usd).label("cost_usd"),
            func.max(case((estimated, 1), else_=0)).label("has_estimate"),
        )
        .where(*filters)
        .group_by(usage.run_id, charge_key)
        .cte()
    )


def _reconcile_run_costs(
    usage: CTE,
) -> tuple[Subquery, ColumnElement[float], ColumnElement[bool]]:
    totals_by_run = (
        select(
            usage.c.run_id,
            func.sum(usage.c.cost_usd).label("usage_cost_usd"),
            func.max(usage.c.has_estimate).label("has_estimate"),
        )
        .where(usage.c.run_id.is_not(None))
        .group_by(usage.c.run_id)
        .subquery()
    )
    reported_cost = AgentRunTable.cost_usd
    usage_cost = func.coalesce(totals_by_run.c.usage_cost_usd, 0)
    reconciled_cost = case((reported_cost > usage_cost, reported_cost), else_=usage_cost)
    unmetered = and_(reported_cost <= 0, totals_by_run.c.run_id.is_(None))
    return totals_by_run, reconciled_cost, unmetered


class SqlAlchemyOperatingMetricsStore:
    """Read company operating metrics and work-item cost summaries."""

    def __init__(self, session: AsyncSession):
        self._session = session

    async def get_work_item_cost_summary(
        self, *, company_id: str, work_item_id: str
    ) -> dict[str, int | float]:
        run = AgentRunTable
        scope = (run.company_id == company_id, run.work_item_id == work_item_id)
        postgresql = self._session.get_bind().dialect.name == "postgresql"
        usage = _deduplicated_usage(
            company_id,
            postgresql=postgresql,
            run_filter=BudgetUsageTable.run_id.in_(select(run.run_id).where(*scope)),
        )
        usage_by_run, reconciled_cost, unmetered = _reconcile_run_costs(usage)
        estimated = or_(
            _json_flag_is_true(run.metadata_json, "cost_is_estimate", postgresql=postgresql),
            usage_by_run.c.has_estimate == 1,
        )
        totals = (
            await self._session.execute(
                select(
                    func.count().label("run_count"),
                    func.coalesce(func.sum(reconciled_cost), 0).label("cost_usd"),
                    func.count().filter(estimated).label("estimated_run_count"),
                    func.count().filter(unmetered).label("unmetered_run_count"),
                )
                .select_from(run)
                .outerjoin(usage_by_run, usage_by_run.c.run_id == run.run_id)
                .where(*scope)
            )
        ).one()
        return {
            "run_count": totals.run_count,
            "cost_usd": float(totals.cost_usd),
            "estimated_run_count": totals.estimated_run_count,
            "unmetered_run_count": totals.unmetered_run_count,
        }

    async def get_metrics(self, company_id: str, *, now: datetime | None = None) -> dict[str, Any]:
        captured_at = _utc(now or datetime.now(UTC))

        # Counts are exact for company history. Only queue sample rows are bounded.
        adapter_prefix = "adapter"
        adapter_error = or_(
            func.substr(AgentRunTable.error_category, 1, len(adapter_prefix)) == adapter_prefix,
            AgentRunTable.error_category.in_(
                ("process_failed", "unsupported_adapter", "executor_contract", "timeout")
            ),
        )
        status_rows = (
            await self._session.execute(
                select(
                    AgentRunTable.status,
                    func.count(),
                    func.count().filter(AgentRunTable.status == "failed", adapter_error),
                )
                .where(AgentRunTable.company_id == company_id)
                .group_by(AgentRunTable.status)
            )
        ).all()
        run_counts = {str(status): int(count) for status, count, _ in status_rows}
        run_count = sum(run_counts.values())
        terminal_count = sum(run_counts.get(status, 0) for status in TERMINAL_RUN_STATUSES)
        success_count = run_counts.get("succeeded", 0)
        adapter_errors = sum(count for _, _, count in status_rows)

        # Queue delay is work creation to first recorded run start, not lease
        # creation to run start (which measures dispatch latency instead).
        latest_work_items = (
            select(
                WorkItemTable.work_item_id.label("work_item_id"),
                WorkItemTable.created_at.label("created_at"),
            )
            .where(WorkItemTable.company_id == company_id)
            .order_by(WorkItemTable.created_at.desc(), WorkItemTable.work_item_id.desc())
            .limit(WORK_ITEM_QUEUE_SAMPLE_LIMIT)
            .subquery()
        )
        first_runs = (
            select(
                AgentRunTable.work_item_id.label("work_item_id"),
                func.min(AgentRunTable.started_at).label("first_started_at"),
            )
            .join(
                latest_work_items,
                latest_work_items.c.work_item_id == AgentRunTable.work_item_id,
            )
            .where(AgentRunTable.company_id == company_id)
            .group_by(AgentRunTable.work_item_id)
            .subquery()
        )
        queue_rows = await self._session.execute(
            select(latest_work_items.c.created_at, first_runs.c.first_started_at)
            .select_from(latest_work_items)
            .outerjoin(first_runs, first_runs.c.work_item_id == latest_work_items.c.work_item_id)
        )
        queue_pairs = queue_rows.all()
        queue_delays = [
            max(0.0, (_utc(first_started_at) - _utc(created_at)).total_seconds())
            for created_at, first_started_at in queue_pairs
            if first_started_at is not None
        ]
        queue_without_run = len(queue_pairs) - len(queue_delays)

        pending_approvals, oldest_pending_approval = (
            await self._session.execute(
                select(func.count(), func.min(ApprovalRequestTable.created_at)).where(
                    ApprovalRequestTable.company_id == company_id,
                    ApprovalRequestTable.status == "pending",
                )
            )
        ).one()

        # Reservations from overlapping budgets are one execution ceiling. Missing
        # reservations and missing actual usage remain visible as coverage gaps.
        estimated_by_execution = (
            select(func.max(ExecutionReservationTable.amount_usd).label("amount_usd"))
            .select_from(ExecutionLeaseTable)
            .outerjoin(
                ExecutionReservationTable,
                ExecutionReservationTable.execution_id == ExecutionLeaseTable.execution_id,
            )
            .where(ExecutionLeaseTable.company_id == company_id)
            .group_by(ExecutionLeaseTable.execution_id)
            .subquery()
        )
        estimated_amount = estimated_by_execution.c.amount_usd
        reservation_totals = (
            select(
                func.coalesce(func.sum(estimated_amount), 0).label("estimated_ceiling_total"),
                func.count(estimated_amount).label("estimated_execution_count"),
                func.count().filter(estimated_amount.is_(None)).label("unestimated_execution_count"),
            )
            .subquery()
        )

        postgresql = self._session.get_bind().dialect.name == "postgresql"
        deduplicated_usage = _deduplicated_usage(company_id, postgresql=postgresql)
        failed_run = AgentRunTable.status == "failed"
        ceiling_charge = deduplicated_usage.c.has_estimate == 1
        usage_run_id = deduplicated_usage.c.run_id
        usage_cost = deduplicated_usage.c.cost_usd
        usage_totals = (
            select(
                func.coalesce(func.sum(usage_cost), 0).label("budget_usage_total"),
                func.count(AgentRunTable.run_id.distinct()).label("budget_usage_run_count"),
                func.coalesce(func.sum(usage_cost).filter(failed_run), 0).label("failed_usage_total"),
                func.coalesce(func.sum(usage_cost).filter(AgentRunTable.run_id.is_(None)), 0).label(
                    "unattributed_usage_total"
                ),
                func.coalesce(func.sum(usage_cost).filter(ceiling_charge), 0).label(
                    "charged_ceiling_total"
                ),
                func.count().filter(ceiling_charge).label("charged_ceiling_count"),
            )
            .select_from(deduplicated_usage)
            .outerjoin(
                AgentRunTable,
                and_(
                    AgentRunTable.run_id == usage_run_id,
                    AgentRunTable.company_id == company_id,
                ),
            )
            .subquery()
        )
        usage_cost_by_run, reconciled_run_cost, unmetered = _reconcile_run_costs(deduplicated_usage)
        run_cost = AgentRunTable.cost_usd
        run_totals = (
            select(
                func.coalesce(func.sum(run_cost), 0).label("run_cost_total"),
                func.coalesce(func.sum(run_cost).filter(failed_run), 0).label(
                    "failed_run_cost_total"
                ),
                func.coalesce(func.sum(reconciled_run_cost), 0).label("full_run_cost_total"),
                func.count().filter(run_cost > 0).label("run_cost_coverage"),
                func.count().filter(unmetered).label("unmetered_run_count"),
            )
            .select_from(AgentRunTable)
            .outerjoin(usage_cost_by_run, usage_cost_by_run.c.run_id == AgentRunTable.run_id)
            .where(AgentRunTable.company_id == company_id)
            .subquery()
        )
        work_item_totals = _work_item_totals(company_id, captured_at)
        # Work item and cost summaries must share one statement snapshot.
        totals = (
            await self._session.execute(
                select(work_item_totals, reservation_totals, usage_totals, run_totals).select_from(
                    work_item_totals.join(reservation_totals, true())
                    .join(usage_totals, true())
                    .join(run_totals, true())
                )
            )
        ).one()
        accepted_count = totals.accepted_outcome_count
        estimated_total = float(totals.estimated_ceiling_total)
        # Reconcile mirror records per run, then retain unassociated usage as its
        # own cost. This preserves disjoint runs represented by different ledgers.
        full_cost_total = (
            float(totals.full_run_cost_total) + float(totals.unattributed_usage_total)
        )

        lease_count, oldest_lease = (
            await self._session.execute(
                select(func.count(), func.min(ExecutionLeaseTable.created_at)).where(
                    ExecutionLeaseTable.company_id == company_id,
                    ExecutionLeaseTable.unresolved_at(captured_at),
                )
            )
        ).one()

        # Outbox entries carry their company in the event payload; rows without
        # that context are excluded rather than treated as company-wide.
        outbox_company = ControlPlaneEventOutboxTable.payload["company_id"].as_string()
        outbox_count, oldest_outbox = (
            await self._session.execute(
                select(func.count(), func.min(ControlPlaneEventOutboxTable.created_at)).where(
                    outbox_company == company_id,
                    ControlPlaneEventOutboxTable.status == "pending",
                )
            )
        ).one()

        return {
            "company_id": company_id,
            "as_of_utc": captured_at.isoformat(),
            "export_policy": {
                "retention_days": METRICS_EXPORT_RETENTION_DAYS,
                "applies_to": "exported metric snapshots; live metrics are queried on demand",
            },
            "runs": {
                "total": run_count,
                "by_status": run_counts,
                "success_rate": success_count / terminal_count if terminal_count else None,
                "adapter_errors": int(adapter_errors or 0),
            },
            "queue_delay": {
                "p95_seconds": _p95(queue_delays),
                "sample_size": len(queue_delays),
                "sample_limit": WORK_ITEM_QUEUE_SAMPLE_LIMIT,
                "sampled_work_items": len(queue_pairs),
                "excluded_without_run": queue_without_run,
                "source": "work_item.created_at to first associated agent_run.started_at",
            },
            "approvals": {
                "pending": pending_approvals,
                "oldest_pending_age_seconds": _age_seconds(captured_at, oldest_pending_approval),
            },
            "work_items": {
                "attempted": totals.attempted,
                "accepted": totals.accepted,
                "acceptance_rate": totals.accepted / totals.attempted if totals.attempted else None,
                "rejected": totals.rejected,
                "failed": totals.failed,
                "cancelled": totals.cancelled,
                "approval_blocked": totals.approval_blocked,
            },
            "costs": {
                "accepted_outcome_count": accepted_count,
                "full_cost_usd_total": full_cost_total,
                "full_cost_usd_per_accepted_outcome": (
                    full_cost_total / accepted_count if accepted_count else None
                ),
                "full_cost_basis": "sum per-run max(run cost, deduplicated usage) plus unattributed usage",
                "run_reported_cost_usd_total": float(totals.run_cost_total),
                "deduplicated_budget_usage_usd_total": float(totals.budget_usage_total),
                "failed_run_reported_cost_usd": float(totals.failed_run_cost_total),
                "failed_run_budget_charges_usd": float(totals.failed_usage_total),
                "charged_ceiling_usd_total": float(totals.charged_ceiling_total),
                "charged_ceiling_charge_count": totals.charged_ceiling_count,
                "estimated_ceiling_usd_total": estimated_total,
                "estimated_ceiling_usd_per_accepted_outcome": (
                    estimated_total / accepted_count if accepted_count else None
                ),
                "estimated_execution_count": totals.estimated_execution_count,
                "unestimated_execution_count": totals.unestimated_execution_count,
                "budget_usage_run_coverage": totals.budget_usage_run_count,
                "run_cost_coverage": totals.run_cost_coverage,
                "unmetered_run_count": totals.unmetered_run_count,
            },
            "unresolved_execution_leases": {
                "count": int(lease_count or 0),
                "oldest_age_seconds": _age_seconds(captured_at, oldest_lease),
            },
            "pending_outbox": {
                "count": int(outbox_count or 0),
                "oldest_age_seconds": _age_seconds(captured_at, oldest_outbox),
            },
        }


def render_prometheus_metrics(metrics: dict[str, Any]) -> str:
    """Render fixed aggregate names with no company or record labels."""
    values = {
        "control_plane_pending_approval_oldest_age_seconds": metrics["approvals"][
            "oldest_pending_age_seconds"
        ],
        "control_plane_unresolved_execution_leases": metrics["unresolved_execution_leases"][
            "count"
        ],
        "control_plane_pending_outbox_oldest_age_seconds": metrics["pending_outbox"][
            "oldest_age_seconds"
        ],
        "control_plane_adapter_errors_total": metrics["runs"]["adapter_errors"],
        "control_plane_work_queue_delay_p95_seconds": metrics["queue_delay"]["p95_seconds"],
        "control_plane_run_success_rate": metrics["runs"]["success_rate"],
        "control_plane_work_item_acceptance_rate": metrics["work_items"]["acceptance_rate"],
        "control_plane_full_cost_usd_per_accepted_outcome": metrics["costs"][
            "full_cost_usd_per_accepted_outcome"
        ],
    }
    lines: list[str] = []
    for name, value in values.items():
        metric_type = "counter" if name.endswith("_total") else "gauge"
        lines.append(f"# TYPE {name} {metric_type}")
        lines.append(f"{name} {value if value is not None else 'NaN'}")
    return "\n".join(lines) + "\n"
