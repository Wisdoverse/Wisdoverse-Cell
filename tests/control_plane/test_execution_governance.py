"""Execution governance persistence and runner contract tests.

SQLite tests cover durable local invariants. The optional PostgreSQL test uses
an isolated generated schema because SQLite does not implement row locking.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import signal
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from functools import partial
from itertools import product
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, MockTransport, Request, Response
from sqlalchemy import event, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.sql import Select, visitors

from shared.config import settings
from shared.control_plane.agent_registry_ports import AgentRoleChangedError
from shared.control_plane.agent_registry_use_cases import (
    update_agent_role_with_audit,
    update_agent_status_with_audit,
)
from shared.control_plane.agent_runner import AgentWakeupError, ControlPlaneAgentRunner
from shared.control_plane.api import create_control_plane_router
from shared.control_plane.approval_gate import ApprovalGate
from shared.control_plane.budget_guard import BudgetGuard
from shared.control_plane.budget_guard_store import SqlAlchemyControlPlaneBudgetGuardStore
from shared.control_plane.domain.agent_wakeup_adapter import (
    SCHEDULED_HEARTBEAT,
    heartbeat_slot,
    legacy_heartbeat_key,
)
from shared.control_plane.domain.execution_policy import ExecutionDenied, execution_identifier
from shared.control_plane.domain.lifecycle.agent_run_lifecycle import start_agent_wakeup_run
from shared.control_plane.domain.parent_delivery import DELIVERY_TRIGGER
from shared.control_plane.execution_models import (
    ExecutionLeaseTable,
    ExecutionReservationTable,
)
from shared.control_plane.execution_ports import ExecutionTicket
from shared.control_plane.execution_store import SqlAlchemyExecutionGovernanceStore
from shared.control_plane.models import (
    AgentRole,
    AgentRun,
    AgentRunStatus,
    ApprovalStatus,
    AuditEvent,
    BudgetPeriod,
    BudgetPolicy,
    BudgetScope,
    BudgetUsage,
    CompanyContext,
    Goal,
    WorkItem,
    WorkItemStatus,
)
from shared.control_plane.operator_auth import OperatorPrincipal, _current_operator
from shared.control_plane.run_evidence import hash_evidence
from shared.control_plane.scheduler import ControlPlaneHeartbeatScheduler
from shared.control_plane.store_factory import ControlPlaneStores
from shared.control_plane.tables import (
    AgentRoleTable,
    AgentRunTable,
    ApprovalRequestTable,
    AuditEventTable,
    BudgetHoldTable,
    BudgetPolicyTable,
    BudgetUsageTable,
    CompanyContextTable,
    WorkItemTable,
    control_plane_metadata,
)
from shared.control_plane.work_item_execution_use_cases import run_work_item_with_agent
from shared.control_plane.work_item_operation_use_cases import close_work_item, reassign_work_item
from shared.control_plane.work_item_use_cases import (
    WorkItemDependencyNotFoundError,
    create_work_item_with_audit,
)
from shared.core.identifiers import AgentRoleId, AgentRunId, BudgetPolicyId, CompanyId
from shared.schemas.event import EventTypes


@pytest_asyncio.fixture
async def execution_session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(control_plane_metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


@asynccontextmanager
async def _postgres_schema_factory(
    prefix: str, **engine_options,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    raw_url = os.getenv("TEST_DATABASE_URL")
    if not raw_url:
        pytest.skip("TEST_DATABASE_URL is not configured for PostgreSQL concurrency tests")
    url = make_url(raw_url)
    if not url.drivername.startswith("postgresql"):
        pytest.skip("TEST_DATABASE_URL must use PostgreSQL for row-lock coverage")
    if url.drivername == "postgresql":
        url = url.set(drivername="postgresql+asyncpg")

    schema = f"{prefix}_{uuid4().hex}"
    root_engine = create_async_engine(url, **engine_options)
    async with root_engine.begin() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    scoped_engine = root_engine.execution_options(schema_translate_map={None: schema})
    try:
        async with scoped_engine.begin() as connection:
            await connection.run_sync(control_plane_metadata.create_all)
        yield async_sessionmaker(scoped_engine, expire_on_commit=False)
    finally:
        async with scoped_engine.begin() as connection:
            await connection.run_sync(control_plane_metadata.drop_all)
        async with root_engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await root_engine.dispose()


async def _wait_for_transaction_lock(
    writer: AsyncSession,
    writer_pid: int,
    blocked_pid: int,
) -> None:
    async with asyncio.timeout(10):
        while writer_pid not in await writer.scalar(
            text("SELECT pg_blocking_pids(:pid)"), {"pid": blocked_pid}
        ):
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
@pytest.mark.parametrize("clock_offset", [0, -10], ids=["frozen-clock", "regressing-clock"])
async def test_postgres_concurrent_role_editor_cannot_replace_newer_policy(
    monkeypatch: pytest.MonkeyPatch,
    clock_offset: int,
) -> None:
    company_id = CompanyId("cmp_concurrent_editor")
    agent_id = AgentRoleId("recurring-reviewer")
    async with _postgres_schema_factory("test_role_editor") as factory:
        async with factory() as first, factory() as second:
            registry = ControlPlaneStores(first).agent_registry
            await registry.create_company(CompanyContext(company_id=company_id, name="Editor test"))
            role = await registry.create_agent_role(
                AgentRole(company_id=company_id, agent_id=agent_id, display_name="Reviewer")
            )
            await first.commit()
            monkeypatch.setattr(
                "shared.control_plane.agent_registry_store.now_utc",
                lambda: role.updated_at + timedelta(microseconds=clock_offset),
            )
            first_pid = await first.scalar(text("SELECT pg_backend_pid()"))
            second_pid = await second.scalar(text("SELECT pg_backend_pid()"))

            policy = {"heartbeat_enabled": True, "heartbeat_interval_seconds": 300}
            await registry.update_agent_role(
                company_id=company_id,
                agent_id=agent_id,
                expected_updated_at=role.updated_at,
                values={"adapter_config": policy},
            )
            competing = asyncio.create_task(
                ControlPlaneStores(second).agent_registry.update_agent_role(
                    company_id=company_id,
                    agent_id=agent_id,
                    expected_updated_at=role.updated_at,
                    values={"adapter_config": {"heartbeat_enabled": False}},
                )
            )
            try:
                await _wait_for_transaction_lock(first, first_pid, second_pid)
                await first.commit()
                with pytest.raises(AgentRoleChangedError):
                    await competing
            finally:
                if not competing.done():
                    competing.cancel()
                    await asyncio.gather(competing, return_exceptions=True)

            current = await registry.get_agent_role(company_id=company_id, agent_id=agent_id)
            assert current is not None
            assert current.adapter_config == policy
            assert current.updated_at > role.updated_at


@pytest.mark.asyncio
async def test_postgres_stale_lifecycle_request_cannot_revive_terminal_role() -> None:
    company_id = CompanyId("cmp_concurrent_lifecycle")
    agent_id = AgentRoleId("recurring-reviewer")
    async with _postgres_schema_factory("test_role_lifecycle") as factory:
        async with factory() as first, factory() as second:
            registry = ControlPlaneStores(first).agent_registry
            await registry.create_company(CompanyContext(company_id=company_id, name="Lifecycle test"))
            await registry.create_agent_role(
                AgentRole(
                    company_id=company_id,
                    agent_id=agent_id,
                    display_name="Reviewer",
                    status="paused",
                )
            )
            await first.commit()
            first_pid = await first.scalar(text("SELECT pg_backend_pid()"))
            second_pid = await second.scalar(text("SELECT pg_backend_pid()"))
            await update_agent_status_with_audit(
                registry,
                company_id=company_id,
                agent_id=agent_id,
                status="terminated",
                actor_id="first",
            )

            @asynccontextmanager
            async def session_provider() -> AsyncIterator[AsyncSession]:
                yield second

            app = FastAPI()
            app.include_router(create_control_plane_router(session_provider=session_provider))
            path = f"/api/v1/control-plane/agents/{agent_id}/status"
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                params = {"company_id": company_id}
                body = {"status": "active", "actor_id": "second"}
                competing = asyncio.create_task(client.patch(path, params=params, json=body))
                try:
                    await _wait_for_transaction_lock(first, first_pid, second_pid)
                    await first.commit()
                    stale = await competing
                finally:
                    if not competing.done():
                        competing.cancel()
                        await asyncio.gather(competing, return_exceptions=True)

                assert stale.status_code == 409
                assert stale.json()["detail"] == "agent_role_changed"
                invalid = await client.patch(path, params=params, json=body)
                assert invalid.status_code == 400
                assert invalid.json()["detail"] == "invalid_agent_status_transition"

            current = await registry.get_agent_role(company_id=company_id, agent_id=agent_id)
            assert current is not None
            assert current.status == "terminated"


async def _seed_agent(
    session: AsyncSession,
    *,
    company_id: str,
    agent_id: str,
    command: list[str],
    permissions: list[str] | None = None,
    ceiling: float = 0,
    approval_required: bool = False,
) -> tuple[AgentRole, WorkItem | None]:
    stores = ControlPlaneStores(session)
    if await stores.companies.get_company(CompanyId(company_id)) is None:
        await stores.companies.create_company(
            CompanyContext(company_id=company_id, name=f"Company {company_id}")
        )
    agent = await stores.agent_registry.create_agent_role(
        AgentRole(
            company_id=company_id,
            agent_id=agent_id,
            display_name="Governance Test Agent",
            adapter_type="process",
            permissions=permissions
            if permissions is not None
            else ["work.execute", "adapter:process", "tool:wakeup"],
            adapter_config={
                "command": command,
                "timeout_sec": 10,
                "max_cost_usd": ceiling,
            },
        )
    )
    work_item = None
    if approval_required:
        work_item = await stores.work_items.create_work_item(
            WorkItem(
                company_id=company_id,
                title="Sensitive work item",
                status=WorkItemStatus.READY,
                owner_agent_id=agent_id,
                approval_required=True,
            )
        )
    await session.flush()
    return agent, work_item


def _enable_process(monkeypatch: pytest.MonkeyPatch, agent_id: str) -> None:
    monkeypatch.setattr(
        "shared.control_plane.agent_runner.settings.control_plane_local_adapter_enabled",
        True,
    )
    monkeypatch.setattr(
        "shared.control_plane.agent_runner.settings.control_plane_local_adapter_allowlist",
        f"process:{agent_id}",
    )


def _append_marker_command(marker: str) -> list[str]:
    source = (
        "import json,sys; json.load(sys.stdin); "
        f"open({marker!r}, 'a', encoding='utf-8').write('effect\\n'); print('ok')"
    )
    return [sys.executable, "-c", source]


def test_manual_wake_keys_keep_company_and_work_item_scopes_separate() -> None:
    requests = [
        ("acme", "west:daily"),
        ("acme:west", "daily"),
        ("acme", "west/daily"),
        ("acme/west", "daily"),
        ("acme%2Fwest", "daily"),
    ]
    manual = {
        execution_identifier(company, key, namespace="manual_wakeup") for company, key in requests
    }
    assert len(manual) == len(requests)
    assert execution_identifier("manual_wakeup:acme", "west:daily") not in manual


@pytest.mark.asyncio
async def test_guarded_dispatch_requires_work_and_governance(
    execution_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with execution_session_factory() as session:
        agent, _ = await _seed_agent(
            session, company_id="cmp_guard", agent_id="guard", command=["unused"],
        )
        with pytest.raises(AgentWakeupError, match="execution_governance_unavailable") as absent:
            await ControlPlaneAgentRunner(repo=object()).wake(
                agent, work_item_id="work", require_open_work_item=True,
            )
        assert absent.value.status_code == 503
        with pytest.raises(ExecutionDenied, match="work_item_not_found") as missing:
            await SqlAlchemyExecutionGovernanceStore(session).claim(
                agent, run_id="run", payload={}, work_item_id=None, goal_id=None,
                actor_id="operator", idempotency_key="guard", require_open_work_item=True,
            )
        assert missing.value.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("scheduled_heartbeat", [False, True], ids=["work-item", "heartbeat"])
async def test_approval_required_rolls_back_when_denial_audit_fails(
    execution_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    scheduled_heartbeat: bool,
) -> None:
    company_id, agent_id = CompanyId("cmp_approval_atomic"), AgentRoleId("review-runner")
    async with execution_session_factory() as session:
        agent, work = await _seed_agent(
            session, company_id=company_id, agent_id=agent_id,
            command=["unused"], approval_required=not scheduled_heartbeat,
        )
        if scheduled_heartbeat:
            agent = await ControlPlaneStores(session).agent_registry.update_agent_role(
                company_id=company_id,
                agent_id=agent_id,
                values={
                    "adapter_config": {
                        **agent.adapter_config,
                        "heartbeat_enabled": True,
                        "heartbeat_interval_seconds": 60,
                    },
                    "escalation_policy": {"approval_required": True},
                },
            )
            key, payload = heartbeat_slot(agent_id, 60, datetime.now(UTC))
        else:
            key, payload = "work-approval", {
                "work_item": {"owner_agent_id": agent_id, "owner_user_id": None},
            }
        assert agent is not None
        await session.execute(text("""
            CREATE TRIGGER reject_denial_audit
            BEFORE INSERT ON control_plane_audit_events
            WHEN NEW.action = 'execution.denied'
            BEGIN
                SELECT RAISE(ABORT, 'denial audit unavailable');
            END
        """))
        await session.commit()

    async def unexpected_dispatch(*args, **kwargs):
        pytest.fail("A refused execution dispatched an adapter")

    monkeypatch.setattr(ControlPlaneAgentRunner, "_execute_adapter", unexpected_dispatch)
    work_id = work.work_item_id if work is not None else None

    async def wake(session: AsyncSession) -> None:
        await ControlPlaneAgentRunner(ControlPlaneStores(session).agent_operations).wake(
            agent, input_payload=payload, work_item_id=work_id, idempotency_key=key,
            trigger=SCHEDULED_HEARTBEAT if scheduled_heartbeat else "work_item_run",
            scheduled_heartbeat=scheduled_heartbeat, require_open_work_item=not scheduled_heartbeat,
        )

    async def assert_not_dispatched(session: AsyncSession) -> None:
        for table in (AgentRunTable, ExecutionLeaseTable, ExecutionReservationTable):
            assert await session.scalar(select(table)) is None

    async with execution_session_factory() as session:
        with pytest.raises(IntegrityError, match="denial audit unavailable"):
            await wake(session)
        await session.rollback()

    async with execution_session_factory() as reader:
        stores = ControlPlaneStores(reader)
        assert await stores.approvals.list_approvals(company_id=company_id) == []
        assert await stores.audit_events.list_audit_events(company_id=company_id) == []
        assert await stores.event_outbox.list_pending() == []
        assert (await reader.get(AgentRoleTable, agent.role_id)).heartbeat_approval_id is None
        if work_id is not None:
            assert (await reader.get(WorkItemTable, work_id)).status == WorkItemStatus.READY
        await assert_not_dispatched(reader)
        await reader.execute(text("DROP TRIGGER reject_denial_audit"))
        await reader.commit()

    async with execution_session_factory() as session:
        with pytest.raises(AgentWakeupError, match="execution_approval_required") as refusal:
            await wake(session)
        assert refusal.value.status_code == 403

    async with execution_session_factory() as reader:
        stores = ControlPlaneStores(reader)
        (approval,) = await stores.approvals.list_approvals(company_id=company_id)
        assert (approval.status, approval.work_item_id, approval.run_id) == (
            ApprovalStatus.PENDING, work_id, None,
        )
        assert approval.metadata["execution_key"] == key
        assert (await reader.get(AgentRoleTable, agent.role_id)).heartbeat_approval_id == (
            approval.approval_id if scheduled_heartbeat else None
        )
        if work_id is not None:
            assert (await reader.get(WorkItemTable, work_id)).status == WorkItemStatus.AWAITING_APPROVAL
        events = [EventTypes.WORK_ITEM_UPDATED] if work_id is not None else []
        assert [event.event_type for event in await stores.event_outbox.list_pending()] == events
        audits = await stores.audit_events.list_audit_events(company_id=company_id)
        assert sorted(audit.action for audit in audits) == ["execution.approval_required", "execution.denied", *events]
        await assert_not_dispatched(reader)


@pytest.mark.asyncio
@pytest.mark.parametrize("require_open", [False, True])
async def test_bound_approval_survives_session_restart_and_allows_same_intent(
    execution_session_factory: async_sessionmaker[AsyncSession],
    require_open: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    company_id = "cmp_exec_approval_restart"
    agent_id = "approval-runner"
    marker = str(tmp_path / "effects.txt")
    _enable_process(monkeypatch, agent_id)
    async with execution_session_factory() as session:
        agent, work = await _seed_agent(
            session,
            company_id=company_id,
            agent_id=agent_id,
            command=_append_marker_command(marker),
            approval_required=True,
        )
        assert work is not None
        runner = ControlPlaneAgentRunner(ControlPlaneStores(session).agent_operations)
        with pytest.raises(AgentWakeupError, match="execution_approval_required"):
            await runner.wake(
                agent,
                input_payload={"task": "publish report"},
                actor_id="human:operator",
                work_item_id=work.work_item_id,
                require_open_work_item=require_open,
                idempotency_key="approval-restart-key",
            )

    async with execution_session_factory() as session:
        stores = ControlPlaneStores(session)
        approvals = await stores.approvals.list_approvals(company_id=CompanyId(company_id))
        assert len(approvals) == 1
        approval = approvals[0]
        assert approval.status == ApprovalStatus.PENDING.value
        assert approval.metadata["execution_intent_hash"]
        await ApprovalGate(stores.approvals).approve(
            approval.approval_id,
            resolved_by="human:board",
        )
        await session.commit()

    async with execution_session_factory() as session:
        reloaded_agent = await ControlPlaneStores(session).agent_registry.get_agent_role(
            company_id=CompanyId(company_id),
            agent_id=AgentRoleId(agent_id),
        )
        assert reloaded_agent is not None
        assert work is not None
        result = await ControlPlaneAgentRunner(ControlPlaneStores(session).agent_operations).wake(
            reloaded_agent,
            input_payload={"task": "publish report"},
            actor_id="human:operator",
            work_item_id=work.work_item_id,
            require_open_work_item=require_open,
            idempotency_key="approval-restart-key",
        )
        assert result.output["status"] == "ok"

    with open(marker, encoding="utf-8") as marker_file:
        assert marker_file.read().splitlines() == ["effect"]


@pytest.mark.asyncio
async def test_approved_intent_does_not_authorize_changed_adapter_configuration(
    execution_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    company_id = "cmp_exec_approval_changed"
    agent_id = "changed-config-runner"
    marker = str(tmp_path / "effects.txt")
    _enable_process(monkeypatch, agent_id)
    async with execution_session_factory() as session:
        agent, work = await _seed_agent(
            session,
            company_id=company_id,
            agent_id=agent_id,
            command=_append_marker_command(marker),
            approval_required=True,
        )
        assert work is not None
        runner = ControlPlaneAgentRunner(ControlPlaneStores(session).agent_operations)
        with pytest.raises(AgentWakeupError, match="execution_approval_required"):
            await runner.wake(
                agent,
                input_payload={"task": "publish report"},
                actor_id="human:operator",
                work_item_id=work.work_item_id,
                idempotency_key="approval-config-key",
            )
        approvals = await ControlPlaneStores(session).approvals.list_approvals(
            company_id=CompanyId(company_id)
        )
        await ApprovalGate(ControlPlaneStores(session).approvals).approve(
            approvals[0].approval_id,
            resolved_by="human:board",
        )
        await session.commit()

    async with execution_session_factory() as session:
        stores = ControlPlaneStores(session)
        await stores.agent_registry.update_agent_role(
            company_id=CompanyId(company_id),
            agent_id=AgentRoleId(agent_id),
            values={
                "adapter_config": {
                    "command": _append_marker_command(marker),
                    "timeout_sec": 10,
                    "max_cost_usd": 0.1,
                }
            },
        )
        changed_agent = await stores.agent_registry.get_agent_role(
            company_id=CompanyId(company_id),
            agent_id=AgentRoleId(agent_id),
        )
        assert changed_agent is not None
        with pytest.raises(AgentWakeupError, match="execution_approval_required"):
            await ControlPlaneAgentRunner(stores.agent_operations).wake(
                changed_agent,
                input_payload={"task": "publish report"},
                actor_id="human:operator",
                work_item_id=work.work_item_id,
                idempotency_key="approval-config-key",
            )
        approvals = await stores.approvals.list_approvals(company_id=CompanyId(company_id))
        assert sorted(approval.status for approval in approvals) == [
            ApprovalStatus.APPROVED.value,
            ApprovalStatus.PENDING.value,
        ]
        runs = await stores.agent_runs.list_agent_runs(
            company_id=CompanyId(company_id), agent_id=agent_id
        )
        assert runs == []

    assert not os.path.exists(marker)


@pytest.mark.asyncio
async def test_denied_permission_does_not_invoke_external_executor(
    execution_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    company_id = "cmp_exec_denied"
    agent_id = "denied-runner"
    marker = str(tmp_path / "effects.txt")
    _enable_process(monkeypatch, agent_id)
    async with execution_session_factory() as session:
        agent, _ = await _seed_agent(
            session,
            company_id=CompanyId(company_id),
            agent_id=agent_id,
            command=_append_marker_command(marker),
            permissions=[],
        )
        runner = ControlPlaneAgentRunner(ControlPlaneStores(session).agent_operations)
        with pytest.raises(AgentWakeupError, match="execution_permission_denied"):
            await runner.wake(agent, input_payload={"task": "run"})
        runs = await ControlPlaneStores(session).agent_runs.list_agent_runs(
            company_id=CompanyId(company_id),
            agent_id=agent_id,
        )
        assert runs == []

    assert not os.path.exists(marker)


@pytest.mark.asyncio
async def test_duplicate_execution_replays_one_effect_and_changed_intent_conflicts(
    execution_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    company_id = "cmp_exec_idempotent"
    agent_id = "idempotent-runner"
    marker = str(tmp_path / "effects.txt")
    _enable_process(monkeypatch, agent_id)
    async with execution_session_factory() as session:
        agent, _ = await _seed_agent(
            session,
            company_id=CompanyId(company_id),
            agent_id=agent_id,
            command=_append_marker_command(marker),
        )
        runner = ControlPlaneAgentRunner(ControlPlaneStores(session).agent_operations)
        first = await runner.wake(
            agent,
            input_payload={"task": "same"},
            actor_id="human:operator",
            idempotency_key="same-execution-key",
        )
        duplicate = await runner.wake(
            agent,
            input_payload={"task": "same"},
            actor_id="human:operator",
            idempotency_key="same-execution-key",
        )
        assert duplicate.run_id == first.run_id
        assert duplicate.output == first.output
        with pytest.raises(AgentWakeupError, match="idempotency_key_conflict"):
            await runner.wake(
                agent,
                input_payload={"task": "changed"},
                actor_id="human:operator",
                idempotency_key="same-execution-key",
            )
        runs = await ControlPlaneStores(session).agent_runs.list_agent_runs(
            company_id=CompanyId(company_id),
            agent_id=agent_id,
        )
        assert len(runs) == 1

    with open(marker, encoding="utf-8") as marker_file:
        assert marker_file.read().splitlines() == ["effect"]


def _terminal_replay_cases():
    completion = {"event_type": EventTypes.AGENT_WAKEUP_COMPLETED}
    yield None, {}, None
    yield completion, {}, None
    yield {**completion, "payload": {"status": "succeeded"}}, {}, None
    yield {"payload": {"output": {}}}, {}, None

    invalid = [None, True, False, 123, 0, "", ["invalid"], []]
    for value in [*invalid, "invalid"]:
        yield {"payload": value}, None, None
        yield {"payload": {"output": value}}, None, None

    output = {"summary": "Historical output", "items": [False, 2, None]}
    evidence = "art_historical"
    for kind in (completion, {"event_type": EventTypes.AGENT_RUN_SUCCEEDED}, {}):
        event = {**kind, "payload": {"output": output}}
        yield event, output, None
        for metadata in [*invalid, "invalid", {"trace_id": "trace-old"}]:
            yield {**event, "metadata": metadata}, output, None
        for value in [*invalid, " \t", {"artifact": evidence}]:
            yield {**event, "metadata": {"evidence_artifact_id": value}}, output, None
        linked = {**event, "metadata": {"evidence_artifact_id": evidence}}
        yield linked, output, evidence if kind == completion else None


@pytest.mark.asyncio
async def test_terminal_replay_validates_historical_output_without_repeating_effects(
    execution_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    company_id = CompanyId("cmp_exec_legacy_replay")
    agent_id = "legacy-replay-runner"
    marker = tmp_path / "effects.txt"
    wakeup = {
        "input_payload": {"task": "same"},
        "actor_id": "human:operator",
        "idempotency_key": "legacy-execution-key",
    }
    _enable_process(monkeypatch, agent_id)
    async with execution_session_factory() as session:
        agent, _ = await _seed_agent(
            session,
            company_id=company_id,
            agent_id=agent_id,
            command=_append_marker_command(str(marker)),
        )
        runner = ControlPlaneAgentRunner(ControlPlaneStores(session).agent_operations)
        first = await runner.wake(agent, **wakeup)
        assert first.evidence_artifact_id
        run = await session.get(AgentRunTable, first.run_id)
        assert run is not None
        assert run.status == AgentRunStatus.SUCCEEDED
        original_history = run.output_events
        assert original_history
        await session.commit()

    for event_fields, expected_output, expected_evidence in _terminal_replay_cases():
        case = repr(event_fields)
        history = [] if event_fields is None else [*original_history, event_fields]
        async with execution_session_factory.begin() as session:
            run = await session.get(AgentRunTable, first.run_id)
            assert run is not None, case
            run.output_events = history

        async with execution_session_factory() as session:
            runner = ControlPlaneAgentRunner(ControlPlaneStores(session).agent_operations)
            try:
                replay = await runner.wake(agent, **wakeup)
            except AgentWakeupError as error:
                assert expected_output is None, case
                assert str(error) == "execution_recovery_required", case
                assert error.status_code == 409 and error.replay, case
            except Exception as error:
                error.add_note(case)
                raise
            else:
                assert expected_output is not None, case
                assert replay.replay and replay.run_id == first.run_id, case
                assert replay.output == expected_output, case
                assert replay.evidence_artifact_id == expected_evidence, case

        async with execution_session_factory() as session:
            runs = await ControlPlaneStores(session).agent_runs.list_agent_runs(company_id=company_id)
            assert len(runs) == 1, case
            persisted = runs[0]
            assert persisted.run_id == first.run_id, case
            assert persisted.status == AgentRunStatus.SUCCEEDED, case
            assert persisted.output_events == history, case

        assert marker.read_text(encoding="utf-8").splitlines() == ["effect"], case


@pytest.mark.asyncio
async def test_failed_attempt_is_charged_the_reserved_cost_ceiling(
    execution_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    company_id = "cmp_exec_failed_charge"
    agent_id = "failure-charge-runner"
    _enable_process(monkeypatch, agent_id)
    async with execution_session_factory() as session:
        stores = ControlPlaneStores(session)
        await stores.companies.create_company(
            CompanyContext(company_id=company_id, name="Failed Charge")
        )
        policy = await stores.budgets.create_budget_policy(
            BudgetPolicy(
                company_id=company_id,
                scope=BudgetScope.COMPANY,
                period=BudgetPeriod.DAILY,
                limit_usd=1.0,
            )
        )
        agent, _ = await _seed_agent(
            session,
            company_id=CompanyId(company_id),
            agent_id=agent_id,
            command=[sys.executable, "-c", "raise SystemExit(7)"],
            ceiling=0.3,
        )
        assert policy.budget_id
        runner = ControlPlaneAgentRunner(stores.agent_operations)
        with pytest.raises(AgentWakeupError, match="local_adapter_failed"):
            await runner.wake(agent, input_payload={"task": "fail"})
        usage = await stores.budgets.list_budget_usage(
            company_id=CompanyId(company_id),
            budget_id=BudgetPolicyId(policy.budget_id),
        )
        assert len(usage) == 1
        assert usage[0].cost_usd == pytest.approx(0.3)
        assert usage[0].metadata["failed_attempt"] is True
        assert usage[0].metadata["charged_ceiling"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter", ["http", "process"])
@pytest.mark.parametrize(
    ("reported_cost", "estimated", "settled_cost"),
    [
        pytest.param(0.02, False, 0.02, id="measured-below-ceiling"),
        pytest.param(0.2, False, 0.2, id="measured-above-ceiling"),
        pytest.param(0.0, False, 0.0, id="measured-zero"),
        pytest.param(0.02, True, 0.1, id="estimated-below-ceiling"),
        pytest.param(0.2, True, 0.2, id="estimated-above-ceiling"),
        pytest.param(True, False, None, id="cost-true"),
        pytest.param(False, False, None, id="cost-false"),
        pytest.param("0.02", False, None, id="cost-string"),
        pytest.param(0.02, "false", None, id="estimate-string"),
    ],
)
async def test_failed_v1_executor_results_settle_reported_cost(
    execution_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    adapter: str,
    reported_cost: float | bool | str,
    estimated: bool | str,
    settled_cost: float | None,
) -> None:
    company_id = CompanyId("cmp_failed_executor_cost")
    agent_id = AgentRoleId("failed-executor-cost")
    ceiling = 0.1
    body = {
        "schema_version": "1.0",
        "status": "failed",
        "summary": "The executor did not finish the task",
        "cost_usd": reported_cost,
        "cost_is_estimate": estimated,
    }
    if adapter == "http":
        base_url = "http://agent.test"
        monkeypatch.setattr(settings, "control_plane_http_adapter_allowlist", base_url)
        monkeypatch.setattr(settings, "internal_service_key", "")

        def respond(request: Request) -> Response:
            assert request.headers["X-Executor-Contract"] == "1.0"
            return Response(200, json=body)

        monkeypatch.setattr(
            "shared.control_plane.agent_runner.httpx.AsyncClient",
            partial(AsyncClient, transport=MockTransport(respond)),
        )
        transport_config = {"base_url": base_url}
    else:
        _enable_process(monkeypatch, agent_id)
        transport_config = {"command": [sys.executable, "-c", f"print({json.dumps(body)!r})"]}

    async with execution_session_factory() as session:
        stores = ControlPlaneStores(session)
        await stores.companies.create_company(CompanyContext(company_id=company_id, name="Billing"))
        company_policy = await stores.budgets.create_budget_policy(
            BudgetPolicy(
                company_id=company_id,
                scope=BudgetScope.COMPANY,
                period=BudgetPeriod.TOTAL,
                limit_usd=0.25,
            )
        )
        agent_policy = await stores.budgets.create_budget_policy(
            BudgetPolicy(
                company_id=company_id,
                scope=BudgetScope.AGENT,
                scope_id=agent_id,
                period=BudgetPeriod.TOTAL,
                limit_usd=1.0,
            )
        )
        agent = await stores.agent_registry.create_agent_role(
            AgentRole(
                company_id=company_id,
                agent_id=agent_id,
                display_name="Failure Cost Runner",
                adapter_type=adapter,
                permissions=["work.execute", f"adapter:{adapter}", "tool:wakeup"],
                adapter_config={
                    **transport_config, "contract_version": "1.0", "max_cost_usd": ceiling
                },
            )
        )
        runner = ControlPlaneAgentRunner(stores.agent_operations)
        with pytest.raises(AgentWakeupError) as failure:
            await runner.wake(agent, idempotency_key="failed-execution")
        await session.commit()

    async with execution_session_factory() as session:
        stores = ControlPlaneStores(session)
        expected_budgets = {company_policy.budget_id, agent_policy.budget_id}
        if settled_cost is None and adapter == "http":
            assert failure.value.status_code == 409
            assert failure.value.detail == "executor_contract_invalid"
            assert failure.value.error_category == "uncertain_effects"
            (run,) = await stores.agent_runs.list_agent_runs(company_id=company_id)
            assert run.status == "running"
            assert await stores.budgets.list_budget_usage(company_id=company_id) == []
            lease = await session.scalar(
                select(ExecutionLeaseTable).where(ExecutionLeaseTable.run_id == run.run_id)
            )
            assert lease is not None
            assert lease.state == "recovery_required"
            reservations = (
                await session.scalars(
                    select(ExecutionReservationTable).where(
                        ExecutionReservationTable.execution_id == lease.execution_id
                    )
                )
            ).all()
            assert {reservation.budget_id for reservation in reservations} == expected_budgets
            for reservation in reservations:
                assert reservation.state == "reserved"
                assert float(reservation.amount_usd) == pytest.approx(ceiling)
            return

        assert failure.value.status_code == 502
        charge_estimated = settled_cost is None or estimated is True
        if settled_cost is None:
            assert failure.value.detail == "executor_contract_invalid"
            assert failure.value.error_category == "wakeup_error"
            settled_cost = ceiling
        elif settled_cost > ceiling:
            runner = ControlPlaneAgentRunner(stores.agent_operations)
            with pytest.raises(AgentWakeupError, match="execution_budget_exceeded") as denied:
                await runner.wake(agent, idempotency_key="next-execution")
            assert denied.value.status_code == 403
            assert failure.value.detail == "executor_cost_ceiling_exceeded"
            assert failure.value.error_category == "executor_contract"
        else:
            assert failure.value.detail == f"{adapter}_executor_failed"
            assert failure.value.error_category == "wakeup_error"

        (run,) = await stores.agent_runs.list_agent_runs(company_id=company_id)
        assert run.status == "failed"
        assert run.error_message == failure.value.detail
        assert run.cost_usd == pytest.approx(settled_cost)
        assert run.metadata["cost_is_estimate"] is charge_estimated

        charges = await stores.budgets.list_budget_usage(company_id=company_id)
        assert len(charges) == 2
        assert {charge.budget_id for charge in charges} == expected_budgets
        for charge in charges:
            assert charge.run_id == run.run_id
            assert charge.cost_usd == pytest.approx(settled_cost)
            assert charge.metadata["failed_attempt"] is True
            assert charge.metadata["charged_ceiling"] is charge_estimated

        costs = (await stores.operating_metrics.get_metrics(company_id))["costs"]
        assert costs["failed_run_reported_cost_usd"] == pytest.approx(settled_cost)
        assert costs["failed_run_budget_charges_usd"] == pytest.approx(settled_cost)
        assert costs["charged_ceiling_usd_total"] == pytest.approx(
            settled_cost if charge_estimated else 0.0
        )
        assert costs["charged_ceiling_charge_count"] == int(charge_estimated)


@pytest.mark.asyncio
async def test_http_executor_overspend_is_charged_and_run_fails(
    execution_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    company_id = "cmp_exec_http_overspend"
    agent_id = "http-overspend-runner"
    async with execution_session_factory() as session:
        stores = ControlPlaneStores(session)
        await stores.companies.create_company(
            CompanyContext(company_id=company_id, name="HTTP Overspend")
        )
        await stores.budgets.create_budget_policy(
            BudgetPolicy(
                company_id=company_id,
                scope=BudgetScope.COMPANY,
                period=BudgetPeriod.DAILY,
                limit_usd=1.0,
            )
        )
        agent = await stores.agent_registry.create_agent_role(
            AgentRole(
                company_id=company_id,
                agent_id=agent_id,
                display_name="HTTP Overspend Runner",
                adapter_type="http",
                permissions=["work.execute", "adapter:http", "tool:wakeup"],
                adapter_config={
                    "base_url": "http://agent.test",
                    "contract_version": "1.0",
                    "max_cost_usd": 0.1,
                },
            )
        )

        async def report_http_result(_runner, _config, _request):
            return {
                "status": "ok",
                "adapter": "http",
                "cost_usd": 0.2,
                "summary": "completed but exceeded the declared ceiling",
                "response": {"done": True},
                "artifact_references": [],
            }

        monkeypatch.setattr(ControlPlaneAgentRunner, "_execute_http", report_http_result)
        runner = ControlPlaneAgentRunner(stores.agent_operations)
        with pytest.raises(AgentWakeupError, match="executor_cost_ceiling_exceeded") as failure:
            await runner.wake(agent, input_payload={"task": "run within ceiling"})

        runs = await stores.agent_operations.list_agent_runs(
            company_id=CompanyId(company_id), agent_id=agent_id
        )
        assert len(runs) == 1
        assert runs[0].status == "failed"
        usage = await stores.agent_operations.list_budget_usage(
            company_id=CompanyId(company_id), run_id=runs[0].run_id
        )
        assert len(usage) == 1
        assert usage[0].cost_usd == pytest.approx(0.2)
        assert usage[0].metadata["failed_attempt"] is True
        assert failure.value.error_category == "executor_contract"


@pytest.mark.asyncio
async def test_uncertain_http_handoff_holds_reservation_until_recovery_then_allows_retry(
    execution_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    company_id = "cmp_exec_http_uncertain"
    agent_id = "http-uncertain-runner"
    work_item_id = None
    async with execution_session_factory() as session:
        stores = ControlPlaneStores(session)
        await stores.companies.create_company(
            CompanyContext(company_id=company_id, name="Uncertain HTTP Handoff")
        )
        policy = await stores.budgets.create_budget_policy(
            BudgetPolicy(
                company_id=company_id,
                scope=BudgetScope.COMPANY,
                period=BudgetPeriod.DAILY,
                limit_usd=1.0,
            )
        )
        agent = await stores.agent_registry.create_agent_role(
            AgentRole(
                company_id=company_id,
                agent_id=agent_id,
                display_name="HTTP Uncertain Runner",
                adapter_type="http",
                permissions=["work.execute", "adapter:http", "tool:wakeup"],
                adapter_config={
                    "base_url": "http://agent.test",
                    "contract_version": "1.0",
                    "max_cost_usd": 0.3,
                },
            )
        )
        work = await stores.work_items.create_work_item(
            WorkItem(
                company_id=company_id,
                title="Work whose HTTP effect is uncertain",
                status=WorkItemStatus.READY,
                owner_agent_id=agent_id,
            )
        )
        work_item_id = work.work_item_id

        call_count = 0

        async def uncertain_then_succeed(_runner, _config, _request):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise AgentWakeupError(
                    "executor_effects_uncertain",
                    status_code=409,
                    error_category="uncertain_effects",
                )
            return {
                "status": "ok",
                "adapter": "http",
                "cost_usd": 0.1,
                "summary": "Completed after operator recovery",
                "response": {"result": "reviewed retry"},
                "artifact_references": [],
            }

        monkeypatch.setattr(ControlPlaneAgentRunner, "_execute_http", uncertain_then_succeed)
        runner = ControlPlaneAgentRunner(stores.agent_operations)
        with pytest.raises(AgentWakeupError, match="executor_effects_uncertain") as failure:
            await runner.wake(
                agent,
                input_payload={"task": "perform external action"},
                actor_id="human:operator",
                work_item_id=work_item_id,
                idempotency_key="http-uncertain-first-attempt",
            )
        assert failure.value.error_category == "uncertain_effects"
        first_run = (
            await stores.agent_operations.list_agent_runs(
                company_id=CompanyId(company_id), agent_id=agent_id
            )
        )[0]
        lease = await session.scalar(
            select(ExecutionLeaseTable).where(ExecutionLeaseTable.run_id == first_run.run_id)
        )
        reservation = await session.scalar(
            select(ExecutionReservationTable).where(
                ExecutionReservationTable.execution_id == lease.execution_id
            )
        )
        assert first_run.status == "running"
        assert lease.state == "recovery_required"
        assert reservation.state == "reserved"
        assert float(reservation.amount_usd) == pytest.approx(0.3)
        assert (
            await stores.agent_operations.list_budget_usage(
                company_id=CompanyId(company_id), run_id=first_run.run_id
            )
            == []
        )
        await session.commit()

    async with execution_session_factory() as session:
        stores = ControlPlaneStores(session)
        recovered = await SqlAlchemyExecutionGovernanceStore(session).recover(
            run_id=first_run.run_id,
            company_id=company_id,
            reason="Receiver state checked; retry is safe after operator review.",
            actor_id="human:board",
        )
        await session.commit()
        assert recovered["state"] == "failed"
        reconciled = await stores.agent_runs.get_agent_run(AgentRunId(first_run.run_id))
        assert reconciled is not None
        assert reconciled.status == "failed"
        assert reconciled.error_category == "operator_reconciled_abandoned_execution"
        usage = await stores.agent_operations.list_budget_usage(
            company_id=CompanyId(company_id), run_id=first_run.run_id
        )
        assert len(usage) == 1
        assert usage[0].cost_usd == pytest.approx(0.3)
        assert usage[0].metadata["charged_ceiling"] is True

    async with execution_session_factory() as session:
        stores = ControlPlaneStores(session)
        retry_agent = await stores.agent_registry.get_agent_role(
            company_id=CompanyId(company_id), agent_id=AgentRoleId(agent_id)
        )
        assert retry_agent is not None
        retried = await ControlPlaneAgentRunner(stores.agent_operations).wake(
            retry_agent,
            input_payload={"task": "perform external action"},
            actor_id="human:operator",
            work_item_id=work_item_id,
            idempotency_key="http-uncertain-reviewed-retry",
        )
        assert retried.output["status"] == "ok"
        all_usage = await stores.agent_operations.list_budget_usage(
            company_id=CompanyId(company_id),
            limit=10,
        )
        assert sorted(row.cost_usd for row in all_usage) == [0.1, 0.3]
        reservations = (
            await session.scalars(
                select(ExecutionReservationTable).where(
                    ExecutionReservationTable.budget_id == policy.budget_id
                )
            )
        ).all()
        assert len(reservations) == 2
        assert {row.state for row in reservations} == {"settled"}


@pytest.mark.asyncio
async def test_budget_window_ignores_prior_period_usage_for_current_reservation(
    execution_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    company_id = "cmp_exec_period_window"
    agent_id = "period-window-runner"
    _enable_process(monkeypatch, agent_id)
    async with execution_session_factory() as session:
        stores = ControlPlaneStores(session)
        await stores.companies.create_company(
            CompanyContext(company_id=company_id, name="Period Window")
        )
        policy = await stores.budgets.create_budget_policy(
            BudgetPolicy(
                company_id=company_id,
                scope=BudgetScope.COMPANY,
                period=BudgetPeriod.DAILY,
                limit_usd=0.5,
            )
        )
        # Record yesterday's spend; today's ceiling should still fit the daily limit.
        await stores.budgets.record_budget_usage(
            BudgetUsage(
                company_id=company_id,
                budget_id=policy.budget_id,
                cost_usd=5.0,
                model="prior-day",
                created_at=datetime.now(UTC) - timedelta(days=2),
            )
        )
        agent, _ = await _seed_agent(
            session,
            company_id=CompanyId(company_id),
            agent_id=agent_id,
            command=[sys.executable, "-c", "print('ok')"],
            ceiling=0.5,
        )
        result = await ControlPlaneAgentRunner(stores.agent_operations).wake(
            agent,
            input_payload={"task": "current period"},
        )
        assert result.output["status"] == "ok"
        usage = await stores.budgets.list_budget_usage(
            company_id=CompanyId(company_id),
            budget_id=BudgetPolicyId(policy.budget_id),
        )
        assert sorted(item.cost_usd for item in usage) == [0.5, 5.0]


_exact_budget_cases = pytest.mark.parametrize(
    ("charges", "limit", "ceiling", "held", "allowed"),
    [
        pytest.param((0.1, 0.2), 0.4, 0.1, 0, True, id="decimal-equality"),
        pytest.param((0.1, 0.2, 0.3), 0.7, 0.1, 0, True, id="forward-equality"),
        pytest.param((0.3, 0.2, 0.1), 0.7, 0.1, 0, True, id="reverse-equality"),
        pytest.param((0.01,) * 13, 0.22999999999999998, 0.1, 0, False, id="tiny-overrun"),
        pytest.param((0.01,) * 13, 0.23000000000000004, 0.1, 0, True, id="tiny-headroom"),
        pytest.param((0.0000004,), 0.0000024, 0.000001, 0.000001, True, id="fine-usage-equality"),
        pytest.param(
            (0.0000004,), 0.0000023999999999999995, 0.000001, 0.000001, False,
            id="fine-usage-overrun",
        ),
        pytest.param((0.9, 5e-324), 1.0, 0.1, 0, False, id="subnormal-overrun"),
    ],
)


async def _assert_exact_budget_claim(
    factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    charges: tuple[float, ...],
    limit: float,
    ceiling: float,
    held: float,
    allowed: bool,
) -> None:
    company_id = "cmp_exec_exact_budget"
    actor_id = "human:operator"
    agent_id, claim_key = "exact-budget-runner", "exact-budget-claim"
    command = [sys.executable, "-c", "pass"]
    dispatches = 0

    async def execute(*args, **kwargs):
        nonlocal dispatches
        dispatches += 1
        return {"summary": "Budget test", "cost_usd": ceiling}

    monkeypatch.setattr(ControlPlaneAgentRunner, "_execute_adapter", execute)
    async with factory() as session:
        stores = ControlPlaneStores(session)
        agent, _ = await _seed_agent(
            session, company_id=company_id, agent_id=agent_id, command=command, ceiling=ceiling,
        )
        # The target passes this policy before it reaches the company limit.
        agent_policy = await stores.budgets.create_budget_policy(
            BudgetPolicy(
                budget_id="budget_exact_agent", company_id=company_id, scope=BudgetScope.AGENT,
                scope_id=agent_id, period=BudgetPeriod.MONTHLY, limit_usd=1,
            )
        )
        company_policy = await stores.budgets.create_budget_policy(
            BudgetPolicy(
                budget_id="budget_exact_company", company_id=company_id, scope=BudgetScope.COMPANY,
                period=BudgetPeriod.MONTHLY, limit_usd=limit,
            )
        )
        await stores.budgets.record_budget_usage(
            BudgetUsage(
                company_id=company_id, budget_id=company_policy.budget_id, cost_usd=1,
                model="tool:prior-period", created_at=datetime.now(UTC) - timedelta(days=32),
            )
        )
        guard = BudgetGuard(SqlAlchemyControlPlaneBudgetGuardStore(session))
        for cost in charges:
            await guard.record_usage(
                company_id=company_id, budget_id=company_policy.budget_id,
                cost_usd=cost, model="tool:budget-test",
            )
        if held:
            holder, _ = await _seed_agent(
                session, company_id=company_id, agent_id="reserve-holder",
                command=command, ceiling=held,
            )
            await SqlAlchemyExecutionGovernanceStore(session).claim(
                holder, run_id="run_budget_holder", payload={}, work_item_id=None, goal_id=None,
                actor_id=actor_id, idempotency_key="reserve-holder",
            )
        await session.commit()

        runner = ControlPlaneAgentRunner(stores.agent_operations)
        if allowed:
            first = await runner.wake(agent, actor_id=actor_id, idempotency_key=claim_key)
            await session.commit()
            replay = await runner.wake(agent, actor_id=actor_id, idempotency_key=claim_key)
            assert (replay.run_id, replay.output) == (first.run_id, first.output)
        else:
            with pytest.raises(AgentWakeupError, match="execution_budget_exceeded") as denial:
                await runner.wake(agent, actor_id=actor_id, idempotency_key=claim_key)
            assert denial.value.status_code == 403
    assert dispatches == int(allowed)

    async with factory() as session:
        stores = ControlPlaneStores(session)
        execution_id = execution_identifier(company_id, claim_key)
        lease = await session.get(ExecutionLeaseTable, execution_id)
        reservations = await session.scalars(
            select(ExecutionReservationTable).where(
                ExecutionReservationTable.execution_id == execution_id,
            )
        )
        target_reservations = {row.budget_id: (row.amount_usd, row.state) for row in reservations}
        runs = await stores.agent_runs.list_agent_runs(company_id=company_id, agent_id=agent_id)
        (audit,) = await stores.audit_events.list_audit_events(
            company_id=company_id, target_type="execution", target_id=f"agent:{agent_id}",
        )
        if allowed:
            assert lease is not None and lease.state == "succeeded"
            assert [(run.run_id, run.status) for run in runs] == [(lease.run_id, "succeeded")]
            assert target_reservations == dict.fromkeys(
                (agent_policy.budget_id, company_policy.budget_id),
                (Decimal(str(ceiling)), "settled"),
            )
            assert audit.action == "execution.claimed"
        else:
            assert lease is None and not target_reservations and not runs
            assert audit.action == "execution.denied"
            assert audit.detail == {"reason": "execution_budget_exceeded", "external_dispatch": False}
        if held:
            holder_id = execution_identifier(company_id, "reserve-holder")
            reservation = await session.get(
                ExecutionReservationTable, (holder_id, company_policy.budget_id),
            )
            assert reservation is not None
            assert (reservation.amount_usd, reservation.state) == (Decimal(str(held)), "reserved")


@pytest.mark.asyncio
@_exact_budget_cases
async def test_sqlite_budget_claim_uses_exact_decimal_sum(
    execution_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    charges: tuple[float, ...],
    limit: float,
    ceiling: float,
    held: float,
    allowed: bool,
) -> None:
    await _assert_exact_budget_claim(
        execution_session_factory, monkeypatch, charges, limit, ceiling, held, allowed,
    )


@pytest.mark.asyncio
@_exact_budget_cases
async def test_postgres_budget_claim_uses_exact_decimal_sum(
    monkeypatch: pytest.MonkeyPatch,
    charges: tuple[float, ...],
    limit: float,
    ceiling: float,
    held: float,
    allowed: bool,
) -> None:
    async with _postgres_schema_factory("test_exact_budget") as factory:
        await _assert_exact_budget_claim(factory, monkeypatch, charges, limit, ceiling, held, allowed)


_budget_window_cases = pytest.mark.parametrize(
    "usage_timezones",
    [
        pytest.param((UTC, UTC), id="utc"),
        pytest.param((timezone(timedelta(hours=-4)), UTC), id="boundary-minus-four"),
        pytest.param((UTC, timezone(timedelta(hours=2))), id="preceding-plus-two"),
    ],
)


async def _assert_budget_windows_and_denial_order(
    factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    usage_timezones: tuple[timezone, timezone],
) -> None:
    now = datetime(2040, 5, 17, 12, 34, 56, tzinfo=UTC)
    boundary_timezone, preceding_timezone = usage_timezones

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr("shared.control_plane.execution_store.datetime", FrozenDateTime)
    monkeypatch.setattr("shared.control_plane.approval_gate.datetime", FrozenDateTime)
    company_id = CompanyId("cmp_exec_budget_batches")
    agent_id, claim_key = "budget-window-runner", "budget-window-claim"
    execution_id = execution_identifier(company_id, claim_key)
    marker = tmp_path / "dispatches.txt"
    _enable_process(monkeypatch, agent_id)
    async with factory() as session:
        stores = ControlPlaneStores(session)
        agent, work = await _seed_agent(
            session, company_id=company_id, agent_id=agent_id,
            command=_append_marker_command(str(marker)), ceiling=0.5, approval_required=True,
        )
        assert work is not None
        # Seed duplicate scopes to exercise the stored policy batch boundary.
        policies = [
            BudgetPolicyTable(
                budget_id=f"budget_window_{index:03d}", company_id=company_id,
                scope="company", period="daily", limit_usd=1,
            )
            for index in range(513)
        ]
        session.add_all(reversed(policies))
        await session.flush()
        windows = [
            ("daily", datetime(2040, 5, 17, tzinfo=UTC)),
            ("monthly", datetime(2040, 5, 1, tzinfo=UTC)),
            ("quarterly", datetime(2040, 4, 1, tzinfo=UTC)),
            ("total", datetime(1970, 1, 1, tzinfo=UTC)),
        ]
        for policy, (period, start) in zip(policies[-4:], windows, strict=True):
            policy.period = period
            preceding = start - timedelta(microseconds=1)
            for cost, created_at in (
                (0.5, start.astimezone(boundary_timezone)),
                (2, preceding.astimezone(preceding_timezone)),
            ):
                await stores.budgets.record_budget_usage(
                    BudgetUsage(
                        company_id=company_id, budget_id=policy.budget_id, cost_usd=cost,
                        model="window-edge", created_at=created_at,
                    )
                )
        wake = partial(
            ControlPlaneAgentRunner(stores.agent_operations).wake, agent,
            actor_id="human:operator", work_item_id=work.work_item_id, idempotency_key=claim_key,
        )
        with pytest.raises(AgentWakeupError, match="execution_approval_required"):
            await wake()
        (approval,) = await stores.approvals.list_approvals(company_id=company_id)
        await ApprovalGate(stores.approvals).approve(approval.approval_id, resolved_by="human:board")
        approved = await stores.approvals.get_approval(approval.approval_id)
        assert approved is not None and approved.status == ApprovalStatus.APPROVED

        async def expect_denial(reason: str) -> None:
            with pytest.raises(AgentWakeupError, match=f"^{reason}$"):
                await wake()
            assert await session.get(ExecutionLeaseTable, execution_id) is None
            assert await session.scalar(select(ExecutionReservationTable).limit(1)) is None
            assert not await stores.agent_runs.list_agent_runs(company_id=company_id, agent_id=agent_id)
            assert await stores.approvals.list_approvals(company_id=company_id) == [approved]

        for policy in policies[-4:]:
            policy.limit_usd = 0.75
            await expect_denial("execution_budget_exceeded")
            policy.limit_usd = 1

        # The total policy starts the second batch.
        monthly, quarterly, total = policies[-3:]
        total.model_allowlist = ["different-model"]
        total.period = "unsupported"
        await expect_denial("execution_model_not_allowed")
        quarterly.limit_usd = 0.75
        await expect_denial("execution_budget_exceeded")
        quarterly.limit_usd = 1
        quarterly.period = "unsupported"
        await expect_denial("unsupported_budget_period")
        monthly.limit_usd = 0.75
        await expect_denial("execution_budget_exceeded")
        monthly.limit_usd = 1
        quarterly.period = "quarterly"
        total.model_allowlist = []
        await expect_denial("unsupported_budget_period")
        total.period = "total"

        assert not marker.exists()
        grouped_reads = dict.fromkeys(
            (
                BudgetUsageTable.__tablename__,
                ExecutionReservationTable.__tablename__,
                BudgetHoldTable.__tablename__,
            ),
            0,
        )
        grouped_statements = 0

        def count_grouped_reads(_conn, _cursor, statement, _params, _context, _executemany):
            nonlocal grouped_statements
            if "GROUP BY" in statement:
                if any(table in statement for table in grouped_reads):
                    grouped_statements += 1
                for table in grouped_reads:
                    if table in statement:
                        grouped_reads[table] += 1

        connection = (await session.connection()).sync_connection
        event.listen(connection, "before_cursor_execute", count_grouped_reads)
        try:
            result = await wake()
        finally:
            event.remove(connection, "before_cursor_execute", count_grouped_reads)

        assert list(grouped_reads.values()) == [2, 2, 2]
        assert grouped_statements == 4
        assert marker.read_text(encoding="utf-8").splitlines() == ["effect"]
        reservation_ids = await session.scalars(
            select(ExecutionReservationTable.budget_id)
            .where(ExecutionReservationTable.execution_id == execution_id)
        )
        assert set(reservation_ids) == {policy.budget_id for policy in policies}
        consumed = await stores.approvals.get_approval(approval.approval_id)
        assert consumed is not None and consumed.run_id == result.run_id
        assert consumed.metadata["consumed_execution_id"] == execution_id


@pytest.mark.asyncio
@_budget_window_cases
async def test_sqlite_budget_claim_checks_windows_and_denial_order(
    execution_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    usage_timezones: tuple[timezone, timezone],
) -> None:
    await _assert_budget_windows_and_denial_order(
        execution_session_factory, monkeypatch, tmp_path, usage_timezones,
    )


@pytest.mark.asyncio
@_budget_window_cases
async def test_postgres_budget_claim_checks_windows_and_denial_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, usage_timezones: tuple[timezone, timezone],
) -> None:
    async with _postgres_schema_factory("test_budget_windows") as factory:
        await _assert_budget_windows_and_denial_order(factory, monkeypatch, tmp_path, usage_timezones)


def _role_with_wakeup_adapter(role: AgentRole, adapter_type: str) -> AgentRole:
    transport = (
        {"command": [sys.executable, "-c", "pass"]}
        if adapter_type == "process"
        else {"base_url": "http://executor.test"}
    )
    return role.model_copy(update={
        "adapter_type": adapter_type,
        "adapter_config": {**transport, "max_cost_usd": 0},
        "permissions": ["work.execute", f"adapter:{adapter_type}", "tool:wakeup"],
    })


async def _checkpoint_wakeup(
    factory: async_sessionmaker[AsyncSession], adapter_type: str
) -> tuple[AgentRole, ExecutionTicket]:
    async with factory() as session:
        stores = ControlPlaneStores(session)
        company = await stores.companies.create_company(
            CompanyContext(company_id="cmp_wakeup_snapshot", name="Wakeup Co")
        )
        role = await stores.agent_registry.create_agent_role(_role_with_wakeup_adapter(
            AgentRole(company_id=company.company_id, agent_id="runner", display_name="Runner"),
            adapter_type,
        ))
        ticket = await stores.executions.claim(
            role, run_id="run_wakeup_snapshot", payload={"task": "Check the workspace"},
            work_item_id=None, goal_id=None, actor_id="human:starter", idempotency_key="wakeup",
        )
        await start_agent_wakeup_run(
            stores.agent_operations, role, input_payload={"task": "Check the workspace"},
            actor_id="human:starter", trace_id="trace-wakeup", goal_id=None, work_item_id=None,
            trigger="manual_wakeup", run_id=ticket.run_id,
        )
        await stores.executions.checkpoint()
        return role, ticket


async def _edit_wakeup_adapter(
    factory: async_sessionmaker[AsyncSession], role: AgentRole, adapter_type: str
) -> None:
    async with factory() as session:
        updated = await update_agent_role_with_audit(
            ControlPlaneStores(session).agent_registry,
            _role_with_wakeup_adapter(role, adapter_type),
            expected_updated_at=role.updated_at,
        )
        assert updated.adapter_type == adapter_type
        await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_type", ["process", "http"])
async def test_sqlite_running_wakeup_persists_adapter_type(
    execution_session_factory: async_sessionmaker[AsyncSession], adapter_type: str
) -> None:
    _, ticket = await _checkpoint_wakeup(execution_session_factory, adapter_type)
    async with execution_session_factory() as session:
        run = await ControlPlaneStores(session).agent_runs.get_agent_run(AgentRunId(ticket.run_id))
        assert run is not None
        assert run.status == AgentRunStatus.RUNNING
        assert run.metadata == {"adapter_type": adapter_type}


@pytest.mark.asyncio
@pytest.mark.parametrize("original, edited", [("process", "http"), ("http", "process")])
@pytest.mark.parametrize("provenance", ["snapshot-and-start-audit", "start-audit", "snapshot-only"])
@pytest.mark.parametrize("action", ["pause", "resume", "terminate"])
async def test_sqlite_execution_control_uses_starting_adapter_after_role_edit(
    execution_session_factory: async_sessionmaker[AsyncSession],
    original: str,
    edited: str,
    provenance: str,
    action: str,
) -> None:
    role, ticket = await _checkpoint_wakeup(execution_session_factory, original)
    await _edit_wakeup_adapter(execution_session_factory, role, edited)
    prior_action = "pause" if action == "resume" else "resume"
    async with execution_session_factory() as session:
        run = await session.get(AgentRunTable, ticket.run_id)
        assert run is not None and run.metadata_json["adapter_type"] == original
        started, = await ControlPlaneStores(session).audit_events.list_audit_events(
            company_id=role.company_id, run_id=ticket.run_id, target_type="agent_run",
        )
        assert started.action == EventTypes.AGENT_RUN_STARTED
        assert started.detail["adapter_type"] == original
        if provenance == "start-audit":
            run.metadata_json = {}
        elif provenance == "snapshot-only":
            start_audit = await session.get(AuditEventTable, started.audit_event_id)
            assert start_audit is not None
            await session.delete(start_audit)
        if action == "resume":
            lease = await session.get(ExecutionLeaseTable, ticket.execution_id)
            assert lease is not None
            lease.control_action = prior_action
        await session.commit()

    async with execution_session_factory() as session:
        governance = ControlPlaneStores(session).executions
        assert await governance.control_action(ticket) == prior_action
        request = dict(
            run_id=ticket.run_id, company_id=role.company_id, action=action,
            reason="Inspect the workspace before continuing.", actor_id="human:operator",
        )
        if original == "process":
            assert await governance.request_control(**request) == {
                "run_id": ticket.run_id, "requested_action": action, "state": "requested",
            }
        else:
            with pytest.raises(ExecutionDenied, match="executor_control_not_supported") as denied:
                await governance.request_control(**request)
            assert denied.value.status_code == 409
        await session.commit()

    async with execution_session_factory() as session:
        stores = ControlPlaneStores(session)
        expected_action = action if original == "process" else prior_action
        assert await stores.executions.control_action(ticket) == expected_action
        lease = await session.get(ExecutionLeaseTable, ticket.execution_id)
        assert lease is not None
        assert lease.owner_id == ticket.owner_id
        assert lease.run_id == ticket.run_id
        assert lease.control_action == expected_action
        audits = await stores.audit_events.list_audit_events(company_id=role.company_id)
        requests = [
            (audit.action, audit.detail["run_id"], audit.actor_id)
            for audit in audits
            if audit.action.startswith("execution.") and audit.action.endswith("_requested")
        ]
        assert requests == (
            [(f"execution.{action}_requested", ticket.run_id, request["actor_id"])]
            if original == "process" else []
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["pause", "resume", "terminate"])
async def test_sqlite_execution_control_rejects_run_from_another_company(
    execution_session_factory: async_sessionmaker[AsyncSession],
    action: str,
) -> None:
    role, ticket = await _checkpoint_wakeup(execution_session_factory, "process")
    async with execution_session_factory() as session:
        foreign_company = "cmp_foreign_run"
        session.add(CompanyContextTable(company_id=foreign_company, name="Foreign company"))
        await session.flush()
        run = await session.get(AgentRunTable, ticket.run_id)
        assert run is not None
        run.company_id = foreign_company
        await session.commit()

    async with execution_session_factory() as session:
        with pytest.raises(ExecutionDenied, match="execution_not_found") as denied:
            await ControlPlaneStores(session).executions.request_control(
                run_id=ticket.run_id,
                company_id=role.company_id,
                action=action,
                reason="Inspect the workspace before continuing.",
                actor_id="human:operator",
            )
        assert denied.value.status_code == 404
        await session.commit()

    async with execution_session_factory() as session:
        stores = ControlPlaneStores(session)
        assert await stores.executions.control_action(ticket) == "resume"
        audits = await stores.audit_events.list_audit_events(
            company_id=role.company_id,
            target_type="execution",
        )
        assert [audit.action for audit in audits] == ["execution.claimed"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provenance", "expected"),
    [
        ("snapshot", "process"),
        ("start-audit", "process"),
        ("missing", "unknown"),
        ("wrong-target", "unknown"),
        ("conflicting", "unknown"),
        ("invalid-snapshot", "unknown"),
        ("invalid-start-audit", "unknown"),
    ],
)
async def test_sqlite_recovery_retains_starting_adapter_in_audit_and_evidence(
    execution_session_factory: async_sessionmaker[AsyncSession],
    provenance: str,
    expected: str,
) -> None:
    role, ticket = await _checkpoint_wakeup(execution_session_factory, "process")
    if expected == "process":
        await _edit_wakeup_adapter(execution_session_factory, role, "http")
    audit_scope = dict(company_id=role.company_id, run_id=ticket.run_id, target_type="agent_run")
    async with execution_session_factory() as session:
        stores = ControlPlaneStores(session)
        cached_run = await session.get(AgentRunTable, ticket.run_id)
        assert cached_run is not None
        started, = await stores.audit_events.list_audit_events(**audit_scope)
        assert started.action == EventTypes.AGENT_RUN_STARTED
        assert started.detail["adapter_type"] == "process"
        await session.commit()

        if provenance != "snapshot":
            async with execution_session_factory() as editor:
                run = await editor.get(AgentRunTable, ticket.run_id)
                start_audit = await editor.get(AuditEventTable, started.audit_event_id)
                assert run is not None and start_audit is not None
                run.metadata_json = {}
                if provenance == "missing":
                    await editor.delete(start_audit)
                elif provenance == "wrong-target":
                    start_audit.target_id = "other-run"
                elif provenance == "conflicting":
                    await ControlPlaneStores(editor).audit_events.append_audit_event(
                        started.model_copy(update={
                            "audit_event_id": "audit_other_adapter",
                            "detail": {"adapter_type": "http"},
                        })
                    )
                elif provenance == "invalid-snapshot":
                    run.metadata_json = {"adapter_type": ["process"]}
                elif provenance == "invalid-start-audit":
                    start_audit.detail = {"adapter_type": ["process"]}
                await editor.commit()

        if expected == "unknown":
            assert cached_run.metadata_json["adapter_type"] == "process"
            with pytest.raises(ExecutionDenied, match="executor_control_not_supported"):
                await stores.executions.request_control(
                    run_id=ticket.run_id, company_id=role.company_id, action="pause",
                    reason="Inspect the workspace.", actor_id="human:operator",
                )
            assert await stores.executions.control_action(ticket) == "resume"
        starts = await stores.audit_events.list_audit_events(**audit_scope)
        await stores.executions.mark_uncertain(ticket)
        recovered = await stores.executions.recover(
            run_id=ticket.run_id, company_id=role.company_id,
            reason="The operator reviewed the external effects.", actor_id="human:operator",
        )
        assert recovered["handoff"] == "operator_reviewed_retry"
        await session.commit()

    async with execution_session_factory() as session:
        stores = ControlPlaneStores(session)
        failed, *saved_starts = await stores.audit_events.list_audit_events(**audit_scope)
        assert saved_starts == starts
        assert failed.action == EventTypes.AGENT_RUN_FAILED
        assert failed.actor_id == "human:operator"
        artifact, = await stores.artifacts.list_artifacts(
            company_id=role.company_id, run_id=ticket.run_id,
        )
        evidence = artifact.metadata["evidence"]
        assert artifact.content_hash == hash_evidence(evidence)
        assert evidence["status"] == "failed"
        assert evidence["trigger"] == "operator_reconciliation"
        assert {event.audit_event_id for event in (failed, *starts)} <= set(evidence["audit_events"])
        assert (failed.detail["adapter_type"], evidence["adapter_type"]) == (expected, expected)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "actions", tuple(product(("pause", "resume", "terminate"), repeat=2)), ids="-".join
)
@pytest.mark.parametrize("commit", [False, True], ids=["rollback", "commit"])
async def test_claim_checkpoint_survives_crash_and_expiry_requires_recovery(
    execution_session_factory: async_sessionmaker[AsyncSession],
    actions: tuple[str, str],
    commit: bool,
) -> None:
    company_id = "cmp_exec_recovery"
    agent_id = "recovery-runner"
    async with execution_session_factory() as session:
        agent, _ = await _seed_agent(
            session,
            company_id=company_id,
            agent_id=agent_id,
            command=[sys.executable, "-c", "print('unused')"],
        )
        governance = SqlAlchemyExecutionGovernanceStore(session)
        ticket = await governance.claim(
            agent,
            run_id="run_crash_before_dispatch",
            payload={"task": "durable claim"},
            work_item_id=None,
            goal_id=None,
            actor_id="human:operator",
            idempotency_key="crash-before-dispatch",
        )
        await start_agent_wakeup_run(
            ControlPlaneStores(session).agent_operations,
            agent,
            input_payload={"task": "durable claim"},
            actor_id="human:operator",
            trace_id="trace-crash-recovery",
            goal_id=None,
            work_item_id=None,
            trigger="manual_wakeup",
            run_id=ticket.run_id,
        )
        await governance.checkpoint()
        committed_action = "resume"
        assert await governance.control_action(ticket) == committed_action
        assert not session.in_transaction()
        for action in actions:
            decision = await governance.request_control(
                run_id=ticket.run_id,
                company_id=company_id,
                action=action,
                reason="Operator checked the external workspace.",
                actor_id="human:operator",
            )
            assert decision["state"] == "requested"
            transaction = session.get_transaction()
            assert transaction is not None
            assert await governance.control_action(ticket) == action
            assert session.get_transaction() is transaction
            if commit:
                await transaction.commit()
                committed_action = action
            else:
                await transaction.rollback()
            assert await governance.control_action(ticket) == committed_action
            assert not session.in_transaction()

    async with execution_session_factory() as session:
        lease = await session.get(ExecutionLeaseTable, ticket.execution_id)
        assert lease is not None
        assert lease.state == "running"
        assert lease.run_id == "run_crash_before_dispatch"
        running_run = await ControlPlaneStores(session).agent_runs.get_agent_run(
            AgentRunId(ticket.run_id)
        )
        assert running_run is not None
        assert running_run.status == "running"
        lease.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()

    async with execution_session_factory() as session:
        stores = ControlPlaneStores(session)
        reloaded_agent = await stores.agent_registry.get_agent_role(
            company_id=CompanyId(company_id),
            agent_id=AgentRoleId(agent_id),
        )
        assert reloaded_agent is not None
        with pytest.raises(ExecutionDenied, match="execution_recovery_required"):
            await SqlAlchemyExecutionGovernanceStore(session).claim(
                reloaded_agent,
                run_id="run_must_not_replay",
                payload={"task": "durable claim"},
                work_item_id=None,
                goal_id=None,
                actor_id="human:operator",
                idempotency_key="crash-before-dispatch",
            )
        lease = await session.get(ExecutionLeaseTable, ticket.execution_id)
        assert lease is not None
        assert lease.state == "recovery_required"
        assert lease.run_id == "run_crash_before_dispatch"
        recovered = await SqlAlchemyExecutionGovernanceStore(session).recover(
            run_id=ticket.run_id,
            company_id=company_id,
            reason="The process was checked and no external effect occurred.",
            actor_id="human:operator",
        )
        await session.commit()
        assert recovered == {
            "run_id": ticket.run_id,
            "state": "failed",
            "handoff": "operator_reviewed_retry",
        }
        reconciled_run = await stores.agent_runs.get_agent_run(AgentRunId(ticket.run_id))
        assert reconciled_run is not None
        assert reconciled_run.status == "failed"
        assert reconciled_run.error_category == "operator_reconciled_abandoned_execution"
        assert len(await stores.agent_runs.list_agent_runs(company_id=CompanyId(company_id))) == 1
        lease = await session.get(ExecutionLeaseTable, ticket.execution_id)
        assert lease is not None
        assert lease.state == "failed"


@pytest.mark.asyncio
async def test_postgres_unresolved_execution_list_is_company_scoped_and_read_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    company_id, foreign_id = "cmp_unresolved", "cmp_unresolved_foreign"
    token_header = "X-Control-Plane-Operator-Token"
    monkeypatch.setattr(settings, "control_plane_operators_json", json.dumps([
        {
            "actor_id": f"test:{scope}",
            "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
            "companies": [company_id],
            "scopes": [scope],
        }
        for token, scope in (
            ("execution-reader", "control-plane:read"),
            ("execution-controller", "execution:control"),
        )
    ]))
    now = datetime.now(UTC).replace(microsecond=0)
    older, tied, newer = (now - timedelta(hours=hours) for hours in (4, 3, 2))
    expired_at, future_expiry = now - timedelta(hours=1), now + timedelta(hours=1)
    async with _postgres_schema_factory("test_unresolved_executions") as factory:
        async with factory() as session:
            session.add_all(CompanyContextTable(company_id=key, name=key) for key in (company_id, foreign_id))
            await session.flush()
            session.add_all([
                AgentRunTable(
                    run_id="run-b", company_id=company_id, agent_id="local-agent",
                    status="running", started_at=tied, input_event={"task": "synthetic input"},
                ),
                AgentRunTable(run_id="run-c", company_id=foreign_id, agent_id="foreign-agent"),
            ])
            session.add_all([
                ExecutionLeaseTable(
                    execution_id=f"lease-{run_id}", company_id=company, resource_id=f"work:{run_id}",
                    run_id=run_id, state=state, created_at=created_at, expires_at=expires_at,
                    owner_id="synthetic-owner", intent_hash="synthetic-intent",
                )
                for run_id, company, state, created_at, expires_at in (
                    ("run-c", company_id, "recovery_required", tied, future_expiry),
                    ("run-b", company_id, "running", tied, expired_at),
                    ("run-a", company_id, "recovery_required", newer, expired_at),
                    ("run-live", company_id, "running", older, future_expiry),
                    ("run-failed", company_id, "failed", older, expired_at),
                    ("run-succeeded", company_id, "succeeded", older, expired_at),
                    ("run-foreign", foreign_id, "running", older, expired_at),
                )
            ])
            await session.commit()

        app = FastAPI()
        app.include_router(create_control_plane_router(session_provider=factory))
        path = "executions/unresolved"
        params = {"company_id": company_id}
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test/api/v1/control-plane",
            headers={token_header: "execution-reader"},
        ) as client:
            for company, token in (
                (company_id, "execution-controller"), (foreign_id, "execution-reader"),
            ):
                denied = await client.get(path, params={"company_id": company}, headers={token_header: token})
                assert denied.status_code == 403
                assert denied.json()["detail"] == "operator_scope_denied"

            response = await client.get(path, params=params)
            assert response.status_code == 200
            data = response.json()
            assert set(data) == {"items", "next_cursor"}
            assert data["next_cursor"] is None
            items = data["items"]
            for item, (run_id, agent_id, state, created_at, expires_at, expired) in zip(
                items,
                [
                    ("run-b", "local-agent", "running", tied, expired_at, True),
                    ("run-c", None, "recovery_required", tied, future_expiry, False),
                    ("run-a", None, "recovery_required", newer, expired_at, True),
                ],
                strict=True,
            ):
                timestamps = {
                    field: datetime.fromisoformat(item[field])
                    for field in ("created_at", "expires_at")
                }
                assert all(stamp.utcoffset() == timedelta(0) for stamp in timestamps.values())
                assert item | timestamps == {
                    "run_id": run_id, "resource_id": f"work:{run_id}", "agent_id": agent_id,
                    "state": state, "created_at": created_at, "expires_at": expires_at,
                    "expired": expired,
                }
                assert item["expired"] is expired

            metrics = await client.get("operating-metrics", params=params)
            assert metrics.status_code == 200
            assert metrics.json()["unresolved_execution_leases"]["count"] == len(items)

            first = await client.get(path, params=params | {"limit": 1})
            assert first.status_code == 200
            assert first.json() == {"items": items[:1], "next_cursor": "run-b"}
            async with factory() as session:
                lease = await session.get(ExecutionLeaseTable, "lease-run-b")
                assert lease is not None and lease.state == "running"
                lease.state = "failed"
                await session.commit()

            next_page = await client.get(path, params=params | {"cursor": "run-b", "limit": 2})
            assert next_page.status_code == 200
            assert next_page.json() == {"items": items[1:], "next_cursor": None}
            for cursor in ("run-unknown", "run-foreign"):
                rejected = await client.get(path, params=params | {"cursor": cursor})
                assert rejected.status_code == 400
                assert rejected.json()["detail"] == "execution_cursor_invalid"
            for limit in (0, 101):
                rejected = await client.get(path, params=params | {"limit": limit})
                assert rejected.status_code == 422
            largest = await client.get(path, params=params | {"limit": 100})
            assert largest.status_code == 200
            assert largest.json() == {"items": items[1:], "next_cursor": None}


@pytest.mark.asyncio
async def test_postgres_claims_serialize_same_resource_in_generated_schema() -> None:
    raw_url = os.getenv("TEST_DATABASE_URL")
    if not raw_url:
        pytest.skip("TEST_DATABASE_URL is not configured for PostgreSQL concurrency tests")
    url = make_url(raw_url)
    if not url.drivername.startswith("postgresql"):
        pytest.skip("TEST_DATABASE_URL must use PostgreSQL for row-lock coverage")
    if url.drivername == "postgresql":
        url = url.set(drivername="postgresql+asyncpg")

    schema = f"test_execution_{uuid4().hex}"
    root_engine = create_async_engine(url)
    async with root_engine.begin() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    scoped_engine = root_engine.execution_options(schema_translate_map={None: schema})
    try:
        async with scoped_engine.begin() as connection:
            await connection.run_sync(control_plane_metadata.create_all)
        factory = async_sessionmaker(scoped_engine, expire_on_commit=False)
        company_id = f"cmp_{uuid4().hex[:20]}"
        agent_id = f"agent-{uuid4().hex[:20]}"
        async with factory() as session:
            agent, work = await _seed_agent(
                session,
                company_id=company_id,
                agent_id=agent_id,
                command=[sys.executable, "-c", "print('unused')"],
            )
            work_item = await ControlPlaneStores(session).work_items.create_work_item(
                WorkItem(
                    company_id=company_id,
                    title="Shared resource",
                    status=WorkItemStatus.READY,
                    owner_agent_id=agent_id,
                )
            )
            await session.commit()

        async def claim_once(key: str, run_id: str) -> ExecutionTicket | ExecutionDenied:
            async with factory() as session:
                try:
                    ticket = await SqlAlchemyExecutionGovernanceStore(session).claim(
                        agent,
                        run_id=run_id,
                        payload={"task": "serialize"},
                        work_item_id=work_item.work_item_id,
                        goal_id=None,
                        actor_id="human:operator",
                        idempotency_key=key,
                    )
                    await session.commit()
                    return ticket
                except ExecutionDenied as exc:
                    await session.rollback()
                    return exc

        outcomes = await asyncio.gather(
            claim_once("concurrent-one", "run_concurrent_one"),
            claim_once("concurrent-two", "run_concurrent_two"),
        )
        successful = [value for value in outcomes if not isinstance(value, ExecutionDenied)]
        denied = [value for value in outcomes if isinstance(value, ExecutionDenied)]
        assert len(successful) == 1
        assert len(denied) == 1
        assert denied[0].reason == "execution_in_progress"
    finally:
        async with scoped_engine.begin() as connection:
            await connection.run_sync(control_plane_metadata.drop_all)
        async with root_engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await root_engine.dispose()


async def _seed_budgeted_report(
    session: AsyncSession, company_id: CompanyId, *, command: list[str] | None = None,
) -> tuple[WorkItem, BudgetPolicy]:
    stores = ControlPlaneStores(session)
    agent, _ = await _seed_agent(
        session,
        company_id=company_id,
        agent_id="report-runner",
        command=command if command is not None else [sys.executable, "-c", "pass"],
        ceiling=0.3,
    )
    work = await stores.work_items.create_work_item(
        WorkItem(
            company_id=company_id, title="Operating report",
            status=WorkItemStatus.READY, owner_agent_id=agent.agent_id,
        )
    )
    policy = await stores.budgets.create_budget_policy(
        BudgetPolicy(
            company_id=company_id, scope=BudgetScope.COMPANY,
            period=BudgetPeriod.TOTAL, limit_usd=1,
        )
    )
    await session.commit()
    return work, policy


@pytest.mark.asyncio
async def test_postgres_claim_locks_only_selected_active_budget_policies() -> None:
    company_id = CompanyId("cmp_budget_policy_selection")
    agent_id = AgentRoleId("report-runner")
    async with _postgres_schema_factory("test_budget_selection") as factory, factory() as session:
        work, company_policy = await _seed_budgeted_report(session, company_id)
        stores = ControlPlaneStores(session)
        goal = await stores.goals.create_goal(Goal(company_id=company_id, title="Report goal"))
        other_goal = await stores.goals.create_goal(Goal(company_id=company_id, title="Other goal"))
        work_row = await session.get(WorkItemTable, work.work_item_id)
        assert work_row is not None
        work_row.goal_id = goal.goal_id
        for budget_id, scope, scope_id, period, status in (
            ("budget_agent", BudgetScope.AGENT, agent_id, BudgetPeriod.TOTAL, "active"),
            ("budget_work", BudgetScope.WORK_ITEM, work.work_item_id, BudgetPeriod.TOTAL, "active"),
            ("budget_goal", BudgetScope.GOAL, goal.goal_id, BudgetPeriod.TOTAL, "active"),
            ("budget_explicit", BudgetScope.GOAL, other_goal.goal_id, BudgetPeriod.TOTAL, "active"),
            ("budget_unrelated", BudgetScope.GOAL, other_goal.goal_id, BudgetPeriod.DAILY, "active"),
            ("budget_paused", BudgetScope.AGENT, agent_id, BudgetPeriod.TOTAL, "paused"),
        ):
            await stores.budgets.create_budget_policy(
                BudgetPolicy(
                    budget_id=budget_id, company_id=company_id, scope=scope, scope_id=scope_id,
                    period=period, status=status, limit_usd=1,
                )
            )
        agent = await stores.agent_registry.update_agent_role(
            company_id=company_id, agent_id=agent_id, values={"budget_policy_id": "budget_explicit"},
        )
        assert agent is not None
        await session.commit()

        ticket = await SqlAlchemyExecutionGovernanceStore(session).claim(
            agent, run_id="run_budget_selection", payload={}, work_item_id=work.work_item_id,
            goal_id=goal.goal_id, actor_id="human:operator", idempotency_key="budget-selection",
        )
        reserved_ids = await session.scalars(
            select(ExecutionReservationTable.budget_id).where(
                ExecutionReservationTable.execution_id == ticket.execution_id
            )
        )
        assert set(reserved_ids) == {
            company_policy.budget_id, "budget_agent", "budget_work", "budget_goal", "budget_explicit",
        }

        async with factory() as observer:
            available_ids = await observer.scalars(
                select(BudgetPolicyTable.budget_id).with_for_update(skip_locked=True)
            )
            assert set(available_ids) == {"budget_paused", "budget_unrelated"}
        await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("commit_claim", [True, False], ids=["committed-hold", "rolled-back-hold"])
async def test_postgres_budget_guard_accounts_for_execution_reservations(commit_claim: bool) -> None:
    company_id = CompanyId(f"cmp_budget_hold_{uuid4().hex[:12]}")
    async with _postgres_schema_factory("test_budget_hold") as factory:
        async with factory() as claim_session:
            work, _ = await _seed_budgeted_report(claim_session, company_id)
            agent = await ControlPlaneStores(claim_session).agent_registry.get_agent_role(
                company_id=company_id, agent_id=AgentRoleId("report-runner"),
            )
            assert agent is not None
            await SqlAlchemyExecutionGovernanceStore(claim_session).claim(
                agent, run_id="run_budget_hold", payload={}, work_item_id=work.work_item_id,
                goal_id=None, actor_id="human:operator", idempotency_key="budget-hold",
            )
            if commit_claim:
                await claim_session.commit()
            else:
                await claim_session.rollback()

        async with factory() as check_session:
            guard = BudgetGuard(SqlAlchemyControlPlaneBudgetGuardStore(check_session))
            exact = await guard.check(
                company_id=company_id, scope=BudgetScope.COMPANY, period=BudgetPeriod.TOTAL,
                estimated_cost_usd=0.70,
            )
            over = await guard.check(
                company_id=company_id, scope=BudgetScope.COMPANY, period=BudgetPeriod.TOTAL,
                estimated_cost_usd=0.7000000000000001,
            )
            assert exact.allowed
            assert over.allowed is (not commit_claim)
            assert over.reason == ("budget_exceeded" if commit_claim else "")
            assert await ControlPlaneStores(check_session).budgets.get_budget_usage_total(
                exact.budget_id,
            ) == 0


@pytest.mark.asyncio
async def test_postgres_process_poll_releases_connection_for_operator_termination(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    company_id = CompanyId("cmp_poll_control")
    reason = "Stop the synthetic report."
    caplog.set_level("WARNING", logger="httpx")
    _enable_process(monkeypatch, "report-runner")
    monkeypatch.setattr(settings, "control_plane_operators_json", json.dumps([
        {
            "actor_id": token,
            "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
            "companies": [company_id],
            "scopes": [scope],
        }
        for token, scope in [
            ("report-requester", "work:execute"),
            ("report-operator", "execution:control"),
        ]
    ]))

    children = []
    spawn = asyncio.create_subprocess_exec

    async def observe_spawn(*args, **kwargs):
        child = await spawn(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", observe_spawn)
    first_poll = asyncio.get_running_loop().create_future()
    release_poll = asyncio.Event()
    control_action = SqlAlchemyExecutionGovernanceStore.control_action

    async def observe_poll(store, ticket):
        if first_poll.done():
            await release_poll.wait()
        else:
            assert pool.checkedout() == 0
        action = await control_action(store, ticket)
        if not first_poll.done():
            assert action == "resume"
            first_poll.set_result(ticket)
        return action

    monkeypatch.setattr(SqlAlchemyExecutionGovernanceStore, "control_action", observe_poll)
    async with _postgres_schema_factory("test_process_poll", pool_size=1, max_overflow=0) as factory:
        pool = factory.kw["bind"].pool
        async with factory() as session:
            work, _ = await _seed_budgeted_report(
                session, company_id, command=[sys.executable, "-c", "import signal; signal.pause()"],
            )

        app = FastAPI()
        app.include_router(create_control_plane_router(session_provider=factory))
        api = "http://test/api/v1/control-plane"
        async with (
            AsyncClient(
                transport=ASGITransport(app=app), base_url=api,
                headers={"X-Control-Plane-Operator-Token": "report-requester"},
            ) as requester,
            AsyncClient(
                transport=ASGITransport(app=app), base_url=api,
                headers={"X-Control-Plane-Operator-Token": "report-operator"},
            ) as operator,
        ):
            execution = asyncio.create_task(requester.post(
                f"work-items/{work.work_item_id}/run", json={"company_id": company_id},
            ))
            try:
                ticket = await asyncio.wait_for(asyncio.shield(first_poll), timeout=5)
                child, = children
                assert child.returncode is None and not execution.done()
                held_after_poll = pool.checkedout()
                path = f"executions/{ticket.run_id}/control"
                body = {"company_id": company_id, "action": "terminate", "reason": reason}
                try:
                    async with asyncio.timeout(3):
                        denied = await requester.post(path, json=body)
                        assert denied.status_code == 403
                        decision = await operator.post(path, json=body)
                except TimeoutError:
                    pytest.fail(
                        f"Terminate timed out with {held_after_poll} connection held after the first poll",
                        pytrace=False,
                    )
                assert decision.status_code == 200
                assert decision.json() == {
                    "run_id": ticket.run_id, "requested_action": "terminate", "state": "requested",
                }
                assert held_after_poll == 0

                async with factory() as reader:
                    lease = await reader.get(ExecutionLeaseTable, ticket.execution_id)
                    assert lease is not None and lease.control_action == "terminate"
                    audits = await ControlPlaneStores(reader).audit_events.list_audit_events(
                        company_id=company_id, target_type="execution",
                    )
                    audit, = [event for event in audits if event.action.endswith("_requested")]
                    assert audit.action == "execution.terminate_requested"
                    assert audit.actor_id == "report-operator"
                    assert audit.detail == {"run_id": ticket.run_id, "reason": reason}

                release_poll.set()
                response = await asyncio.wait_for(execution, timeout=5)
            finally:
                release_poll.set()
                if not execution.done():
                    execution.cancel()
                await asyncio.wait_for(asyncio.gather(execution, return_exceptions=True), timeout=5)
                assert all(child.returncode == -signal.SIGKILL for child in children)

        assert response.status_code == 409
        assert response.json()["detail"] == "execution_terminated"
        async with factory() as reader:
            stores = ControlPlaneStores(reader)
            run, = await stores.agent_runs.list_agent_runs(company_id=company_id)
            assert (run.run_id, run.status) == (ticket.run_id, AgentRunStatus.CANCELLED)
            audits = await stores.audit_events.list_audit_events(
                company_id=company_id, run_id=run.run_id,
            )
            assert [event.action for event in audits if event.target_type == "agent_run"] == [
                "agent_run.cancelled", EventTypes.AGENT_RUN_STARTED,
            ]
            assert await reader.scalar(select(ExecutionReservationTable.state)) == "settled"
            charge, = await stores.budgets.list_budget_usage(company_id=company_id)
            assert (charge.run_id, charge.cost_usd) == (run.run_id, pytest.approx(0.3))
            artifact, = await stores.artifacts.list_artifacts(company_id=company_id, run_id=run.run_id)
            assert artifact.metadata["evidence"]["status"] == "cancelled"
            saved_work = await stores.work_items.get_work_item(work.work_item_id)
            assert saved_work is not None and saved_work.status == WorkItemStatus.CANCELLED
            assert "accepted_artifact_id" not in saved_work.metadata


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "extra_periods",
    [
        pytest.param((), id="one-policy"),
        pytest.param(
            (BudgetPeriod.DAILY, BudgetPeriod.MONTHLY, BudgetPeriod.QUARTERLY),
            id="four-policies",
        ),
    ],
)
async def test_postgres_execution_settlement_flushes_budget_usage_once(
    monkeypatch: pytest.MonkeyPatch, extra_periods: tuple[BudgetPeriod, ...],
) -> None:
    company_id = CompanyId("cmp_settlement_batch")
    idempotency_key = "report-settlement-batch"
    execution_id = execution_identifier(company_id, idempotency_key)
    usage_flushes: list[set[str]] = []

    async def execute_report(*_args, **_kwargs):
        return {"summary": "Report generated", "cost_usd": "0.10"}

    def record_usage_flush(sync_session, _flush_context, _instances):
        usage_ids = {row.usage_id for row in sync_session.new if isinstance(row, BudgetUsageTable)}
        if usage_ids:
            usage_flushes.append(usage_ids)

    monkeypatch.setattr(ControlPlaneAgentRunner, "_execute_adapter", execute_report)
    async with _postgres_schema_factory("test_settlement_batch") as factory:
        async with factory() as session:
            work, policy = await _seed_budgeted_report(session, company_id)
            stores = ControlPlaneStores(session)
            budget_ids = {policy.budget_id}
            for period in extra_periods:
                extra_policy = await stores.budgets.create_budget_policy(
                    BudgetPolicy(
                        company_id=company_id, scope=BudgetScope.COMPANY, period=period, limit_usd=1,
                    )
                )
                budget_ids.add(extra_policy.budget_id)
            await session.commit()

            event.listen(session.sync_session, "before_flush", record_usage_flush)
            try:
                result = await run_work_item_with_agent(
                    stores.work_items, stores.agent_operations,
                    company_id=company_id, work_item_id=work.work_item_id,
                    actor_id="human:operator", idempotency_key=idempotency_key,
                )
                await session.commit()
            finally:
                event.remove(session.sync_session, "before_flush", record_usage_flush)

        async with factory() as reader:
            stores = ControlPlaneStores(reader)
            run_id = result.agent_wakeup.wakeup.run_id
            run = await stores.agent_runs.get_agent_run(AgentRunId(run_id))
            assert run is not None and run.status == AgentRunStatus.SUCCEEDED
            assert run.cost_usd == pytest.approx(0.10)
            assert run.metadata["cost_is_estimate"] is False
            assert run.completed_at is not None and run.started_at <= run.completed_at
            assert result.agent_wakeup.run == run
            completion, = run.output_events
            artifact, = await stores.artifacts.list_artifacts(company_id=company_id, run_id=run_id)
            assert result.agent_wakeup.wakeup.evidence_artifact_id == artifact.artifact_id
            assert completion["metadata"]["evidence_artifact_id"] == artifact.artifact_id
            (lease,) = (await reader.scalars(select(ExecutionLeaseTable))).all()
            assert (lease.execution_id, lease.run_id) == (execution_id, run_id)
            reservations = (await reader.scalars(select(ExecutionReservationTable))).all()
            assert {row.budget_id for row in reservations} == budget_ids
            for row in reservations:
                assert (row.execution_id, row.state, row.amount_usd) == (
                    execution_id, "settled", Decimal("0.30"),
                )
            usage = await stores.budgets.list_budget_usage(company_id=company_id)
            assert len(usage) == len(budget_ids)
            assert {charge.budget_id for charge in usage} == budget_ids
            for charge in usage:
                assert charge.usage_id
                assert charge.run_id == run_id
                assert charge.metadata["execution_id"] == execution_id
                assert charge.cost_usd == pytest.approx(0.10)
                assert charge.metadata["charged_ceiling"] is False

    assert usage_flushes == [{charge.usage_id for charge in usage}]


async def _assert_report_settlement(
    reader: AsyncSession, work: WorkItem, policy: BudgetPolicy, execution_id: str, run_id: str,
    *, recover: bool,
) -> list[AuditEvent]:
    company_id = CompanyId(work.company_id)
    stores = ControlPlaneStores(reader)
    run, = await stores.agent_runs.list_agent_runs(company_id=company_id)
    expected_status = "failed" if recover else "succeeded"
    expected_work_status = WorkItemStatus.FAILED if recover else WorkItemStatus.BLOCKED
    assert run.run_id == run_id
    assert run.status == expected_status
    if recover:
        assert run.error_category == "operator_reconciled_abandoned_execution"
    assert run.cost_usd == pytest.approx(0.3 if recover else 0.1)
    assert run.metadata["cost_is_estimate"] is recover
    lease, = (await reader.scalars(select(ExecutionLeaseTable))).all()
    assert lease.execution_id == execution_id
    assert (lease.run_id, lease.state) == (run_id, expected_status)
    reservation, = (await reader.scalars(select(ExecutionReservationTable))).all()
    assert (reservation.execution_id, reservation.budget_id) == (execution_id, policy.budget_id)
    assert reservation.state == "settled"
    assert len(await stores.artifacts.list_artifacts(company_id=company_id, run_id=run_id)) == 1
    usage, = await stores.budgets.list_budget_usage(company_id=company_id)
    assert usage.run_id == run_id
    assert usage.cost_usd == pytest.approx(0.3 if recover else 0.1)
    assert usage.metadata["charged_ceiling"] is recover
    persisted_work = await stores.work_items.get_work_item(work.work_item_id)
    assert persisted_work is not None
    assert persisted_work.status == expected_work_status
    events = await stores.audit_events.list_audit_events(company_id=company_id)
    actions = [event.action for event in events if event.run_id == run_id]
    assert actions.count(EventTypes.AGENT_RUN_STARTED) == 1
    terminal_action = EventTypes.AGENT_RUN_FAILED if recover else EventTypes.AGENT_RUN_SUCCEEDED
    assert [
        action for action in actions
        if action in (EventTypes.AGENT_RUN_FAILED, EventTypes.AGENT_RUN_SUCCEEDED)
    ] == [terminal_action]
    assert [
        event.detail.get("status")
        for event in events
        if event.action == EventTypes.WORK_ITEM_UPDATED
        and event.work_item_id == work.work_item_id
    ].count(expected_work_status) == 1
    return events


@pytest.mark.asyncio
@pytest.mark.parametrize("recover", [False, True], ids=["settlement", "operator-recovery"])
async def test_postgres_company_lock_precedes_execution_settlement(
    monkeypatch: pytest.MonkeyPatch, recover: bool,
) -> None:
    company_id = CompanyId("cmp_settlement_order")
    actor_id = "human:operator"
    idempotency_key = "report-settlement"
    execution_id = execution_identifier(company_id, idempotency_key)
    async with _postgres_schema_factory("test_settlement_order") as factory:
        async with factory() as first, factory() as second:
            work, policy = await _seed_budgeted_report(first, company_id)
            dispatched = asyncio.get_running_loop().create_future()
            release_adapter = asyncio.Event()
            effects = []
            worker = ControlPlaneStores(second)

            async def execute_report(_runner, _agent, *, run_id, **_kwargs):
                effects.append(run_id)
                pid = await second.scalar(text("SELECT pg_backend_pid()"))
                dispatched.set_result((run_id, pid))
                await release_adapter.wait()
                return {"summary": "Report generated", "cost_usd": "0.10"}

            monkeypatch.setattr(ControlPlaneAgentRunner, "_execute_adapter", execute_report)
            finishing = asyncio.create_task(
                run_work_item_with_agent(
                    worker.work_items, worker.agent_operations,
                    company_id=company_id, work_item_id=work.work_item_id,
                    actor_id=actor_id, idempotency_key=idempotency_key,
                )
            )
            try:
                run_id, second_pid = await asyncio.wait_for(dispatched, timeout=10)
                if recover:
                    finishing.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await finishing
                    await second.rollback()
                    lease = await first.get(ExecutionLeaseTable, execution_id)
                    assert lease is not None
                    lease.expires_at = datetime.now(UTC) - timedelta(seconds=1)
                    await first.commit()
                    second_pid = await second.scalar(text("SELECT pg_backend_pid()"))

                # Retain the worker's old row while the writer commits a new report revision.
                stale_run = await second.get(AgentRunTable, run_id)
                assert stale_run is not None and "report_source_revision" not in stale_run.metadata_json
                first_pid = await first.scalar(text("SELECT pg_backend_pid()"))
                # FOR UPDATE also blocks the foreign key check on the old settlement path.
                company = await first.get(CompanyContextTable, company_id, with_for_update=True)
                assert company is not None
                current_run = await first.get(AgentRunTable, run_id)
                assert current_run is not None
                current_run.metadata_json = {**current_run.metadata_json, "report_source_revision": "revision-2"}
                if recover:
                    finishing = asyncio.create_task(
                        worker.executions.recover(
                            run_id=run_id, company_id=company_id,
                            reason="Operator verified the external effect.", actor_id=actor_id,
                        )
                    )
                else:
                    release_adapter.set()

                await _wait_for_transaction_lock(first, first_pid, second_pid)
                available_budget_id = await first.scalar(
                    select(BudgetPolicyTable.budget_id)
                    .where(BudgetPolicyTable.budget_id == policy.budget_id)
                    .with_for_update(skip_locked=True)
                )
                lease_state = await first.scalar(
                    select(ExecutionLeaseTable.state)
                    .where(ExecutionLeaseTable.execution_id == execution_id)
                    .with_for_update(skip_locked=True)
                )
                reservation_state = await first.scalar(
                    select(ExecutionReservationTable.state)
                    .where(
                        ExecutionReservationTable.execution_id == execution_id,
                        ExecutionReservationTable.budget_id == policy.budget_id,
                    )
                    .with_for_update(skip_locked=True)
                )
                await first.commit()
                await asyncio.wait_for(finishing, timeout=10)
                await second.commit()
            finally:
                if not finishing.done():
                    finishing.cancel()
                    await asyncio.gather(finishing, return_exceptions=True)

        assert effects == [run_id]
        async with factory() as reader:
            await _assert_report_settlement(reader, work, policy, execution_id, run_id, recover=recover)
            run = await reader.get(AgentRunTable, run_id)
            assert run is not None and run.metadata_json["report_source_revision"] == "revision-2"

    assert (available_budget_id, lease_state, reservation_state) == (
        policy.budget_id, "running", "reserved"
    ), "Settlement must wait for the company lock before locking the budget, lease, and reservation."


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "adapter_failure", "uncertain_effects"])
async def test_postgres_late_adapter_preserves_operator_reconciliation(
    monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    company_id = CompanyId("cmp_late_adapter")
    actor_id = "human:report-operator"
    token = "synthetic-report-operator"
    idempotency_key = "report-late-adapter"
    execution_id = execution_identifier(company_id, idempotency_key)
    reason = "The operator verified the external effect."
    monkeypatch.setattr(settings, "control_plane_operators_json", json.dumps([{
        "actor_id": actor_id,
        "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
        "companies": [company_id],
        "scopes": ["work:execute", "execution:recover"],
    }]))

    async with _postgres_schema_factory("test_late_adapter") as factory:
        async with factory() as session:
            work, policy = await _seed_budgeted_report(session, company_id)

        app = FastAPI()
        app.include_router(create_control_plane_router(session_provider=factory))
        api = "/api/v1/control-plane"
        effects = []
        recoveries = []
        settlement_attempts = []
        settle = SqlAlchemyExecutionGovernanceStore.settle

        async def track_settlement(store, ticket, **kwargs):
            settlement_attempts.append(ticket.run_id)
            await settle(store, ticket, **kwargs)

        async def finish_after_recovery(_runner, _agent, *, run_id, **_kwargs):
            effects.append(run_id)
            async with factory() as session:
                lease = await session.get(ExecutionLeaseTable, execution_id)
                assert lease is not None
                lease.expires_at = datetime.now(UTC) - timedelta(seconds=1)
                await session.commit()
            recoveries.append(await client.post(
                f"{api}/executions/{run_id}/recover",
                json={"company_id": company_id, "reason": reason, "effects_reconciled": True},
            ))
            if outcome == "success":
                return {"summary": "Report generated", "cost_usd": "0.10"}
            raise AgentWakeupError(
                "late_adapter_response",
                status_code=409 if outcome == "uncertain_effects" else 502,
                error_category=outcome,
            )

        monkeypatch.setattr(ControlPlaneAgentRunner, "_execute_adapter", finish_after_recovery)
        monkeypatch.setattr(SqlAlchemyExecutionGovernanceStore, "settle", track_settlement)
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
            headers={"X-Control-Plane-Operator-Token": token},
        ) as client, asyncio.timeout(10):
            response = await client.post(
                f"{api}/work-items/{work.work_item_id}/run",
                json={"company_id": company_id, "idempotency_key": idempotency_key},
            )

        recovery, = recoveries
        assert recovery.status_code == 200
        run_id = recovery.json()["run_id"]
        assert recovery.json()["state"] == "failed"
        assert effects == [run_id]
        async with factory() as session:
            events = await _assert_report_settlement(session, work, policy, execution_id, run_id, recover=True)
            reconciliation, = [event for event in events if event.action == "execution.reconciled"]
            assert reconciliation.actor_id == actor_id
            assert reconciliation.detail["reason"] == reason

    assert response.status_code == 409
    assert response.json()["detail"] == "execution_owner_lost"
    assert response.headers["X-Error-Code"] == "control_plane.execution_owner_lost"
    assert settlement_attempts == ([] if outcome == "uncertain_effects" else [run_id])


@pytest.mark.asyncio
@pytest.mark.parametrize("first_action", ["handoff-first", "approval-first", "expiry"])
async def test_postgres_work_execution_review_serializes_owner_handoff(
    monkeypatch: pytest.MonkeyPatch, first_action: str,
) -> None:
    company_id = CompanyId("cmp_shared_owner_review")
    owner_agent_id = "review-owner"
    approval_first = first_action == "approval-first"
    expires_while_waiting = first_action == "expiry"
    now = datetime.now(UTC)
    expires_at = now + timedelta(days=1)
    monkeypatch.setattr(settings, "app_env", "test")
    monkeypatch.setattr(settings, "control_plane_operators_json", "")
    monkeypatch.setattr(settings, "control_plane_company_id", company_id)

    async with _postgres_schema_factory("test_pending_owner") as factory:
        async with factory() as seed:
            _, work = await _seed_agent(
                seed, company_id=company_id, agent_id=owner_agent_id, command=[], approval_required=True,
            )
            assert work is not None
            await seed.commit()
            stores = ControlPlaneStores(seed)
            with pytest.raises(AgentWakeupError, match="execution_approval_required"):
                await run_work_item_with_agent(
                    stores.work_items, stores.agent_operations,
                    company_id=company_id, work_item_id=work.work_item_id,
                )
            review, = (await seed.scalars(select(ApprovalRequestTable))).all()
            approval_id = review.approval_id
            reviewed_metadata = review.metadata_json
            if expires_while_waiting:
                review.expires_at = expires_at
                await seed.commit()
                monkeypatch.setattr("shared.control_plane.approval_store.now_utc", lambda: now)

        async with factory() as first, factory() as second:
            first_pid = await first.scalar(text("SELECT pg_backend_pid()"))
            second_pid = await second.scalar(text("SELECT pg_backend_pid()"))
            cached_work = await second.get(WorkItemTable, work.work_item_id)
            assert cached_work is not None and cached_work.owner_user_id is None

            @asynccontextmanager
            async def session_provider() -> AsyncIterator[AsyncSession]:
                yield second

            app = FastAPI()
            app.include_router(create_control_plane_router(session_provider=session_provider))
            api = "/api/v1/control-plane"
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                if approval_first:
                    approved = await ApprovalGate(ControlPlaneStores(first).approvals).approve(
                        approval_id, resolved_by="review-operator",
                    )
                    assert approved.status == "approved"
                    competing = asyncio.create_task(client.post(
                        f"{api}/work-items/{work.work_item_id}/reassign",
                        json={"owner_user_id": "next-user"},
                    ))
                else:
                    if expires_while_waiting:
                        company = await first.get(
                            CompanyContextTable, company_id, with_for_update={"key_share": True},
                        )
                        assert company is not None
                    else:
                        reassigned = await reassign_work_item(
                            ControlPlaneStores(first).work_items, company_id=company_id,
                            work_item_id=work.work_item_id, owner_agent_id=None,
                            owner_user_id="next-user", actor_id="handoff-operator",
                        )
                        assert reassigned.owner_user_id == "next-user"
                    competing = asyncio.create_task(client.post(
                        f"{api}/approvals/{approval_id}/approve", json={},
                    ))

                try:
                    await _wait_for_transaction_lock(first, first_pid, second_pid)
                    if expires_while_waiting:
                        now = expires_at
                    await first.commit()
                    async with asyncio.timeout(10):
                        response = await competing
                finally:
                    if not competing.done():
                        competing.cancel()
                        await asyncio.gather(competing, return_exceptions=True)

                if approval_first:
                    assert response.status_code == 200, response.text
                elif expires_while_waiting:
                    assert response.status_code == 404, response.text
                    assert response.json()["detail"] == "approval_expired"
                else:
                    assert response.status_code == 409, response.text
                    assert response.json()["detail"] == "work_item_owner_changed"

        async with factory() as reader:
            current = await reader.get(WorkItemTable, work.work_item_id)
            assert current is not None
            assert (current.owner_agent_id, current.owner_user_id, current.status) == (
                owner_agent_id, None if expires_while_waiting else "next-user",
                WorkItemStatus.AWAITING_APPROVAL,
            )
            saved = await reader.get(ApprovalRequestTable, approval_id)
            assert saved is not None and saved.metadata_json == reviewed_metadata and saved.run_id is None
            assert saved.status == ("approved" if approval_first else "pending")
            audits = await ControlPlaneStores(reader).audit_events.list_audit_events(
                company_id=company_id, target_type="approval", target_id=approval_id,
            )
            if approval_first:
                audit, = audits
                assert audit.action == EventTypes.APPROVAL_GRANTED
                assert saved.resolved_by == "review-operator" and saved.resolved_at is not None
            else:
                if expires_while_waiting:
                    assert audits == []
                else:
                    audit, = audits
                    assert audit.action == "approval.review_denied"
                    assert audit.detail == {"reason": "work_item_owner_changed"}
                assert saved.resolved_by is None and saved.resolved_at is None
            assert await reader.scalar(select(AgentRunTable.run_id)) is None
            assert await reader.scalar(select(ExecutionLeaseTable.execution_id)) is None
            assert await reader.scalar(select(ExecutionReservationTable.execution_id)) is None
            assert await reader.scalar(select(BudgetUsageTable.usage_id)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("endpoint", "explicit_agent_id", "next_user"),
    [
        pytest.param("run", None, None, id="run"),
        pytest.param("retry", None, None, id="retry"),
        pytest.param("retry", "next-owner", None, id="retry-explicit-agent"),
        pytest.param("run", None, "next-user", id="run-user-owner"),
    ],
)
async def test_postgres_approved_work_item_execution_rejects_reassigned_owner(
    monkeypatch: pytest.MonkeyPatch, endpoint: str, explicit_agent_id: str | None, next_user: str | None,
) -> None:
    company_id = CompanyId("cmp_owner_claim")
    original_owner = "original-owner"
    next_owner = original_owner if next_user else "next-owner"
    idempotency_key = "reviewed-owner-claim"
    execution_id = execution_identifier(company_id, idempotency_key)
    monkeypatch.setattr(settings, "app_env", "test")
    monkeypatch.setattr(settings, "control_plane_operators_json", "")
    monkeypatch.setattr(settings, "control_plane_company_id", company_id)

    async with _postgres_schema_factory("test_owner_claim") as factory:
        async with factory.begin() as session:
            for agent_id in (original_owner, "next-owner"):
                await _seed_agent(
                    session, company_id=company_id, agent_id=agent_id, command=[], ceiling=0.3,
                )
            stores = ControlPlaneStores(session)
            work = await stores.work_items.create_work_item(WorkItem(
                company_id=company_id, title="Review work execution", status=WorkItemStatus.READY,
                owner_agent_id=original_owner, approval_required=True,
            ))
            policy = await stores.budgets.create_budget_policy(BudgetPolicy(
                company_id=company_id, scope=BudgetScope.COMPANY, period=BudgetPeriod.TOTAL, limit_usd=1,
            ))

        app = FastAPI()
        app.include_router(create_control_plane_router(session_provider=factory))
        api = "/api/v1/control-plane"
        work_path = f"{api}/work-items/{work.work_item_id}"
        request = {"company_id": company_id, "idempotency_key": idempotency_key}
        original_request = {**request, "agent_id": explicit_agent_id}
        effects = []

        async def execute(_runner, agent, *, input_payload, **_kwargs):
            snapshot = input_payload["work_item"]
            effects.append((agent.agent_id, snapshot["owner_agent_id"], snapshot["owner_user_id"]))
            return {"summary": "Work executed", "cost_usd": "0.10"}

        monkeypatch.setattr(ControlPlaneAgentRunner, "_execute_adapter", execute)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test",
        ) as client, asyncio.timeout(10):
            async def request_approval(body, *, owner, agent_id, user=None):
                response = await client.post(f"{work_path}/{endpoint}", json=body)
                assert response.status_code == 403
                assert response.json()["detail"] == "execution_approval_required"
                listed = await client.get(f"{api}/approvals", params={"status": "pending"})
                assert listed.status_code == 200
                review, = listed.json()["approvals"]
                assert review["source_agent_id"] == agent_id
                assert review["metadata"]["execution_work_owner"] == {
                    "owner_agent_id": owner, "owner_user_id": user,
                }
                approved = await client.post(f"{api}/approvals/{review['approval_id']}/approve", json={})
                assert approved.status_code == 200
                assert approved.json()["status"] == "approved"
                return review

            original_approval = await request_approval(
                original_request, owner=original_owner, agent_id=explicit_agent_id or original_owner,
            )
            claim = SqlAlchemyExecutionGovernanceStore.claim
            reassigned_work = None

            async def reassign_then_claim(store, agent, **kwargs):
                nonlocal reassigned_work
                snapshot = kwargs["payload"]["work_item"]
                assert (snapshot["owner_agent_id"], snapshot["owner_user_id"]) == (original_owner, None)
                change = {"owner_user_id": next_user} if next_user else {"owner_agent_id": next_owner}
                reassigned = await client.post(f"{work_path}/reassign", json={
                    "company_id": company_id, "reason": "Transfer work", **change,
                })
                assert reassigned.status_code == 200
                reassigned_work = reassigned.json()
                assert reassigned_work["owner_agent_id"] == next_owner
                assert reassigned_work["owner_user_id"] == next_user
                assert reassigned_work["status"] == "awaiting_approval"
                return await claim(store, agent, **kwargs)

            with monkeypatch.context() as inject:
                inject.setattr(SqlAlchemyExecutionGovernanceStore, "claim", reassign_then_claim)
                stale = await client.post(f"{work_path}/{endpoint}", json=original_request)

            assert stale.status_code == 409, (stale.text, effects)
            assert stale.json()["detail"] == "work_item_owner_changed"
            assert stale.headers["X-Error-Code"] == "control_plane.work_item_owner_changed"
            assert effects == []
            current = await client.get(work_path, params={"company_id": company_id})
            assert current.status_code == 200
            assert current.json() == reassigned_work
            async with factory() as reader:
                approval, = (await reader.scalars(select(ApprovalRequestTable))).all()
                assert approval.approval_id == original_approval["approval_id"]
                assert approval.status == ApprovalStatus.APPROVED and approval.run_id is None
                assert "consumed_execution_id" not in approval.metadata_json
                assert await reader.scalar(select(AgentRunTable.run_id)) is None
                assert await reader.scalar(select(ExecutionLeaseTable.execution_id)) is None
                assert await reader.scalar(select(ExecutionReservationTable.execution_id)) is None
                assert await reader.scalar(select(BudgetUsageTable.usage_id)) is None
                audits = await ControlPlaneStores(reader).audit_events.list_audit_events(
                    company_id=company_id, target_type="execution", target_id=f"work:{work.work_item_id}",
                )
                conflict, = [audit for audit in audits if audit.detail.get("reason") == "work_item_owner_changed"]
                assert conflict.action == "execution.denied"
                assert conflict.detail["external_dispatch"] is False

            next_approval = await request_approval(request, owner=next_owner, agent_id=next_owner, user=next_user)
            assert next_approval["approval_id"] != original_approval["approval_id"]
            assert effects == []
            executed = await client.post(f"{work_path}/{endpoint}", json=request)

        assert executed.status_code == 200
        result = executed.json()
        assert result["work_item"]["owner_agent_id"] == next_owner
        assert result["work_item"]["owner_user_id"] == next_user
        assert result["work_item"]["status"] == "blocked"
        assert result["run"]["status"] == "succeeded"
        assert effects == [(next_owner, next_owner, next_user)]
        async with factory() as reader:
            approval = await reader.get(ApprovalRequestTable, next_approval["approval_id"])
            assert approval is not None and approval.run_id == result["run"]["run_id"]
            assert approval.metadata_json["consumed_execution_id"] == execution_id
            reservation, = (await reader.scalars(select(ExecutionReservationTable))).all()
            assert (reservation.execution_id, reservation.budget_id, reservation.state) == (
                execution_id, policy.budget_id, "settled",
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("denied", [True, False], ids=["denied", "storage-error"])
async def test_failed_settlement_never_retries_or_commits_a_partial_charge(
    execution_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    denied: bool,
) -> None:
    company_id = CompanyId("cmp_settlement_fault")
    async with execution_session_factory() as session:
        work, _ = await _seed_budgeted_report(session, company_id)

    attempts = []
    settle = SqlAlchemyExecutionGovernanceStore.settle

    async def execute_report(*args, **kwargs):
        return {"summary": "Report generated", "cost_usd": "0.10"}

    async def interrupt_settlement(store, ticket, **kwargs):
        attempts.append(ticket.run_id)
        await settle(store, ticket, **kwargs)
        if denied:
            raise ExecutionDenied("execution_run_not_found")
        raise RuntimeError("Storage unavailable")

    monkeypatch.setattr(ControlPlaneAgentRunner, "_execute_adapter", execute_report)
    monkeypatch.setattr(SqlAlchemyExecutionGovernanceStore, "settle", interrupt_settlement)
    app = FastAPI()
    app.include_router(create_control_plane_router(session_provider=execution_session_factory))
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test",
    ) as client:
        response = await client.post(
            f"/api/v1/control-plane/work-items/{work.work_item_id}/run", json={"company_id": company_id},
        )

    async with execution_session_factory() as reader:
        stores = ControlPlaneStores(reader)
        run, = await stores.agent_runs.list_agent_runs(company_id=company_id)
        assert run.status == AgentRunStatus.RUNNING
        assert not await stores.budgets.list_budget_usage(company_id=company_id)
        assert await reader.scalar(select(ExecutionReservationTable.state)) == "reserved"
        assert attempts == [run.run_id]
    assert response.status_code == (409 if denied else 500)
    if denied:
        assert response.json()["detail"] == "execution_run_not_found"


@pytest.mark.asyncio
@pytest.mark.parametrize("commit_policy_change", [True, False], ids=["committed", "rolled-back"])
async def test_postgres_claim_uses_refreshed_locked_budget_policy(commit_policy_change: bool) -> None:
    company_id = CompanyId(f"cmp_budget_refresh_{uuid4().hex[:12]}")
    async with _postgres_schema_factory("test_budget_refresh") as factory:
        async with factory() as first, factory() as second:
            work, policy = await _seed_budgeted_report(first, company_id)
            agent = await ControlPlaneStores(second).agent_registry.get_agent_role(
                company_id=company_id, agent_id=AgentRoleId("report-runner")
            )
            assert agent is not None
            loaded_policy = await second.get(BudgetPolicyTable, policy.budget_id)
            assert loaded_policy is not None

            changed_policy = await first.get(BudgetPolicyTable, policy.budget_id)
            assert changed_policy is not None
            changed_policy.limit_usd = 0.1
            if commit_policy_change:
                await first.commit()
            else:
                await first.rollback()

            try:
                ticket = await SqlAlchemyExecutionGovernanceStore(second).claim(
                    agent,
                    run_id="run_budget_refresh",
                    payload={"task": "refresh budget policy"},
                    work_item_id=work.work_item_id,
                    goal_id=None,
                    actor_id="human:operator",
                    idempotency_key="budget-policy-refresh",
                )
            except ExecutionDenied as exc:
                denial = exc
            else:
                denial = None
                await second.commit()

        async with factory() as reader:
            leases = (await reader.scalars(select(ExecutionLeaseTable))).all()
            reservations = (await reader.scalars(select(ExecutionReservationTable))).all()

        if commit_policy_change:
            assert denial is not None
            assert denial.reason == "execution_budget_exceeded"
            assert leases == []
            assert reservations == []
        else:
            assert denial is None
            assert ticket.execution_id
            assert len(leases) == 1
            assert len(reservations) == 1


@pytest.mark.asyncio
async def test_postgres_company_budget_serializes_distinct_work_item_claims() -> None:
    async with _postgres_schema_factory("test_budget_claim") as factory:
        company_id = f"cmp_{uuid4().hex[:20]}"
        async with factory() as session:
            stores = ControlPlaneStores(session)
            await stores.companies.create_company(
                CompanyContext(company_id=company_id, name="Concurrent Budget")
            )
            policy = await stores.budgets.create_budget_policy(
                BudgetPolicy(
                    company_id=company_id,
                    scope=BudgetScope.COMPANY,
                    period=BudgetPeriod.DAILY,
                    limit_usd=1.0,
                )
            )
            agents_and_work = []
            for index in range(2):
                agent_id = f"budget-agent-{index}-{uuid4().hex[:8]}"
                agent = await stores.agent_registry.create_agent_role(
                    AgentRole(
                        company_id=company_id,
                        agent_id=agent_id,
                        display_name=f"Budget Agent {index}",
                        adapter_type="process",
                        permissions=["work.execute", "adapter:process", "tool:wakeup"],
                        adapter_config={
                            "command": [sys.executable, "-c", "print('unused')"],
                            "max_cost_usd": 0.75,
                        },
                    )
                )
                work = await stores.work_items.create_work_item(
                    WorkItem(
                        company_id=company_id,
                        title=f"Independent budget item {index}",
                        status=WorkItemStatus.READY,
                        owner_agent_id=agent_id,
                    )
                )
                agents_and_work.append((agent, work))
            await session.commit()

        async def claim_once(agent: AgentRole, work: WorkItem, index: int):
            async with factory() as session:
                try:
                    ticket = await SqlAlchemyExecutionGovernanceStore(session).claim(
                        agent,
                        run_id=f"run_budget_claim_{index}_{uuid4().hex[:8]}",
                        payload={"task": "reserve company budget"},
                        work_item_id=work.work_item_id,
                        goal_id=None,
                        actor_id="human:operator",
                        idempotency_key=f"budget-reservation-{index}",
                    )
                    await session.commit()
                    return ticket
                except ExecutionDenied as exc:
                    await session.rollback()
                    return exc

        results = await asyncio.gather(
            *(claim_once(agent, work, index) for index, (agent, work) in enumerate(agents_and_work))
        )
        tickets = [value for value in results if not isinstance(value, ExecutionDenied)]
        denials = [value for value in results if isinstance(value, ExecutionDenied)]
        assert len(tickets) == 1
        assert len(denials) == 1
        assert denials[0].reason == "execution_budget_exceeded"

        async with factory() as session:
            reservations = (
                await session.scalars(
                    select(ExecutionReservationTable).where(
                        ExecutionReservationTable.budget_id == policy.budget_id,
                        ExecutionReservationTable.state == "reserved",
                    )
                )
            ).all()
        assert len(reservations) == 1
        assert sum(float(row.amount_usd) for row in reservations) == pytest.approx(0.75)


@contextmanager
def _observe_dependency_reads(session: AsyncSession, work: WorkItem):
    reads = []
    table = WorkItemTable.__table__

    def observe(_connection, _cursor, _sql, parameters, context, _executemany):
        query = context.compiled.statement if context.compiled is not None else None
        if not isinstance(query, Select) or not any(
            source.is_derived_from(table) for source in query.get_final_froms()
        ):
            return
        bindings = {
            value
            for parameter in parameters
            for value in (parameter if isinstance(parameter, (list, tuple)) else (parameter,))
            if isinstance(value, str)
        }
        # Claim also reads the work item itself.
        if bindings - {work.company_id} == {work.work_item_id}:
            return

        filters = {
            column.key
            for column in visitors.iterate(query.whereclause)
            if getattr(column, "table", None) is table
        }
        reads.append((filters, bindings))

    engine = session.get_bind()
    event.listen(engine, "before_cursor_execute", observe)
    try:
        yield reads
    finally:
        event.remove(engine, "before_cursor_execute", observe)


async def _claim_dependency_work(
    session: AsyncSession, agent: AgentRole, work: WorkItem
) -> ExecutionTicket:
    return await SqlAlchemyExecutionGovernanceStore(session).claim(
        agent,
        run_id=work.work_item_id,
        payload={"task": "Check dependency acceptance"},
        work_item_id=work.work_item_id,
        goal_id=None,
        actor_id="human:operator",
        idempotency_key=work.work_item_id,
    )


async def test_postgres_work_item_dependency_reads_are_bounded() -> None:
    company_id = "cmp_dependency_reads"
    dependency_ids = [f"wrk_dependency_{index:03d}" for index in range(100)]
    async with _postgres_schema_factory("test_dependency_reads") as factory:
        async with factory.begin() as session:
            agent, _ = await _seed_agent(
                session, company_id=company_id, agent_id="dependency-agent", command=[]
            )
            session.add_all(
                WorkItemTable(
                    work_item_id=dependency_id,
                    company_id=company_id,
                    title="Completed dependency",
                    status=WorkItemStatus.COMPLETED,
                )
                for dependency_id in dependency_ids
            )

        reads_by_case = {}
        for case, dependencies in (
            ("empty", []),
            ("one", dependency_ids[:1]),
            ("hundred", dependency_ids[::-1]),
            ("reordered_duplicates", [dependency_ids[2], dependency_ids[0], dependency_ids[2]]),
        ):
            work = WorkItem(
                company_id=company_id,
                title=f"Work with {case} dependencies",
                owner_agent_id=agent.agent_id,
                status=WorkItemStatus.READY,
                dependencies=dependencies,
            )
            async with factory.begin() as session:
                with _observe_dependency_reads(session, work) as create_reads:
                    created = await create_work_item_with_audit(
                        ControlPlaneStores(session).work_items, work, created_by="operator"
                    )
                assert created.dependencies == dependencies

            async with factory.begin() as session:
                with _observe_dependency_reads(session, work) as claim_reads:
                    ticket = await _claim_dependency_work(session, agent, work)
                assert not ticket.replay
                assert await session.scalar(
                    select(WorkItemTable.dependencies).where(
                        WorkItemTable.work_item_id == work.work_item_id
                    )
                ) == dependencies
            reads_by_case[case] = (dependencies, create_reads, claim_reads)

        assert {
            case: (len(create_reads), len(claim_reads))
            for case, (_, create_reads, claim_reads) in reads_by_case.items()
        } == {"empty": (0, 0), "one": (1, 1), "hundred": (1, 1), "reordered_duplicates": (1, 1)}
        for dependencies, create_reads, claim_reads in reads_by_case.values():
            for filters, bindings in create_reads + claim_reads:
                assert {"company_id", "work_item_id"} <= filters
                assert bindings - {WorkItemStatus.COMPLETED} == {company_id, *dependencies}


async def _assert_dependency_claim_denied(
    session: AsyncSession, agent: AgentRole, work: WorkItem
) -> None:
    with pytest.raises(ExecutionDenied, match="^work_item_dependency_not_accepted$") as caught:
        await _claim_dependency_work(session, agent, work)
    assert caught.value.status_code == 403
    execution_id = execution_identifier(agent.company_id, work.work_item_id)
    assert await session.get(ExecutionLeaseTable, execution_id) is None
    assert await session.scalar(
        select(ExecutionReservationTable.execution_id).where(
            ExecutionReservationTable.execution_id == execution_id
        )
    ) is None
    assert await session.scalar(
        select(WorkItemTable.status).where(WorkItemTable.work_item_id == work.work_item_id)
    ) == WorkItemStatus.READY
    audit = await ControlPlaneStores(session).audit_events.list_audit_events(
        company_id=work.company_id, target_type="execution", target_id=f"work:{work.work_item_id}"
    )
    assert [entry.action for entry in audit] == ["execution.denied"]


async def test_postgres_work_item_dependency_errors_preserve_input_order_and_deny_claim() -> None:
    company_id = "cmp_dependency_validation"
    foreign_company = "cmp_dependency_foreign"
    local_dependencies = {status: f"wrk_dependency_{status.value}" for status in WorkItemStatus}
    accepted = local_dependencies[WorkItemStatus.COMPLETED]
    missing, foreign = "wrk_dependency_missing", "wrk_dependency_foreign"
    dependency_ids = (*local_dependencies.values(), missing, foreign)
    vectors = [
        list(dependencies)
        for length in range(3)
        for dependencies in product(dependency_ids, repeat=length)
    ]
    vectors.extend([accepted, blocker, accepted] for blocker in dependency_ids if blocker != accepted)
    vectors.extend(([accepted, missing, foreign, missing], [accepted, foreign, missing, foreign]))

    async with _postgres_schema_factory("test_dependency_validation") as factory:
        async with factory.begin() as session:
            agent, _ = await _seed_agent(
                session, company_id=company_id, agent_id="dependency-agent", command=[], ceiling=0.25
            )
            stores = ControlPlaneStores(session)
            await stores.budgets.create_budget_policy(
                BudgetPolicy(
                    company_id=company_id,
                    scope=BudgetScope.COMPANY,
                    period=BudgetPeriod.DAILY,
                    limit_usd=1,
                )
            )
            await stores.companies.create_company(
                CompanyContext(company_id=foreign_company, name="Foreign company")
            )
            session.add_all(
                WorkItemTable(work_item_id=work_id, company_id=company_id, title=work_id, status=status)
                for status, work_id in local_dependencies.items()
            )
            session.add(
                WorkItemTable(
                    work_item_id=foreign,
                    company_id=foreign_company,
                    title=foreign,
                    status=WorkItemStatus.COMPLETED,
                )
            )

        for dependencies in vectors:
            work = WorkItem(
                company_id=company_id,
                title="Work with dependency cases",
                status=WorkItemStatus.READY,
                dependencies=dependencies,
            )
            first_invalid = next(
                (dependency_id for dependency_id in dependencies if dependency_id in (missing, foreign)),
                None,
            )
            try:
                async with factory.begin() as session:
                    stores = ControlPlaneStores(session)
                    if first_invalid is None:
                        created = await create_work_item_with_audit(
                            stores.work_items, work, created_by="operator"
                        )
                        assert created.dependencies == dependencies
                    else:
                        with pytest.raises(WorkItemDependencyNotFoundError) as caught:
                            await create_work_item_with_audit(stores.work_items, work, created_by="operator")
                        assert caught.value.args == (first_invalid,)
                        assert await session.get(WorkItemTable, work.work_item_id) is None
                        assert await stores.audit_events.list_audit_events(
                            company_id=company_id, work_item_id=work.work_item_id
                        ) == []
                        await stores.work_items.create_work_item(work)

                async with factory() as session:
                    assert await session.scalar(
                        select(WorkItemTable.dependencies).where(
                            WorkItemTable.work_item_id == work.work_item_id
                        )
                    ) == dependencies
                    if all(dependency_id == accepted for dependency_id in dependencies):
                        ticket = await _claim_dependency_work(session, agent, work)
                        assert not ticket.replay
                    else:
                        await _assert_dependency_claim_denied(session, agent, work)
            except (Exception, pytest.fail.Exception) as error:
                error.add_note(f"Dependencies: {dependencies!r}")
                raise


@pytest.mark.asyncio
@pytest.mark.parametrize("commit", [True, False], ids=["commit", "rollback"])
async def test_postgres_guarded_claim_rechecks_failed_close_after_waiting(commit: bool) -> None:
    company_id = "cmp_guarded_claim"
    async with _postgres_schema_factory("test_guarded_claim") as factory:
        async with factory.begin() as session:
            agent, _ = await _seed_agent(
                session, company_id=company_id, agent_id="guard", command=[]
            )
            work = await ControlPlaneStores(session).work_items.create_work_item(
                WorkItem(company_id=company_id, title="Pending dispatch", owner_agent_id=agent.agent_id)
            )

        async with factory() as closer, factory() as claimant:
            cached = await claimant.get(WorkItemTable, work.work_item_id)
            assert cached is not None and cached.status == WorkItemStatus.QUEUED
            writer_pid = await closer.scalar(text("SELECT pg_backend_pid()"))
            waiting_pid = await claimant.scalar(text("SELECT pg_backend_pid()"))
            await close_work_item(
                ControlPlaneStores(closer).work_items,
                company_id=company_id,
                work_item_id=work.work_item_id,
                status=WorkItemStatus.FAILED,
                actor_id="closer",
                reason="Operator stopped work before dispatch",
            )
            claim = asyncio.create_task(
                SqlAlchemyExecutionGovernanceStore(claimant).claim(
                    agent,
                    run_id="run_guarded_claim",
                    payload={},
                    work_item_id=work.work_item_id,
                    goal_id=None,
                    actor_id="operator",
                    idempotency_key="guarded-claim",
                    require_open_work_item=True,
                )
            )
            try:
                await _wait_for_transaction_lock(closer, writer_pid, waiting_pid)
                if commit:
                    await closer.commit()
                    with pytest.raises(ExecutionDenied, match="work_item_closed"):
                        await claim
                    assert cached.status == WorkItemStatus.FAILED
                    assert await claimant.scalar(select(ExecutionLeaseTable.execution_id)) is None
                else:
                    await closer.rollback()
                    assert not (await claim).replay
                    assert cached.status == WorkItemStatus.RUNNING
            finally:
                claim.cancel()
                await asyncio.gather(claim, return_exceptions=True)


async def test_postgres_work_item_claim_reads_current_dependency_status() -> None:
    company_id = "cmp_dependency_freshness"
    dependency_id = "wrk_cached_dependency"
    async with _postgres_schema_factory("test_dependency_freshness") as factory:
        async with factory.begin() as session:
            agent, _ = await _seed_agent(
                session, company_id=company_id, agent_id="dependency-agent", command=[]
            )
            session.add(
                WorkItemTable(
                    work_item_id=dependency_id,
                    company_id=company_id,
                    title="Previously completed dependency",
                    status=WorkItemStatus.COMPLETED,
                )
            )
            work = await ControlPlaneStores(session).work_items.create_work_item(
                WorkItem(
                    company_id=company_id,
                    title="Work with a cached dependency",
                    status=WorkItemStatus.READY,
                    dependencies=[dependency_id],
                )
            )

        async with factory() as claimant:
            cached = await claimant.get(WorkItemTable, dependency_id)
            assert cached is not None
            assert cached.status == WorkItemStatus.COMPLETED
            async with factory.begin() as writer:
                dependency = await writer.get(WorkItemTable, dependency_id)
                assert dependency is not None
                dependency.status = WorkItemStatus.FAILED

            assert cached.status == WorkItemStatus.COMPLETED
            assert await claimant.scalar(
                select(WorkItemTable.status).where(WorkItemTable.work_item_id == dependency_id)
            ) == WorkItemStatus.FAILED
            await _assert_dependency_claim_denied(claimant, agent, work)


@pytest.mark.asyncio
async def test_postgres_heartbeat_claim_rechecks_recent_completion_under_company_lock() -> None:
    async with _postgres_schema_factory("test_heartbeat_boundary") as factory:
        company_id = f"cmp_{uuid4().hex[:20]}"
        agent_id = f"heartbeat-{uuid4().hex[:16]}"
        async with factory() as session:
            stores = ControlPlaneStores(session)
            await stores.companies.create_company(
                CompanyContext(company_id=company_id, name="Heartbeat Boundary")
            )
            agent = await stores.agent_registry.create_agent_role(
                AgentRole(
                    company_id=company_id,
                    agent_id=agent_id,
                    display_name="Heartbeat Boundary Agent",
                    adapter_type="builtin",
                    adapter_config={
                        "heartbeat_enabled": True,
                        "heartbeat_interval_seconds": 60,
                    },
                )

            )
            first = await ControlPlaneAgentRunner(stores.agent_operations).wake(
                agent,
                input_payload={"trigger": "heartbeat", "heartbeat_interval_seconds": 60},
                actor_id="control-plane:scheduler",
                trigger="scheduled_heartbeat",
                idempotency_key="heartbeat-slot-before-boundary",
            )
            assert first.run_id
            await session.commit()

        async with factory() as session:
            stores = ControlPlaneStores(session)
            recent = await stores.agent_runs.get_agent_run(AgentRunId(first.run_id))
            reloaded_agent = await stores.agent_registry.get_agent_role(
                company_id=CompanyId(company_id), agent_id=AgentRoleId(agent_id)
            )
            assert recent is not None
            assert recent.status == "succeeded"
            assert reloaded_agent is not None
            with pytest.raises(ExecutionDenied, match="heartbeat_interval_not_elapsed"):
                await SqlAlchemyExecutionGovernanceStore(session).claim(
                    reloaded_agent,
                    run_id=f"run_heartbeat_adjacent_{uuid4().hex[:8]}",
                    payload={"trigger": "heartbeat", "heartbeat_interval_seconds": 60},
                    work_item_id=None,
                    goal_id=None,
                    actor_id="control-plane:scheduler",
                    idempotency_key="heartbeat-adjacent-fresh-key",
                )


async def _tick_heartbeat(
    factory: async_sessionmaker[AsyncSession], company_id: str, now: datetime
) -> list:
    async with factory() as session:
        results = await ControlPlaneHeartbeatScheduler(
            ControlPlaneStores(session).agent_operations
        ).run_due_once(company_id=company_id, now=now)
        await session.commit()
        return results


@pytest.mark.asyncio
async def test_postgres_heartbeat_review_keeps_original_slot_through_denial_and_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    company_id, agent_id = "cmp_heartbeat_review", "review-runner"
    base = datetime.now(UTC)
    original_key, original_payload = heartbeat_slot(agent_id, 60, base)
    calls = []

    async def execute(_runner, _agent, *, input_payload, **_kwargs):
        calls.append(input_payload)
        return {"summary": "Reviewed", "cost_usd": "0.10"}

    monkeypatch.setattr(ControlPlaneAgentRunner, "_execute_adapter", execute)
    async with _postgres_schema_factory("test_durable_heartbeat") as factory:
        async with factory() as session:
            stores = ControlPlaneStores(session)
            await stores.companies.create_company(CompanyContext(company_id=company_id, name="Test"))
            await stores.agent_registry.create_agent_role(
                AgentRole(
                    company_id=company_id,
                    agent_id=agent_id,
                    display_name="Review Runner",
                    adapter_type="http",
                    adapter_config={
                        "heartbeat_enabled": True,
                        "heartbeat_interval_seconds": 60,
                        "max_cost_usd": 0.1,
                    },
                    permissions=["work.execute", "adapter:http", "tool:wakeup"],
                    escalation_policy={"approval_required": True},
                )
            )
            await session.commit()

        concurrent = await asyncio.gather(
            _tick_heartbeat(factory, company_id, base),
            _tick_heartbeat(factory, company_id, base),
        )
        assert all(batch[0].error == "execution_approval_required" for batch in concurrent)
        async with factory() as session:
            await ControlPlaneStores(session).agent_registry.update_agent_role(
                company_id=CompanyId(company_id),
                agent_id=AgentRoleId(agent_id),
                values={"display_name": "Renamed Runner"},
            )
            await session.commit()
        across_slots = await _tick_heartbeat(factory, company_id, base + timedelta(minutes=3))
        assert across_slots[0].error == "execution_approval_required"
        assert calls == []
        async with factory() as session:
            stores = ControlPlaneStores(session)
            approvals = await stores.approvals.list_approvals(company_id=CompanyId(company_id))
            assert len(approvals) == 1
            approval = approvals[0]
            assert approval.metadata["execution_key"] == original_key
            assert approval.metadata["reviewed_parameters"] == original_payload
            await ApprovalGate(stores.approvals).approve(
                approval.approval_id,
                resolved_by="reviewer",
                reviewed_intent_hash=approval.metadata["execution_intent_hash"],
            )
            await session.commit()

        denied = await _tick_heartbeat(factory, company_id, base + timedelta(minutes=4))
        assert denied[0].error == "execution_budget_required"
        assert calls == []
        async with factory() as session:
            stores = ControlPlaneStores(session)
            assert (await stores.approvals.get_approval(approval.approval_id)).run_id is None
            await stores.budgets.create_budget_policy(
                BudgetPolicy(
                    company_id=company_id,
                    scope=BudgetScope.COMPANY,
                    period=BudgetPeriod.TOTAL,
                    limit_usd=1,
                )
            )
            await session.commit()

        resumed = await asyncio.gather(
            *[_tick_heartbeat(factory, company_id, base + timedelta(minutes=5)) for _ in range(2)]
        )
        assert calls == [original_payload]
        run_id = next(batch[0].run_id for batch in resumed if batch[0].status == "succeeded")
        async with factory() as session:
            stores = ControlPlaneStores(session)
            assert len(await stores.agent_operations.list_agent_runs(
                company_id=CompanyId(company_id), agent_id=agent_id
            )) == 1
            assert len(await stores.agent_operations.list_budget_usage(
                company_id=CompanyId(company_id), run_id=run_id
            )) == 1
            consumed = await stores.approvals.get_approval(approval.approval_id)
            assert consumed.run_id == run_id
            assert consumed.metadata["consumed_execution_id"]
            run = await session.get(AgentRunTable, run_id)
            assert run.input_event["payload"]["input"] == original_payload
            run.completed_at = base - timedelta(minutes=2)
            await session.commit()

        later = await _tick_heartbeat(factory, company_id, base + timedelta(minutes=7))
        assert later[0].error == "execution_approval_required"
        async with factory() as session:
            approvals = await ControlPlaneStores(session).approvals.list_approvals(
                company_id=CompanyId(company_id)
            )
            assert len(approvals) == 2
            assert approvals[0].metadata["execution_key"] != original_key
        assert calls == [original_payload]


@pytest.mark.parametrize(
    ("action", "old_status", "review_overrides"),
    [
        pytest.param("wakeup", "pending", None, id="legacy-pending"),
        pytest.param("wakeup", "approved", None, id="legacy-approved"),
        pytest.param(
            "wakeup", "approved", {"reviewed_intent_hash": None}, id="missing-confirmation",
        ),
        pytest.param(
            "wakeup", "approved", {"reviewed_intent_hash": "0" * 64}, id="mismatched-confirmation",
        ),
        pytest.param("wakeup", "approved", {"cost_ceiling_usd": "0.200000"}, id="modified-ceiling"),
        pytest.param("wakeup", "approved", {"reviewed_action": "status"}, id="modified-action"),
        pytest.param(
            "wakeup", "pending", {"execution_intent_hash": "0" * 64},
            id="foreign-scheduler-stale-digest",
        ),
        pytest.param("summarize", "pending", None, id="legacy-custom-pending"),
        pytest.param(
            "summarize", "pending", {"execution_intent_hash": "0" * 64},
            id="legacy-custom-pending-stale-digest",
        ),
        pytest.param("summarize", "approved", None, id="legacy-custom-approved"),
        pytest.param("wakeup", "rejected", None, id="legacy-rejected"),
        pytest.param("wakeup", "expired", None, id="legacy-expired"),
        pytest.param("summarize", "rejected", None, id="legacy-custom-rejected"),
        pytest.param("summarize", "expired", None, id="legacy-custom-expired"),
    ],
)
@pytest.mark.asyncio
async def test_postgres_scheduler_replaces_unverified_http_wakeup_review(
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    old_status: str,
    review_overrides: dict[str, str | None] | None,
) -> None:
    company_id, agent_id = CompanyId("cmp_unverified_heartbeat"), "heartbeat-runner"
    is_custom = action != "wakeup"
    base = datetime.now(UTC)
    calls = []

    async def execute(_runner, agent, *, input_payload, **_kwargs):
        calls.append((agent.adapter_config.get("action", "wakeup"), input_payload))
        return {"summary": "Dispatched", "cost_usd": "0.10"}

    monkeypatch.setattr(ControlPlaneAgentRunner, "_execute_adapter", execute)
    async with _postgres_schema_factory("test_unverified_heartbeat") as factory:
        async with factory() as session:
            stores = ControlPlaneStores(session)
            await stores.companies.create_company(CompanyContext(company_id=company_id, name="Test"))
            role = await stores.agent_registry.create_agent_role(
                AgentRole(
                    company_id=company_id,
                    agent_id=agent_id,
                    display_name=agent_id,
                    adapter_type="http",
                    adapter_config={
                        **({"action": action} if is_custom else {}),
                        "heartbeat_enabled": True,
                        "heartbeat_interval_seconds": 60,
                        "max_cost_usd": 0.1,
                    },
                    permissions=["work.execute", "adapter:http", f"tool:{action}"],
                    escalation_policy={"approval_required": True},
                )
            )
            await stores.budgets.create_budget_policy(
                BudgetPolicy(
                    company_id=company_id,
                    scope=BudgetScope.COMPANY,
                    period=BudgetPeriod.TOTAL,
                    limit_usd=1,
                )
            )
            await session.commit()

        (initial,) = await _tick_heartbeat(factory, company_id, base)
        assert initial.error == "execution_approval_required"
        async with factory() as session:
            previous = await session.scalar(select(ApprovalRequestTable))
            assert previous is not None
            assert previous.status == "pending"
            previous_id = previous.approval_id
            metadata = {
                **previous.metadata_json,
                "heartbeat_review_version": None,
                "heartbeat_custom_action": None,
                "reviewed_action": None,
                "reviewed_intent_hash": None,
            }
            if review_overrides is not None and not is_custom:
                metadata.update(
                    heartbeat_review_version=1,
                    reviewed_action="wakeup",
                )
                if old_status == "approved":
                    metadata["reviewed_intent_hash"] = metadata["execution_intent_hash"]
            metadata.update(review_overrides or {})
            # Seed legacy or invalid review rows.
            stored_metadata = {
                field: value for field, value in metadata.items() if value is not None
            }
            previous.metadata_json = stored_metadata
            resolved_at = datetime.now(UTC)
            if old_status == "expired":
                previous.expires_at = base - timedelta(seconds=1)
            elif old_status in {"approved", "rejected"}:
                previous.status = old_status
                previous.resolved_by = "reviewer"
                previous.resolved_at = resolved_at
                previous.updated_at = resolved_at
            await session.commit()

        if old_status in {"rejected", "expired"}:
            (same_slot,) = await _tick_heartbeat(factory, company_id, base)
            assert same_slot.error == "heartbeat_occurrence_closed"
            assert calls == []
            async with factory() as session:
                (closed,) = await ControlPlaneStores(session).approvals.list_approvals(company_id=company_id)
                assert closed.approval_id == previous_id
                assert closed.status == old_status
            return

        next_tick = base + timedelta(minutes=3)
        if (
            (is_custom and old_status == "pending")
            or "execution_intent_hash" in (review_overrides or {})
        ):
            token = _current_operator.set(
                OperatorPrincipal("scheduler:b", frozenset({company_id}), frozenset())
            )
            try:
                (foreign_outcome,) = await _tick_heartbeat(factory, company_id, next_tick)
            finally:
                _current_operator.reset(token)
            assert foreign_outcome.error == "execution_approval_owned_by_another_actor"
            async with factory() as session:
                stores = ControlPlaneStores(session)
                (preserved,) = await stores.approvals.list_approvals(company_id=company_id)
                assert preserved.approval_id == previous_id
                assert preserved.requested_by == "control-plane:scheduler"
                assert preserved.status == "pending"
                assert preserved.metadata == stored_metadata
                stored_role = await session.get(AgentRoleTable, role.role_id)
                assert stored_role is not None
                assert stored_role.heartbeat_approval_id == previous_id
        (outcome,) = await _tick_heartbeat(factory, company_id, next_tick)
        assert calls == []
        assert outcome.error == "execution_approval_required"
        async with factory() as session:
            stores = ControlPlaneStores(session)
            reviews = await stores.approvals.list_approvals(company_id=company_id)
            assert len(reviews) == 2
            fresh, retired = reviews
            assert fresh.approval_id != previous_id
            assert fresh.status == "pending"
            next_key, next_payload = heartbeat_slot(agent_id, 60, next_tick)
            assert fresh.metadata["execution_key"] == next_key
            assert fresh.metadata["reviewed_parameters"] == next_payload
            if is_custom:
                assert fresh.metadata["heartbeat_custom_action"] is True
                assert "heartbeat_review_version" not in fresh.metadata
                assert "reviewed_action" not in fresh.metadata
                assert action not in json.dumps(fresh.metadata)
            else:
                assert fresh.metadata["heartbeat_review_version"] == 1
                assert fresh.metadata["reviewed_action"] == "wakeup"
            assert fresh.metadata["cost_ceiling_usd"] == "0.100000"
            assert "reviewed_intent_hash" not in fresh.metadata
            stored_role = await session.get(AgentRoleTable, role.role_id)
            assert stored_role is not None
            assert stored_role.heartbeat_approval_id == fresh.approval_id

            assert retired.approval_id == previous_id
            assert retired.run_id is None
            if old_status == "approved":
                assert retired.status == "approved"
                assert retired.resolved_by == "reviewer"
                assert retired.resolved_at == resolved_at
                assert retired.metadata == stored_metadata
            else:
                assert retired.status == "cancelled"
            assert not await stores.agent_operations.list_agent_runs(company_id=company_id)

        if is_custom:
            (pending,) = await _tick_heartbeat(factory, company_id, next_tick)
            assert pending.error == "execution_approval_required"
            assert calls == []
            async with factory() as session:
                stores = ControlPlaneStores(session)
                assert not await stores.budgets.list_budget_usage(company_id=company_id)
                assert await session.scalar(select(ExecutionReservationTable).limit(1)) is None
                decision = await ApprovalGate(stores.approvals).approve(
                    fresh.approval_id, resolved_by="reviewer",
                )
                assert decision.approved
                await session.commit()

            (resumed,) = await _tick_heartbeat(factory, company_id, next_tick)
            assert resumed.status == "succeeded"
            await _tick_heartbeat(factory, company_id, next_tick)
            assert calls == [(action, next_payload)]
            async with factory() as session:
                stores = ControlPlaneStores(session)
                reviews = await stores.approvals.list_approvals(company_id=company_id)
                assert len(reviews) == 2
                consumed = await stores.approvals.get_approval(fresh.approval_id)
                assert consumed is not None
                assert consumed.status == "approved"
                assert consumed.run_id == resumed.run_id
                assert "reviewed_intent_hash" not in consumed.metadata
                (run,) = await stores.agent_operations.list_agent_runs(company_id=company_id)
                assert run.run_id == resumed.run_id
                assert len(await stores.budgets.list_budget_usage(company_id=company_id)) == 1


@pytest.mark.parametrize(
    "old_state",
    ["legacy", "rejected", "expired", "pending_expired", "restored", "lifecycle", "pending_restored",
     "pending_lifecycle"],
)
@pytest.mark.asyncio
async def test_scheduler_requests_new_review_when_prior_review_is_ineligible(
    execution_session_factory, old_state,
) -> None:
    company_id, agent_id = "cmp_regovern", "heartbeat-runner"
    base = datetime.now(UTC)
    interval = 7 * 24 * 3600
    factory = execution_session_factory
    async with factory() as session:
        stores = ControlPlaneStores(session)
        await stores.companies.create_company(CompanyContext(company_id=company_id, name="Test"))
        agent = await stores.agent_registry.create_agent_role(
            AgentRole(
                company_id=company_id,
                agent_id=agent_id,
                display_name="Test Runner",
                adapter_config={"heartbeat_enabled": True, "heartbeat_interval_seconds": interval},
                escalation_policy={"approval_required": True},
            )
        )
        await session.commit()
        if old_state == "legacy":
            key, payload = heartbeat_slot(agent_id, interval, base)
            with pytest.raises(AgentWakeupError, match="execution_approval_required"):
                await ControlPlaneAgentRunner(stores.agent_operations).wake(
                    agent, input_payload=payload, actor_id="control-plane:scheduler",
                    trigger=SCHEDULED_HEARTBEAT, idempotency_key=key,
                )
    if old_state != "legacy":
        initial = await _tick_heartbeat(factory, company_id, base)
        assert initial[0].error == "execution_approval_required"

    async with factory() as session:
        stores = ControlPlaneStores(session)
        previous = (await stores.approvals.list_approvals(company_id=CompanyId(company_id)))[0]
        gate = ApprovalGate(stores.approvals)
        if old_state == "rejected":
            await gate.reject(previous.approval_id, resolved_by="reviewer")
        elif not old_state.startswith("pending_"):
            await gate.approve(previous.approval_id, resolved_by="reviewer")
        if old_state.endswith("expired"):
            review = await session.get(ApprovalRequestTable, previous.approval_id)
            review.expires_at = base - timedelta(seconds=1)
        if old_state.endswith("restored"):
            for enabled in (False, True):
                await stores.agent_registry.update_agent_role(
                    company_id=CompanyId(company_id),
                    agent_id=AgentRoleId(agent_id),
                    values={"adapter_config": {**agent.adapter_config, "heartbeat_enabled": enabled}},
                )
                await session.commit()
        if old_state.endswith("lifecycle"):
            for status in ("paused", "active"):
                await stores.agent_registry.update_agent_role_status(
                    company_id=CompanyId(company_id), agent_id=AgentRoleId(agent_id), status=status
                )
                await session.commit()
        await session.commit()

    if old_state in {"rejected", "expired", "pending_expired"}:
        repeated_slot = await _tick_heartbeat(factory, company_id, base)
        assert repeated_slot[0].error == "heartbeat_occurrence_closed"
        async with factory() as session:
            assert len(await ControlPlaneStores(session).approvals.list_approvals(
                company_id=CompanyId(company_id)
            )) == 1
            for enabled in (False, True):
                await ControlPlaneStores(session).agent_registry.update_agent_role(
                    company_id=CompanyId(company_id),
                    agent_id=AgentRoleId(agent_id),
                    values={"adapter_config": {**agent.adapter_config, "heartbeat_enabled": enabled}},
                )
            await session.commit()
        after_reset = await _tick_heartbeat(factory, company_id, base)
        assert after_reset[0].error == "heartbeat_occurrence_closed"
        base += timedelta(seconds=interval)
    repeated = await _tick_heartbeat(factory, company_id, base)
    assert repeated[0].error == "execution_approval_required"
    async with factory() as session:
        stores = ControlPlaneStores(session)
        reviews = await stores.approvals.list_approvals(company_id=CompanyId(company_id))
        assert len(reviews) == 2
        assert reviews[0].approval_id != previous.approval_id
        assert reviews[0].status == "pending"
        assert reviews[1].run_id is None
        assert not await stores.agent_operations.list_agent_runs(company_id=CompanyId(company_id))
        terminal_status = {
            "pending_expired": "expired",
            "pending_restored": "cancelled",
            "pending_lifecycle": "cancelled",
            "rejected": "rejected",
        }.get(old_state, "approved")
        assert reviews[1].status == terminal_status
        if old_state.startswith("pending_"):
            events = await stores.agent_operations.list_audit_events(company_id=CompanyId(company_id))
            transitions = [
                event for event in events
                if event.target_id == previous.approval_id
                and event.action == f"approval.{terminal_status}"
            ]
            assert len(transitions) == 1
            assert transitions[0].detail["from_status"] == "pending"


@pytest.mark.asyncio
async def test_postgres_foreign_scheduler_actor_preserves_the_original_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    company_id, agent_id = "cmp_heartbeat_actor", "heartbeat-runner"
    base = datetime.now(UTC)
    key, payload = heartbeat_slot(agent_id, 60, base)
    calls = []

    async def execute(_runner, _agent, *, input_payload, **_kwargs):
        calls.append(input_payload)
        return {"summary": "Reviewed", "cost_usd": "0"}

    monkeypatch.setattr(ControlPlaneAgentRunner, "_execute_adapter", execute)
    async with _postgres_schema_factory("test_heartbeat_actor") as factory:
        async with factory() as session:
            stores = ControlPlaneStores(session)
            await stores.companies.create_company(CompanyContext(company_id=company_id, name="Test"))
            agent = await stores.agent_registry.create_agent_role(
                AgentRole(
                    company_id=company_id,
                    agent_id=agent_id,
                    display_name=agent_id,
                    adapter_config={"heartbeat_enabled": True, "heartbeat_interval_seconds": 60},
                    escalation_policy={"approval_required": True},
                )
            )
            await session.commit()

        async def tick_as(actor: str, now: datetime):
            token = _current_operator.set(
                OperatorPrincipal(actor, frozenset({company_id}), frozenset())
            )
            try:
                return (await _tick_heartbeat(factory, company_id, now))[0]
            finally:
                _current_operator.reset(token)

        assert (await tick_as("scheduler:a", base)).error == "execution_approval_required"
        assert (await tick_as("scheduler:b", base)).error == "execution_approval_owned_by_another_actor"
        async with factory() as session:
            stores = ControlPlaneStores(session)
            review, = await stores.approvals.list_approvals(company_id=CompanyId(company_id))
            assert review.requested_by == "scheduler:a"
            await ApprovalGate(stores.approvals).approve(review.approval_id, resolved_by="reviewer")
            await session.commit()

        later = base + timedelta(minutes=4)
        assert (await tick_as("scheduler:b", later)).error == "execution_approval_owned_by_another_actor"
        async with factory() as session:
            stores = ControlPlaneStores(session)
            with pytest.raises(AgentWakeupError, match="execution_approval_required"):
                await ControlPlaneAgentRunner(stores.agent_operations).wake(
                    agent, input_payload=payload, actor_id="scheduler:a", idempotency_key=key,
                )
        assert calls == []
        resumed = await tick_as("scheduler:a", later)
        assert resumed.status == "succeeded"
        assert calls == [payload]
        async with factory() as session:
            stores = ControlPlaneStores(session)
            reviews = await stores.approvals.list_approvals(company_id=CompanyId(company_id))
            scheduled = [r for r in reviews if r.metadata.get("execution_namespace") == SCHEDULED_HEARTBEAT]
            assert [r.approval_id for r in scheduled] == [review.approval_id]
            assert scheduled[0].run_id == resumed.run_id
            assert scheduled[0].resolved_by == "reviewer"
            assert [r.status for r in reviews].count("approved") == 1
            events = await stores.agent_operations.list_audit_events(company_id=CompanyId(company_id))
            assert [
                event.target_id for event in events if event.action == "approval.granted"
            ] == [review.approval_id]
            assert not any(
                event.detail.get("reason") == "execution_approval_owned_by_another_actor"
                for event in events
            )


@pytest.mark.asyncio
async def test_postgres_heartbeat_cadence_change_distinguishes_legacy_collision_from_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    company_id, agent_id = "cmp_slot_cadence", "heartbeat-runner"
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    index = (datetime.now(UTC) - epoch) // timedelta(seconds=301) - 10
    old_start = epoch + timedelta(seconds=index * 300)
    new_start = epoch + timedelta(seconds=index * 301)
    old_key, old_payload = heartbeat_slot(agent_id, 300, old_start)
    new_key, new_payload = heartbeat_slot(agent_id, 301, new_start)
    legacy_key = legacy_heartbeat_key(agent_id, old_payload)
    assert legacy_heartbeat_key(agent_id, new_payload) == legacy_key
    calls = []

    async def execute(_runner, _agent, *, input_payload, **_kwargs):
        calls.append(input_payload)
        return {"summary": "Finished", "cost_usd": "0"}

    monkeypatch.setattr(ControlPlaneAgentRunner, "_execute_adapter", execute)
    async with _postgres_schema_factory("test_heartbeat_key_rollout") as factory:
        async with factory() as session:
            stores = ControlPlaneStores(session)
            await stores.companies.create_company(CompanyContext(company_id=company_id, name="Test"))
            agent = await stores.agent_registry.create_agent_role(
                AgentRole(
                    company_id=company_id,
                    agent_id=agent_id,
                    display_name=agent_id,
                    adapter_config={"heartbeat_enabled": True, "heartbeat_interval_seconds": 300},
                )
            )
            await session.commit()
            runner = ControlPlaneAgentRunner(stores.agent_operations)
            legacy = await runner.wake(
                agent, input_payload=old_payload, actor_id="control-plane:scheduler",
                idempotency_key=legacy_key, trigger=SCHEDULED_HEARTBEAT,
            )
            await session.commit()
            replay = await runner.wake(
                agent, input_payload=old_payload, actor_id="control-plane:scheduler",
                idempotency_key=old_key, trigger=SCHEDULED_HEARTBEAT, scheduled_heartbeat=True,
            )
            assert replay.run_id == legacy.run_id
            with pytest.raises(AgentWakeupError, match="idempotency_key_conflict"):
                await runner.wake(
                    agent, input_payload=old_payload, actor_id="other-scheduler",
                    idempotency_key=old_key, trigger=SCHEDULED_HEARTBEAT, scheduled_heartbeat=True,
                )
            agent = await stores.agent_registry.update_agent_role(
                company_id=CompanyId(company_id),
                agent_id=AgentRoleId(agent_id),
                values={"adapter_config": {**agent.adapter_config, "heartbeat_interval_seconds": 301}},
            )
            await session.commit()
            with pytest.raises(AgentWakeupError, match="heartbeat_interval_not_elapsed"):
                await runner.wake(
                    agent, input_payload=new_payload, actor_id="control-plane:scheduler",
                    idempotency_key=new_key, trigger=SCHEDULED_HEARTBEAT, scheduled_heartbeat=True,
                )
            historical = await session.get(AgentRunTable, legacy.run_id)
            historical.started_at = old_start
            historical.completed_at = old_start + timedelta(seconds=1)
            await session.commit()

        assert calls == [old_payload]
        later, = await _tick_heartbeat(factory, company_id, new_start)
        assert later.status == "succeeded"
        assert later.run_id != legacy.run_id
        async with factory() as session:
            stores = ControlPlaneStores(session)
            runner = ControlPlaneAgentRunner(stores.agent_operations)
            replay = await runner.wake(
                agent, input_payload=new_payload, actor_id="control-plane:scheduler",
                idempotency_key=new_key, trigger=SCHEDULED_HEARTBEAT, scheduled_heartbeat=True,
            )
            assert replay.run_id == later.run_id
            assert calls == [old_payload, new_payload]
            assert await session.get(
                ExecutionLeaseTable,
                execution_identifier(company_id, new_key, namespace=SCHEDULED_HEARTBEAT),
            ) is not None
            manual = await runner.wake(
                agent, input_payload={"task": "manual"}, actor_id="operator", idempotency_key=new_key,
            )
            assert manual.run_id != later.run_id
            await session.commit()
            work = await stores.work_items.create_work_item(
                WorkItem(company_id=company_id, title="Native fixture", status=WorkItemStatus.READY)
            )
            native = await stores.executions.claim(
                agent, run_id="run_native_namespace", payload={"intent": "native"},
                work_item_id=work.work_item_id, goal_id=None, actor_id="operator",
                idempotency_key=new_key, namespace=DELIVERY_TRIGGER,
            )
            assert not native.replay
            assert native.execution_id == execution_identifier(company_id, new_key, namespace=DELIVERY_TRIGGER)
            assert len({
                execution_identifier(company_id, new_key, namespace=SCHEDULED_HEARTBEAT),
                execution_identifier(company_id, new_key),
                native.execution_id,
            }) == 3


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.asyncio
async def test_postgres_scheduler_reports_only_abandoned_heartbeat_and_fences_old_owner(
    historical: bool,
) -> None:
    company_id = "cmp_heartbeat_recovery"
    base = datetime.now(UTC)
    async with _postgres_schema_factory("test_scheduled_recovery") as factory:
        tickets = {}
        async with factory() as session:
            stores = ControlPlaneStores(session)
            await stores.companies.create_company(CompanyContext(company_id=company_id, name="Test"))
            for agent_id, scheduled in [("heartbeat-owner", True), ("manual-owner", False)]:
                agent = await stores.agent_registry.create_agent_role(
                    AgentRole(
                        company_id=company_id,
                        agent_id=agent_id,
                        display_name=agent_id,
                        adapter_config={"heartbeat_enabled": True, "heartbeat_interval_seconds": 60},
                    )
                )
                key, payload = heartbeat_slot(agent_id, 60, base)
                if historical and scheduled:
                    key = legacy_heartbeat_key(agent_id, payload)
                run_id = f"run_{agent_id}"
                tickets[agent_id] = await stores.executions.claim(
                    agent, run_id=run_id, payload=payload, work_item_id=None, goal_id=None,
                    actor_id="control-plane:scheduler", idempotency_key=key,
                    scheduled_heartbeat=scheduled and not historical,
                )
                await start_agent_wakeup_run(
                    stores.agent_operations, agent, input_payload=payload,
                    actor_id="control-plane:scheduler", trace_id="trace_abandoned",
                    goal_id=None, work_item_id=None,
                    trigger=SCHEDULED_HEARTBEAT if scheduled else "manual_wakeup",
                    run_id=run_id,
                )
            await session.commit()

        assert {
            outcome.skipped_reason for outcome in await _tick_heartbeat(factory, company_id, base)
        } == {"already_running"}
        async with factory() as session:
            stores = ControlPlaneStores(session)
            work = await stores.work_items.create_work_item(
                WorkItem(company_id=company_id, title="Independent work for the heartbeat role")
            )
            # A work-linked run can finish while the same role owns a heartbeat lease.
            await stores.agent_runs.create_agent_run(
                AgentRun(
                    company_id=company_id, agent_id="heartbeat-owner",
                    work_item_id=work.work_item_id, status=AgentRunStatus.SUCCEEDED,
                    completed_at=datetime.now(UTC),
                )
            )
            for ticket in tickets.values():
                lease = await session.get(ExecutionLeaseTable, ticket.execution_id)
                lease.expires_at = base - timedelta(seconds=1)
            await session.commit()

        owned, manual = tickets["heartbeat-owner"], tickets["manual-owner"]
        async with factory() as stale_session:
            stale_lease = await stale_session.get(ExecutionLeaseTable, owned.execution_id)
            assert stale_lease.state == "running"
            outcomes = {r.agent_id: r for r in await _tick_heartbeat(factory, company_id, base)}
            assert outcomes["heartbeat-owner"].status == "skipped"
            assert outcomes["heartbeat-owner"].skipped_reason == "execution_recovery_required"
            assert outcomes["heartbeat-owner"].run_id == owned.run_id
            assert outcomes["manual-owner"].skipped_reason == "already_running"
            assert outcomes["manual-owner"].run_id is None

            async with factory() as session:
                untouched = await session.get(ExecutionLeaseTable, manual.execution_id)
                assert untouched.state == "running"
                store = SqlAlchemyExecutionGovernanceStore(session)
                await store.recover(
                    run_id=owned.run_id, company_id=company_id,
                    reason="Verified downstream outcome", actor_id="reviewer",
                )
                await session.commit()
            with pytest.raises(ExecutionDenied, match="execution_owner_lost"):
                await SqlAlchemyExecutionGovernanceStore(stale_session).mark_uncertain(owned)
            assert stale_lease.state == "failed"
            assert stale_lease.owner_id != owned.owner_id
            stale_manual = await stale_session.get(ExecutionLeaseTable, manual.execution_id)
            assert stale_manual.state == "running"
            async with factory() as session:
                await SqlAlchemyExecutionGovernanceStore(session).settle(
                    manual, cost_usd=manual.ceiling_usd, failed=False
                )
                await session.commit()
            with pytest.raises(ExecutionDenied, match="execution_owner_lost"):
                await SqlAlchemyExecutionGovernanceStore(stale_session).mark_uncertain(manual)
            assert stale_manual.state == "succeeded"
            assert stale_manual.owner_id == manual.owner_id


@pytest.mark.parametrize("first_status", ["succeeded", "failed"])
@pytest.mark.asyncio
async def test_postgres_heartbeat_settles_before_next_role_and_recovers_from_database_error(
    monkeypatch: pytest.MonkeyPatch, first_status: str,
) -> None:
    company_id = CompanyId("cmp_heartbeat_boundary")
    paused = asyncio.Event()
    resume = asyncio.Event()
    visited = []

    async def execute(_runner, _agent, **_kwargs):
        if len(visited) == 1 and first_status == "failed":
            raise AgentWakeupError("synthetic_adapter_failure", status_code=502)
        return {"summary": "Finished", "cost_usd": "0.10"}

    monkeypatch.setattr(ControlPlaneAgentRunner, "_execute_adapter", execute)
    async with _postgres_schema_factory("test_heartbeat_commit") as factory:
        async with factory() as session:
            stores = ControlPlaneStores(session)
            await stores.companies.create_company(CompanyContext(company_id=company_id, name="Test"))
            await stores.budgets.create_budget_policy(
                BudgetPolicy(
                    company_id=company_id, scope=BudgetScope.COMPANY, period=BudgetPeriod.TOTAL,
                    limit_usd=1,
                )
            )
            for agent_id in ("first", "second", "third"):
                await stores.agent_registry.create_agent_role(
                    AgentRole(
                        company_id=company_id,
                        agent_id=agent_id,
                        display_name=agent_id,
                        adapter_type="http",
                        adapter_config={"heartbeat_enabled": True, "max_cost_usd": 0.1},
                        permissions=["work.execute", "adapter:http", "tool:wakeup"],
                    )
                )
            await session.commit()

            class BoundaryRunner(ControlPlaneAgentRunner):
                async def wake(self, agent, **kwargs):
                    visited.append(agent.agent_id)
                    if len(visited) == 2:
                        paused.set()
                        await resume.wait()
                        await session.execute(text("SELECT 1 / 0"))
                    return await super().wake(agent, **kwargs)

            async def tick():
                results = await ControlPlaneHeartbeatScheduler(
                    stores.agent_operations, runner=BoundaryRunner(stores.agent_operations)
                ).run_due_once(company_id=company_id)
                await session.commit()
                return results

            async with asyncio.TaskGroup() as tasks:
                running = tasks.create_task(tick())
                await asyncio.wait_for(paused.wait(), timeout=10)
                async with factory() as reader:
                    reader_stores = ControlPlaneStores(reader)
                    first_run, = await reader_stores.agent_operations.list_agent_runs(
                        company_id=company_id, agent_id=visited[0]
                    )
                    assert first_run.status == first_status
                    assert len(await reader_stores.artifacts.list_artifacts(
                        company_id=company_id, run_id=first_run.run_id
                    )) == 1
                    charge, = await reader_stores.agent_operations.list_budget_usage(
                        company_id=company_id, run_id=first_run.run_id
                    )
                    assert charge.cost_usd == pytest.approx(0.1)
                    assert not await reader_stores.agent_operations.list_agent_runs(
                        company_id=company_id, agent_id=visited[1]
                    )
                resume.set()
            results = running.result()
            assert [result.status for result in results] == [first_status, "failed", "succeeded"]
            assert results[1].error == "heartbeat_execution_failed"


@pytest.mark.parametrize("ceiling", [0.0, 0.3])
@pytest.mark.parametrize("estimated", [False, True])
@pytest.mark.asyncio
async def test_reported_costs_preserve_actual_and_conservative_estimate_classification(
    execution_session_factory, monkeypatch, ceiling, estimated
):
    monkeypatch.setattr("shared.config.settings.control_plane_local_adapter_enabled", True)
    monkeypatch.setattr(
        "shared.config.settings.control_plane_local_adapter_allowlist", "process:metered-cost"
    )
    async with execution_session_factory() as session:
        agent, _ = await _seed_agent(
            session,
            company_id="cmp_metered",
            agent_id="metered-cost",
            command=[sys.executable, "-c", "pass"],
            ceiling=ceiling,
        )
        stores = ControlPlaneStores(session)
        await stores.budgets.create_budget_policy(
            BudgetPolicy(
                company_id=agent.company_id,
                scope=BudgetScope.COMPANY,
                period=BudgetPeriod.DAILY,
                limit_usd=10,
            )
        )
        agent.adapter_config["contract_version"] = "1.0"
        response = {
            "schema_version": "1.0",
            "status": "succeeded",
            "summary": "metered output",
            "output": {"report": "ready"},
            "cost_usd": ceiling / 2 if estimated else ceiling,
            "cost_is_estimate": estimated,
        }
        agent.adapter_config["command"] = [
            sys.executable,
            "-c",
            f"print({json.dumps(response)!r})",
        ]
        from shared.control_plane.tables import AgentRoleTable

        persisted = await session.scalar(
            select(AgentRoleTable).where(
                AgentRoleTable.company_id == agent.company_id,
                AgentRoleTable.agent_id == agent.agent_id,
            )
        )
        assert persisted is not None
        persisted.adapter_config = agent.adapter_config
        await session.flush()
        await ControlPlaneAgentRunner(stores.agent_operations).wake(
            agent, idempotency_key="metered-zero", actor_id="operator"
        )
        charges = await stores.budgets.list_budget_usage(company_id=CompanyId(agent.company_id))
        assert len(charges) == 1
        assert charges[0].cost_usd == ceiling
        assert charges[0].metadata["charged_ceiling"] is estimated
