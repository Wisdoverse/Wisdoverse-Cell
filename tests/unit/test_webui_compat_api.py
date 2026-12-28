from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agents.requirement_manager.api import webui
from agents.requirement_manager.api.webui import router
from agents.requirement_manager.core.webui_ports import WebUIControlPlaneQueryStore
from agents.requirement_manager.core.webui_queries import WebUIQueryService
from shared.config import settings
from shared.control_plane.models import (
    AgentRole,
    AgentRun,
    AgentRunStatus,
    ApprovalCategory,
    ApprovalRequest,
    ApprovalStatus,
    CompanyContext,
    WorkItem,
    WorkItemStatus,
)
from shared.control_plane.store_factory import ControlPlaneStores
from shared.control_plane.tables import control_plane_metadata

aiosqlite = pytest.importorskip("aiosqlite", reason="aiosqlite not installed")


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


async def _install_control_plane_manager(monkeypatch, seed=None):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(control_plane_metadata.create_all)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    if seed is not None:
        async with session_factory() as session:
            stores = ControlPlaneStores(session)
            await seed(stores)
            await session.commit()

    @asynccontextmanager
    async def session_provider():
        async with session_factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    class TestControlPlaneManager:
        def session(self):
            return session_provider()

    monkeypatch.setattr(webui, "control_plane_db_manager", TestControlPlaneManager())
    return engine


async def _seed_runtime_roles(stores: ControlPlaneStores) -> None:
    company_id = settings.control_plane_company_id
    await stores.companies.create_company(
        CompanyContext(
            company_id=company_id,
            name="Wisdoverse Cell",
            mission="AI-native company operations",
        )
    )
    await stores.agent_registry.create_agent_role(
        AgentRole(
            company_id=company_id,
            agent_id="requirement-manager",
            display_name="Requirement Manager",
            role="requirement_manager",
            domain="product",
            status="active",
        )
    )
    await stores.agent_registry.create_agent_role(
        AgentRole(
            company_id=company_id,
            agent_id="qa-agent",
            display_name="QA Agent",
            role="qa",
            domain="quality",
            status="paused",
        )
    )


async def _seed_runtime_records(stores: ControlPlaneStores) -> None:
    await _seed_runtime_roles(stores)
    await stores.agent_runs.create_agent_run(
        AgentRun(
            company_id=settings.control_plane_company_id,
            agent_id="requirement-manager",
            status=AgentRunStatus.RUNNING,
        )
    )


@pytest.mark.asyncio
async def test_list_agent_runtime_statuses_uses_control_plane_records(monkeypatch) -> None:
    engine = await _install_control_plane_manager(monkeypatch, _seed_runtime_records)
    app = FastAPI()
    app.include_router(router)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/api/v1/agents")

    body = response.json()
    assert response.status_code == 200
    assert body["total"] == 2
    requirement_manager = next(
        agent for agent in body["agents"] if agent["agent_id"] == "requirement-manager"
    )
    assert requirement_manager["status"] == "running"
    assert requirement_manager["task_count"] == 1
    assert {"status", "health", "task_count", "pending_count", "error_count"} <= set(
        body["agents"][0]
    )

    async with engine.begin() as conn:
        await conn.run_sync(control_plane_metadata.drop_all)
    await engine.dispose()


@pytest.mark.asyncio
async def test_list_agent_runtime_statuses_projects_records_in_role_order() -> None:
    company_id = "test-company"
    start = datetime(2026, 12, 25, tzinfo=UTC)
    store = AsyncMock(spec=WebUIControlPlaneQueryStore)
    store.list_agent_roles.return_value = [
        AgentRole(company_id=company_id, agent_id=agent_id, display_name=agent_id)
        for agent_id in ("empty-agent", "qa-agent", "dev-agent")
    ]
    store.list_agent_runs.return_value = [
        AgentRun(
            company_id=company_id,
            agent_id=agent_id,
            status=status,
            started_at=start.replace(hour=started),
            completed_at=completed_at,
        )
        for agent_id, status, started, completed_at in (
            ("dev-agent", AgentRunStatus.RUNNING, 4, None),
            ("qa-agent", AgentRunStatus.FAILED, 1, start.replace(hour=6)),
            ("dev-agent", AgentRunStatus.TIMED_OUT, 1, start.replace(hour=2)),
        )
    ]
    store.list_work_items.return_value = [
        WorkItem(
            company_id=company_id,
            title=status.value,
            owner_agent_id=owner,
            status=status,
            updated_at=start.replace(hour=hour),
        )
        for owner, status, hour in (
            ("dev-agent", WorkItemStatus.READY, 3),
            ("other-agent", WorkItemStatus.QUEUED, 8),
            ("qa-agent", WorkItemStatus.COMPLETED, 5),
            ("dev-agent", WorkItemStatus.BLOCKED, 7),
            (None, WorkItemStatus.FAILED, 9),
            ("qa-agent", WorkItemStatus.FAILED, 3),
        )
    ]
    service = WebUIQueryService(store=store, company_id=company_id)

    result = await service.list_agent_runtime_statuses()
    filtered = await service.list_agent_runtime_statuses(status="error")

    agents = result["agents"]
    assert result["total"] == 3
    fields = ("agent_id", "status", "pending_count", "error_count", "task_count", "last_active_at")
    assert [tuple(row[key] for key in fields) for row in agents] == [
        ("empty-agent", "idle", 0, 0, 0, None),
        ("qa-agent", "error", 0, 2, 1, start.replace(hour=6).isoformat()),
        ("dev-agent", "running", 2, 1, 2, start.replace(hour=7).isoformat()),
    ]
    assert filtered == {"agents": [agents[1]], "total": 1}


@pytest.mark.asyncio
async def test_paused_agent_role_reports_stopped(monkeypatch) -> None:
    engine = await _install_control_plane_manager(monkeypatch, _seed_runtime_records)
    app = FastAPI()
    app.include_router(router)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/api/v1/agents/qa-agent/status")

    assert response.status_code == 200
    assert response.json()["status"] == "stopped"
    assert response.json()["health"] == 0

    async with engine.begin() as conn:
        await conn.run_sync(control_plane_metadata.drop_all)
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "agent_id,reverse_insertion",
    [("requirement-manager", False), ("qa-agent", True)],
)
@pytest.mark.parametrize("live_status", [AgentRunStatus.PENDING, AgentRunStatus.RUNNING])
@pytest.mark.parametrize(
    "terminal_status,error_count",
    [
        (AgentRunStatus.SUCCEEDED, 1),
        (AgentRunStatus.FAILED, 2),
        (AgentRunStatus.TIMED_OUT, 2),
        (AgentRunStatus.CANCELLED, 1),
    ],
)
async def test_live_run_outweighs_newer_terminal_run(
    monkeypatch, agent_id, reverse_insertion, live_status, terminal_status, error_count
) -> None:
    start = datetime(2026, 12, 25, tzinfo=UTC)
    last_active = start.replace(hour=4)

    async def seed(stores: ControlPlaneStores) -> None:
        await _seed_runtime_roles(stores)
        history = [
            (AgentRunStatus.FAILED, start, last_active),
            (live_status, start.replace(hour=1), None),
            (terminal_status, start.replace(hour=2), start.replace(hour=3)),
        ]
        if reverse_insertion:
            history.reverse()
        for status, started_at, completed_at in history:
            await stores.agent_runs.create_agent_run(
                AgentRun(
                    company_id=settings.control_plane_company_id,
                    agent_id=agent_id,
                    status=status,
                    started_at=started_at,
                    completed_at=completed_at,
                )
            )

    engine = await _install_control_plane_manager(monkeypatch, seed)
    app = FastAPI()
    app.include_router(router)
    transport = ASGITransport(app=app)
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            listed = await client.get("/api/v1/agents")
            detail = await client.get(f"/api/v1/agents/{agent_id}/status")
            filtered = await client.get("/api/v1/agents", params={"status": "running"})
    finally:
        await engine.dispose()

    assert listed.status_code == detail.status_code == filtered.status_code == 200
    summary = detail.json()
    assert summary["agent_id"] == agent_id
    assert summary["status"] == "running"
    assert summary["health"] == 100
    assert summary["task_count"] == 3
    assert summary["error_count"] == error_count
    assert datetime.fromisoformat(summary["last_active_at"]).replace(tzinfo=UTC) == last_active
    assert summary in listed.json()["agents"]
    assert filtered.json()["agents"] == [summary]


async def _seed_approval_records(stores: ControlPlaneStores) -> None:
    company_id = settings.control_plane_company_id
    await stores.companies.create_company(
        CompanyContext(
            company_id=company_id,
            name="Wisdoverse Cell",
            mission="AI-native company operations",
        )
    )
    await stores.approvals.request_approval(
        ApprovalRequest(
            company_id=company_id,
            category=ApprovalCategory.TECHNICAL,
            status=ApprovalStatus.PENDING,
            requested_by="dev-agent",
            source_agent_id="dev-agent",
            proposed_action="Deploy operator surface",
            reason="Needs production release",
            risk="UI regression",
            rollback_note="Revert the release",
            affected_resources=["frontend"],
            metadata={"urgency": "urgent"},
        )
    )


@pytest.mark.asyncio
async def test_list_approvals_returns_control_plane_records(monkeypatch) -> None:
    engine = await _install_control_plane_manager(monkeypatch, _seed_approval_records)
    app = FastAPI()
    app.include_router(router)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/api/v1/approvals?status=pending")

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1
    assert body["approvals"][0]["title"] == "Deploy operator surface"
    assert body["approvals"][0]["urgency"] == "urgent"

    async with engine.begin() as conn:
        await conn.run_sync(control_plane_metadata.drop_all)
    await engine.dispose()


def test_webui_readiness_returns_monitor_checks() -> None:
    response = _client().get("/api/v1/health/ready")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] in {"healthy", "degraded", "unhealthy"}
    assert {"postgres", "redis", "milvus", "nats"} <= set(body["checks"])


@pytest.mark.asyncio
async def test_agent_prompt_config_round_trips_through_webui_api(monkeypatch) -> None:
    engine = await _install_control_plane_manager(monkeypatch, _seed_runtime_records)

    app = FastAPI()
    app.include_router(router)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        saved = await client.put(
            "/api/v1/agents/requirement-manager/prompt-config",
            json={"system_prompt": "Own requirement intake.", "updated_by": "webui"},
        )
        fetched = await client.get(
            "/api/v1/agents/requirement-manager/prompt-config",
        )

    assert saved.status_code == 200
    assert saved.json()["agent_id"] == "requirement-manager"
    assert saved.json()["system_prompt"] == "Own requirement intake."
    assert fetched.status_code == 200
    assert fetched.json()["system_prompt"] == saved.json()["system_prompt"]

    async with engine.begin() as conn:
        await conn.run_sync(control_plane_metadata.drop_all)
    await engine.dispose()
