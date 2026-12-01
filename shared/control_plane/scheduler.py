"""Production-safe heartbeat scheduler for persisted agent definitions."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from shared.control_plane.agent_operation_ports import (
    ControlPlaneAgentOperationStore,
    HeartbeatCandidate,
)
from shared.control_plane.agent_runner import AgentWakeupError, ControlPlaneAgentRunner
from shared.control_plane.domain.agent_wakeup_adapter import (
    SCHEDULED_HEARTBEAT,
    AgentWakeupAdapterConfig,
    heartbeat_slot,
)
from shared.control_plane.execution_ports import ExecutionGovernanceStore
from shared.control_plane.models import AgentRunStatus
from shared.core.identifiers import CompanyId
from shared.core.ids import generate_ulid

_SCHEDULER_ACTOR_ID = "control-plane:scheduler"


@dataclass(frozen=True)
class AgentHeartbeatResult:
    company_id: str
    agent_id: str
    status: str
    run_id: str | None = None
    skipped_reason: str | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class AgentHeartbeatPage:
    results: list[AgentHeartbeatResult]
    next_cursor: str | None


def _now() -> datetime:
    return datetime.now(UTC)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


class ControlPlaneHeartbeatScheduler:
    """Runs due heartbeats for active frontend/operator-created agent roles."""

    def __init__(
        self,
        repo: ControlPlaneAgentOperationStore,
        *,
        runner: ControlPlaneAgentRunner | None = None,
    ) -> None:
        self._repo = repo
        self._runner = runner or ControlPlaneAgentRunner(repo)
        self._governance: ExecutionGovernanceStore | None = getattr(
            repo, "execution_governance", None
        )

    async def run_due_once(
        self,
        *,
        company_id: str,
        limit: int = 500,
        now: datetime | None = None,
    ) -> list[AgentHeartbeatResult]:
        page = await self.run_due_page(company_id=company_id, limit=limit, now=now)
        return page.results

    async def run_due_page(
        self,
        *,
        company_id: str,
        limit: int = 500,
        cursor: str | None = None,
        now: datetime | None = None,
    ) -> AgentHeartbeatPage:
        checked_at = _as_utc(now or _now())
        company = CompanyId(company_id)
        candidates = await self._repo.list_heartbeat_candidates(
            company_id=company, cursor=cursor, limit=limit + 1,
        )
        selected = candidates[:limit]
        next_cursor = selected[-1].agent_id if selected and len(candidates) > limit else None
        checks: list[tuple[HeartbeatCandidate, str | None, str | None]] = []
        for candidate in selected:
            run_id = candidate.recovery_run_id
            if run_id and self._governance and await self._governance.heartbeat_recovery_required(
                company_id=company_id, agent_id=candidate.agent_id, run_id=run_id,
            ):
                checks.append((candidate, "execution_recovery_required", run_id))
            else:
                checks.append((candidate, self._skip_reason(candidate, checked_at), None))
        due_ids = [candidate.agent_id for candidate, reason, _ in checks if reason is None]
        agents = (
            await self._repo.get_heartbeat_roles(company_id=company, agent_ids=due_ids)
            if due_ids else {}
        )

        results: list[AgentHeartbeatResult] = []
        for candidate, skipped_reason, run_id in checks:
            agent = agents.get(candidate.agent_id)
            adapter_config = AgentWakeupAdapterConfig.from_agent_role(agent) if agent else None
            if skipped_reason is None and (
                adapter_config is None or not adapter_config.heartbeat_enabled()
            ):
                skipped_reason = "heartbeat_configuration_changed"

            if skipped_reason is not None:
                results.append(
                    AgentHeartbeatResult(
                        company_id=company_id,
                        agent_id=candidate.agent_id,
                        status="skipped",
                        skipped_reason=skipped_reason,
                        run_id=run_id,
                    )
                )
                continue

            assert agent is not None and adapter_config is not None
            idempotency_key, input_payload = heartbeat_slot(
                agent.agent_id, adapter_config.heartbeat_interval_seconds(), checked_at
            )
            try:
                wakeup = await self._runner.wake(
                    agent,
                    input_payload=input_payload,
                    actor_id=_SCHEDULER_ACTOR_ID,
                    trace_id=f"trace_{generate_ulid().lower()}",
                    trigger=SCHEDULED_HEARTBEAT,
                    idempotency_key=idempotency_key,
                    scheduled_heartbeat=True,
                )
            except AgentWakeupError as exc:
                if exc.run_id and exc.detail in {"execution_recovery_required", "execution_in_progress"}:
                    results.append(
                        AgentHeartbeatResult(
                            company_id=company_id,
                            agent_id=agent.agent_id,
                            status="skipped",
                            skipped_reason=(
                                "already_running" if exc.detail == "execution_in_progress" else exc.detail
                            ),
                            run_id=exc.run_id,
                        )
                    )
                    continue
                results.append(
                    AgentHeartbeatResult(
                        company_id=company_id,
                        agent_id=agent.agent_id,
                        status="failed",
                        error=exc.detail,
                    )
                )
                continue
            except Exception:
                if self._governance is not None:
                    await self._governance.rollback()
                results.append(
                    AgentHeartbeatResult(
                        company_id=company_id,
                        agent_id=agent.agent_id,
                        status="failed",
                        error="heartbeat_execution_failed",
                    )
                )
                continue

            results.append(
                AgentHeartbeatResult(
                    company_id=company_id,
                    agent_id=agent.agent_id,
                    status="succeeded",
                    run_id=wakeup.run_id,
                )
            )
        return AgentHeartbeatPage(results, next_cursor)

    @staticmethod
    def _skip_reason(candidate: HeartbeatCandidate, now: datetime) -> str | None:
        if candidate.latest_status == AgentRunStatus.RUNNING.value:
            return "already_running"
        if candidate.latest_run_at is None:
            return None
        interval = AgentWakeupAdapterConfig.normalize_heartbeat_interval_seconds(candidate.interval)
        if (now - _as_utc(candidate.latest_run_at)).total_seconds() < interval:
            return "interval_not_elapsed"
        return None
