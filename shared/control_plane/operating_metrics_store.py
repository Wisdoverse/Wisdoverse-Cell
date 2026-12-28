"""Company-scoped, read-only operational metrics queries."""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import and_, case, func, or_, select, true, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import ScalarSelect, Subquery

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

    return (
        select(
            # Costs retain every current acceptance, including work without a goal.
            func.count(outcome.acceptance_id).label("accepted_outcome_count"),
            func.count().filter(latest.attempted == 1).label("attempted"),
            func.count()
            .filter(
                review.verdict == "accepted",
                review.acceptance_id == acceptance_id,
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
        .outerjoin(
            outcome,
            and_(
                outcome.acceptance_id == acceptance_id,
                outcome.company_id == work.company_id,
                outcome.work_item_id == work.work_item_id,
                outcome.verdict == "accepted",
            ),
        )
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


class SqlAlchemyOperatingMetricsStore:
    """Read aggregate health and outcome measures for one company."""

    def __init__(self, session: AsyncSession):
        self._session = session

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

        # Explicit execution_id identifies overlapping policy-budget charges. Rows
        # without it remain distinct by usage_id, even when trace_id is shared.
        execution_key = BudgetUsageTable.metadata_json["execution_id"].as_string()
        charge_key = func.coalesce(execution_key, BudgetUsageTable.usage_id)
        charged_ceiling = BudgetUsageTable.metadata_json["charged_ceiling"].as_boolean()
        deduplicated_usage = (
            select(
                BudgetUsageTable.run_id.label("run_id"),
                func.max(BudgetUsageTable.cost_usd).label("cost_usd"),
                func.max(case((charged_ceiling.is_(True), 1), else_=0)).label("charged_ceiling"),
            )
            .where(BudgetUsageTable.company_id == company_id)
            .group_by(BudgetUsageTable.run_id, charge_key)
            .cte()
        )
        failed_run = AgentRunTable.status == "failed"
        ceiling_charge = deduplicated_usage.c.charged_ceiling == 1
        usage_run_id = deduplicated_usage.c.run_id
        usage_cost = deduplicated_usage.c.cost_usd
        usage_totals = (
            select(
                func.coalesce(func.sum(usage_cost), 0).label("budget_usage_total"),
                func.count(usage_run_id.distinct()).label("budget_usage_run_count"),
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
        usage_cost_by_run = (
            select(usage_run_id, func.sum(usage_cost).label("usage_cost_usd"))
            .where(usage_run_id.is_not(None))
            .group_by(usage_run_id)
            .subquery()
        )
        run_cost = AgentRunTable.cost_usd
        run_usage_cost = func.coalesce(usage_cost_by_run.c.usage_cost_usd, 0)
        reconciled_run_cost = case((run_cost > run_usage_cost, run_cost), else_=run_usage_cost)
        run_totals = (
            select(
                func.coalesce(func.sum(run_cost), 0).label("run_cost_total"),
                func.coalesce(func.sum(run_cost).filter(failed_run), 0).label(
                    "failed_run_cost_total"
                ),
                func.coalesce(func.sum(reconciled_run_cost), 0).label("full_run_cost_total"),
                func.count().filter(run_cost > 0).label("run_cost_coverage"),
                func.count()
                .filter(run_cost <= 0, usage_cost_by_run.c.run_id.is_(None))
                .label("unmetered_run_count"),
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

        recovery_lease_filter = or_(
            ExecutionLeaseTable.state == "recovery_required",
            (ExecutionLeaseTable.state == "running")
            & (ExecutionLeaseTable.expires_at <= captured_at),
        )
        lease_count, oldest_lease = (
            await self._session.execute(
                select(func.count(), func.min(ExecutionLeaseTable.created_at)).where(
                    ExecutionLeaseTable.company_id == company_id,
                    recovery_lease_filter,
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
