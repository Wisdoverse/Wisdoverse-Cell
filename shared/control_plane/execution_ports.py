"""Application boundary for durable dispatch and cost accounting."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol


@dataclass(frozen=True, slots=True)
class ExecutionTicket:
    execution_id: str
    run_id: str
    owner_id: str
    ceiling_usd: Decimal
    replay: bool = False
    heartbeat_payload: dict[str, Any] | None = None


class ExecutionGovernanceStore(Protocol):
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
        namespace: str = "",
        scheduled_heartbeat: bool = False,
        work_owner: tuple[str | None, str | None] | None = None,
        require_open_work_item: bool = False,
    ) -> ExecutionTicket: ...

    async def heartbeat_recovery_required(
        self, *, company_id: str, agent_id: str, run_id: str
    ) -> bool: ...

    async def checkpoint(self) -> None: ...

    async def rollback(self) -> None: ...

    async def control_action(self, ticket: ExecutionTicket) -> str: ...

    async def mark_uncertain(self, ticket: ExecutionTicket) -> None: ...

    async def settle(
        self, ticket: ExecutionTicket, *, cost_usd: Decimal, failed: bool, estimated: bool = False
    ) -> None: ...
