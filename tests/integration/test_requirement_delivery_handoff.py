"""Requirement-to-Control-Plane handoff acceptance over isolated PostgreSQL."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import socket
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agents.pjm_agent.api import pm as pjm_api
from agents.pjm_agent.core.config import PJMCoreConfig
from agents.pjm_agent.core.decomposition_orchestrator import DecompositionOrchestrator
from agents.pjm_agent.core.decomposition_recovery_workflow import DecompositionRecoveryWorkflow
from agents.pjm_agent.core.domain.lifecycle.decomposition_lifecycle import WRITE_FAILED
from agents.pjm_agent.core.op_writer import OPWriterService
from agents.pjm_agent.db.database import DatabaseManager as PJMDatabase
from agents.pjm_agent.db.decomposition_store import SqlAlchemyPJMDecompositionStore
from agents.pjm_agent.db.outbox_store import SqlAlchemyPJMEventOutboxStore
from agents.pjm_agent.models.base import Base as PJMBase
from agents.pjm_agent.models.pm import DecompositionRecord, PJMEventOutbox
from agents.pjm_agent.models.schemas import WBSResult
from agents.pjm_agent.service.agent import PMAgent
from agents.requirement_manager.adapters.delivery_context import HttpDeliveryContextVerifier
from agents.requirement_manager.api import delivery_handoff as handoff_api
from agents.requirement_manager.api import dependencies as requirement_dependencies
from agents.requirement_manager.api.delivery_handoff import (
    get_handoff_use_case,
)
from agents.requirement_manager.api.delivery_handoff import (
    router as delivery_handoff_router,
)
from agents.requirement_manager.api.requirements import router as requirement_router
from agents.requirement_manager.core.delivery_handoff import DeliveryHandoffUseCase
from agents.requirement_manager.core.domain.delivery_handoff import (
    ConfirmedRequirementSnapshot,
)
from agents.requirement_manager.core.extractor import ExtractedRequirement, ExtractionResult
from agents.requirement_manager.db.database import DatabaseManager as RequirementDatabase
from agents.requirement_manager.db.delivery_handoff import (
    RequirementDeliveryHandoffTable,
    SqlAlchemyDeliveryHandoffStore,
)
from agents.requirement_manager.db.executor_ledger import executor_table
from agents.requirement_manager.models import Base as RequirementBase
from agents.requirement_manager.models import Requirement, RequirementEventOutbox
from agents.requirement_manager.service.agent import RequirementManagerAgent
from shared.app import create_agent_app
from shared.config import settings
from shared.control_plane.api import create_control_plane_router
from shared.control_plane.approval_gate import ApprovalGateService
from shared.control_plane.models import AgentRole, CompanyContext, Goal, WorkItem, WorkItemStatus
from shared.control_plane.store_factory import ControlPlaneStores
from shared.control_plane.tables import control_plane_metadata
from shared.core.identifiers import OpenProjectProjectId, WorkPackageId
from shared.infra.event_bus import EventBus
from shared.infra.native_executor_store import SqlAlchemyNativeExecutorLedger
from shared.integrations.openproject.client import OpenProjectClient
from shared.middleware import RateLimitMiddleware
from shared.middleware.internal_auth import verify_internal_key
from shared.schemas.event import EventTypes
from shared.schemas.event_payloads import PMTasksReadyForDevPayload

DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.asyncio


@asynccontextmanager
async def _database() -> AsyncIterator[tuple[async_sessionmaker[AsyncSession], str]]:
    if not DATABASE_URL.startswith(("postgresql+asyncpg://", "postgresql://")):
        pytest.skip("TEST_DATABASE_URL must provide disposable PostgreSQL")

    schema = "requirement_delivery_test_" + uuid4().hex
    admin = create_async_engine(DATABASE_URL)
    async with admin.begin() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(
        DATABASE_URL,
        connect_args={"server_settings": {"search_path": schema}},
    )
    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(control_plane_metadata.create_all)
            await connection.run_sync(RequirementBase.metadata.create_all)
            await connection.run_sync(PJMBase.metadata.create_all)
        yield sessions, schema
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


def _operator_token(monkeypatch, *, companies: list[str], scopes: list[str]) -> str:
    token = "synthetic-delivery-operator-token"
    monkeypatch.setattr(
        settings,
        "control_plane_operators_json",
        json.dumps(
            [
                {
                    "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
                    "actor_id": "synthetic-delivery-reviewer",
                    "companies": companies,
                    "scopes": scopes,
                }
            ]
        ),
    )
    return token


def _snapshot_hash(requirement_id: str, title: str, description: str) -> str:
    return ConfirmedRequirementSnapshot(
        requirement_id=requirement_id,
        title=title,
        description=description,
        status="confirmed",
        confirmed_by="synthetic-reviewer",
    ).content_hash


def _body(
    *,
    company_id: str,
    goal_id: str,
    work_item_id: str,
    requirement_hash: str,
    project_id: int = 71,
    wp_id: int = 902,
) -> dict[str, object]:
    return {
        "schema_version": "1.0",
        "company_id": company_id,
        "project_id": project_id,
        "wp_id": wp_id,
        "goal_id": goal_id,
        "work_item_id": work_item_id,
        "requirement_hash": requirement_hash,
        "reason": "Reviewed confirmed requirement and approved this synthetic handoff.",
        "project_name": "Synthetic delivery project",
    }


async def test_confirmed_requirement_handoff_is_atomic_idempotent_and_context_verified(
    monkeypatch,
):
    async with _database() as (sessions, schema):
        company_id = "cmp_delivery_handoff"
        requirement_id = "req_delivery_handoff_1"
        monkeypatch.setattr(settings, "control_plane_company_id", company_id)
        monkeypatch.setattr(settings, "internal_service_key", "synthetic-internal-key")
        token = _operator_token(
            monkeypatch,
            companies=[company_id, "cmp_delivery_other"],
            scopes=["work:execute", "control-plane:read"],
        )
        async with sessions() as session:
            stores = ControlPlaneStores(session)
            await stores.companies.create_company(
                CompanyContext(company_id=company_id, name="Synthetic Delivery")
            )
            goal = await stores.goals.create_goal(
                Goal(company_id=company_id, title="Deliver reviewed requirement")
            )
            work_item = await stores.work_items.create_work_item(
                WorkItem(
                    company_id=company_id,
                    title="Implement reviewed requirement",
                    goal_id=goal.goal_id,
                )
            )
            unrelated_goal = await stores.goals.create_goal(
                Goal(company_id=company_id, title="Unrelated synthetic goal")
            )
            unrelated_work_item = await stores.work_items.create_work_item(
                WorkItem(
                    company_id=company_id,
                    title="Work linked to unrelated goal",
                    goal_id=unrelated_goal.goal_id,
                )
            )
            session.add(
                Requirement(
                    id=requirement_id,
                    title="Add a reviewed export",
                    description="The export must preserve company scope and review evidence.",
                    status="confirmed",
                    confirmed_by="synthetic-reviewer",
                )
            )
            session.add(
                Requirement(
                    id="req_delivery_pending",
                    title="Unconfirmed request",
                    description="This has not been confirmed.",
                    status="pending",
                )
            )
            session.add(
                Requirement(
                    id="req_delivery_changed",
                    title="Changed after review",
                    description="The current snapshot differs from review.",
                    status="confirmed",
                    confirmed_by="synthetic-reviewer",
                )
            )
            session.add(
                Requirement(
                    id="req_delivery_foreign_context",
                    title="Foreign context request",
                    description="This must not map to a foreign company object.",
                    status="confirmed",
                    confirmed_by="synthetic-reviewer",
                )
            )
            session.add(
                Requirement(
                    id="req_delivery_duplicate_wp",
                    title="A second confirmed request",
                    description="A distinct request cannot claim an already mapped work package.",
                    status="confirmed",
                    confirmed_by="synthetic-reviewer",
                )
            )
            await session.commit()

        app = FastAPI()
        app.include_router(
            create_control_plane_router(session_provider=_session_provider(sessions)),
            dependencies=[Depends(verify_internal_key)],
        )
        app.include_router(
            delivery_handoff_router, dependencies=[Depends(verify_internal_key)]
        )
        observed_requests: list[tuple[str, str, int]] = []

        @app.middleware("http")
        async def observe_control_plane_reads(request, call_next):
            response = await call_next(request)
            if request.url.path.startswith("/api/v1/control-plane/"):
                observed_requests.append((request.method, request.url.path, response.status_code))
            return response

        transport = ASGITransport(app=app)

        async def provide_handoff_use_case(request: Request):
            return DeliveryHandoffUseCase(
                SqlAlchemyDeliveryHandoffStore(sessions),
                company_id=company_id,
                context_verifier=HttpDeliveryContextVerifier(
                    "http://control-plane.test",
                    authorization=request.headers.get("X-Control-Plane-Operator-Token", ""),
                    internal_key=settings.internal_service_key,
                    transport=ASGITransport(app=app),
                ),
            )

        app.dependency_overrides[get_handoff_use_case] = provide_handoff_use_case
        headers = {
            "X-Control-Plane-Operator-Token": token,
            "Idempotency-Key": f"requirement-delivery:{requirement_id}",
            "X-Trace-ID": "trace-synthetic-delivery-handoff",
            "X-Internal-Key": settings.internal_service_key,
        }
        primary_body = _body(
            company_id=company_id,
            goal_id=goal.goal_id,
            work_item_id=work_item.work_item_id,
            requirement_hash=_snapshot_hash(
                requirement_id,
                "Add a reviewed export",
                "The export must preserve company scope and review evidence.",
            ),
        )

        async with AsyncClient(transport=transport, base_url="http://cell.test") as client:
            review = await client.get(
                f"/api/v1/requirements/{requirement_id}/delivery-review",
                headers=headers,
            )
            assert review.status_code == 200
            assert review.json()["requirement_hash"] == primary_body["requirement_hash"]
            assert review.json()["status"] == "confirmed"
            overlong_id = await client.get(
                f"/api/v1/requirements/{'r' * 33}/delivery-review",
                headers=headers,
            )
            assert overlong_id.status_code == 422
            overlong_trace = await client.post(
                f"/api/v1/requirements/{requirement_id}/delivery-handoff",
                headers={**headers, "X-Trace-ID": "t" * 65},
                json=primary_body,
            )
            assert overlong_trace.status_code == 422

            # Competing requests exercise the row lock and immutable replay behavior.
            first, second = await asyncio.gather(
                client.post(
                    f"/api/v1/requirements/{requirement_id}/delivery-handoff",
                    headers=headers,
                    json=primary_body,
                ),
                client.post(
                    f"/api/v1/requirements/{requirement_id}/delivery-handoff",
                    headers=headers,
                    json=primary_body,
                ),
            )
            assert first.status_code == second.status_code == 200, (
                first.text,
                second.text,
                observed_requests,
            )
            receipt = first.json()
            assert second.json() == receipt
            assert receipt["status"] == "queued_for_decomposition"
            assert receipt["reviewed_by"] == "synthetic-delivery-reviewer"
            assert receipt["review_reason"] == primary_body["reason"]
            assert receipt["requirement_hash"] == primary_body["requirement_hash"]
            assert receipt["company_id"] == company_id
            assert receipt["goal_id"] == goal.goal_id
            assert receipt["work_item_id"] == work_item.work_item_id

            # A fresh session models process restart and reads the committed receipt/outbox.
            async with sessions() as restarted_session:
                persisted = await restarted_session.get(
                    RequirementDeliveryHandoffTable, requirement_id
                )
                outbox_rows = list(
                    (
                        await restarted_session.scalars(
                            select(RequirementEventOutbox).where(
                                RequirementEventOutbox.event_type
                                == EventTypes.SYNC_TASK_NEEDS_DECOMPOSE
                            )
                        )
                    ).all()
                )
                assert persisted is not None
                assert persisted.receipt["event_id"] == receipt["event_id"]
                assert len(outbox_rows) == 1
                event = outbox_rows[0]
                assert event.event_id == receipt["event_id"]
                assert event.status == "pending"
                assert event.trace_id == "trace-synthetic-delivery-handoff"
                assert event.correlation_id == requirement_id
                assert event.payload["wp_id"] == primary_body["wp_id"]
                assert event.payload["project_id"] == primary_body["project_id"]
                assert event.payload["goal_id"] == goal.goal_id
                assert event.payload["work_item_id"] == work_item.work_item_id
                assert event.payload["requirement_id"] == requirement_id
            assert all(method == "GET" for method, _, _ in observed_requests)
            assert all(status == 200 for _, _, status in observed_requests)
            assert len(observed_requests) == 2

            changed_body = dict(primary_body)
            changed_body["wp_id"] = 903
            conflict = await client.post(
                f"/api/v1/requirements/{requirement_id}/delivery-handoff",
                headers=headers,
                json=changed_body,
            )
            assert conflict.status_code == 409
            assert conflict.json()["detail"] == "handoff_mapping_conflict"

            duplicate_wp_body = _body(
                company_id=company_id,
                goal_id=goal.goal_id,
                work_item_id=work_item.work_item_id,
                requirement_hash=_snapshot_hash(
                    "req_delivery_duplicate_wp",
                    "A second confirmed request",
                    "A distinct request cannot claim an already mapped work package.",
                ),
            )
            duplicate_wp = await client.post(
                "/api/v1/requirements/req_delivery_duplicate_wp/delivery-handoff",
                headers={
                    **headers,
                    "Idempotency-Key": "requirement-delivery:req_delivery_duplicate_wp",
                },
                json=duplicate_wp_body,
            )
            assert duplicate_wp.status_code == 409
            assert duplicate_wp.json()["detail"] == "handoff_work_package_already_mapped"

            pending_body = _body(
                company_id=company_id,
                goal_id=goal.goal_id,
                work_item_id=work_item.work_item_id,
                requirement_hash=_snapshot_hash(
                    "req_delivery_pending", "Unconfirmed request", "This has not been confirmed."
                ),
            )
            pending = await client.post(
                "/api/v1/requirements/req_delivery_pending/delivery-handoff",
                headers={
                    **headers,
                    "Idempotency-Key": "requirement-delivery:req_delivery_pending",
                },
                json=pending_body,
            )
            assert pending.status_code == 409
            assert pending.json()["detail"] == "requirement_confirmation_required"

            changed_requirement_body = _body(
                company_id=company_id,
                goal_id=goal.goal_id,
                work_item_id=work_item.work_item_id,
                requirement_hash=_snapshot_hash(
                    "req_delivery_changed",
                    "Changed after review",
                    "The current snapshot differs from review.",
                ),
            )
            async with sessions() as session:
                changed_row = await session.get(Requirement, "req_delivery_changed")
                assert changed_row is not None
                changed_row.title = "Edited after confirmation"
                await session.commit()
            changed_snapshot = await client.post(
                "/api/v1/requirements/req_delivery_changed/delivery-handoff",
                headers={
                    **headers,
                    "Idempotency-Key": "requirement-delivery:req_delivery_changed",
                },
                json=changed_requirement_body,
            )
            assert changed_snapshot.status_code == 409
            assert changed_snapshot.json()["detail"] == "requirement_review_snapshot_changed"

            mismatch_body = dict(primary_body)
            mismatch_body["company_id"] = "cmp_delivery_other"
            mismatch = await client.post(
                f"/api/v1/requirements/{requirement_id}/delivery-handoff",
                headers=headers,
                json=mismatch_body,
            )
            assert mismatch.status_code == 409
            assert mismatch.json()["detail"] == "handoff_company_mismatch"

            bad_idempotency = await client.post(
                "/api/v1/requirements/req_delivery_pending/delivery-handoff",
                headers={**headers, "Idempotency-Key": "wrong-key"},
                json=pending_body,
            )
            assert bad_idempotency.status_code == 409
            assert bad_idempotency.json()["detail"] == ("handoff_idempotency_or_actor_invalid")

            bad_hash = dict(primary_body)
            bad_hash["requirement_hash"] = "not-a-sha256"
            invalid_contract = await client.post(
                f"/api/v1/requirements/{requirement_id}/delivery-handoff",
                headers=headers,
                json=bad_hash,
            )
            assert invalid_contract.status_code == 422

            relationship_mismatch_body = _body(
                company_id=company_id,
                goal_id=goal.goal_id,
                work_item_id=unrelated_work_item.work_item_id,
                requirement_hash=_snapshot_hash(
                    "req_delivery_foreign_context",
                    "Foreign context request",
                    "This must not map to a foreign company object.",
                ),
            )
            relationship_mismatch = await client.post(
                "/api/v1/requirements/req_delivery_foreign_context/delivery-handoff",
                headers={
                    **headers,
                    "Idempotency-Key": "requirement-delivery:req_delivery_foreign_context",
                },
                json=relationship_mismatch_body,
            )
            assert relationship_mismatch.status_code == 409
            assert relationship_mismatch.json()["detail"] == "delivery_context_mismatch"

            denied_token = _operator_token(
                monkeypatch,
                companies=[company_id],
                scopes=["control-plane:read"],
            )
            denied = await client.post(
                "/api/v1/requirements/req_delivery_pending/delivery-handoff",
                headers={
                    **headers,
                    "X-Control-Plane-Operator-Token": denied_token,
                    "Idempotency-Key": "requirement-delivery:req_delivery_pending",
                },
                json=pending_body,
            )
            assert denied.status_code == 403

        async with sessions() as final_session:
            mapped = await final_session.get(RequirementDeliveryHandoffTable, requirement_id)
            all_outbox = list((await final_session.scalars(select(RequirementEventOutbox))).all())
            assert mapped is not None
            assert len(all_outbox) == 1
            assert await final_session.get(
                RequirementDeliveryHandoffTable, "req_delivery_duplicate_wp"
            ) is None


def _session_provider(sessions):
    @asynccontextmanager
    async def provider():
        async with sessions() as session:
            yield session
            await session.flush()

    return provider


@asynccontextmanager
async def _listen(app: FastAPI, *, port: int = 0):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", port))
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error"))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(15):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("Loopback server stopped before startup")
                    await asyncio.sleep(0.01)
            yield url
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, 15)


@asynccontextmanager
async def _delivery_bus():
    redis_url = os.environ.get("TEST_REDIS_URL", "")
    if not redis_url:
        pytest.skip("TEST_REDIS_URL must provide disposable Redis")
    bus = EventBus(redis_url=redis_url, queue_prefix=f"native-intake:{uuid4().hex}")
    await bus.connect()
    try:
        assert await bus._redis.ping()
        yield bus
    finally:
        keys = [key async for key in bus._redis.scan_iter(match=f"{bus.queue_prefix}:*")]
        if keys:
            await bus._redis.delete(*keys)
        await bus.disconnect()


async def _next_delivery_event(bus, event_type, group):
    async with aclosing(bus.subscribe([event_type], group=group)) as events:
        return await asyncio.wait_for(anext(events), 15)


async def _native_requirement_app(monkeypatch, sessions, bus, *, company_id, requirement_extractor=None):
    monkeypatch.setattr(settings, "control_plane_company_id", company_id)
    monkeypatch.setattr(settings, "internal_service_key", "synthetic-internal-key")
    monkeypatch.setattr(settings, "pm_api_key", "synthetic-pm-key")
    monkeypatch.setattr(settings, "native_executor_enabled", True)
    monkeypatch.setattr(settings, "delivery_handoff_enabled", True)
    monkeypatch.setattr(settings, "control_plane_enabled", True)
    monkeypatch.setattr(RateLimitMiddleware, "_get_redis", AsyncMock(return_value=None))
    token = _operator_token(
        monkeypatch,
        companies=[company_id],
        scopes=[
            "work:execute",
            "control-plane:read",
            "approval:resolve",
        ],
    )
    headers = {
        "X-Internal-Key": settings.internal_service_key,
        "X-API-Key": settings.pm_api_key,
        "X-Control-Plane-Operator-Token": token,
    }
    requirement_db = RequirementDatabase(DATABASE_URL)
    monkeypatch.setattr(requirement_db, "async_session", sessions)
    ledger = SqlAlchemyNativeExecutorLedger(sessions, executor_table)
    await ledger.initialize()
    extract = AsyncMock(
        return_value=ExtractionResult(
            requirements=[
                ExtractedRequirement(
                    title="Add a scoped export", description="Include approved rows."
                ),
            ]
        )
    )
    rm = RequirementManagerAgent(
        db=requirement_db,
        bus=bus,
        requirement_extractor=requirement_extractor or Mock(extract=extract),
        vectors=Mock(add_requirements_batch=AsyncMock(), update_requirement_status=AsyncMock()),
    )
    monkeypatch.setattr(rm._ingest_side_effects, "_notifier", Mock(send=AsyncMock()))
    monkeypatch.setattr(requirement_dependencies, "get_agent", lambda: rm)
    monkeypatch.setattr(handoff_api, "get_agent", lambda: rm)
    monkeypatch.setattr(handoff_api, "db_manager", requirement_db)
    monkeypatch.setattr(handoff_api, "executor_ledger", ledger)
    app = create_agent_app(
        rm,
        evolution_enabled=False,
        harden_excluded=True,
        routers=[
            (delivery_handoff_router, [Depends(verify_internal_key)]),
            (requirement_router, [Depends(verify_internal_key)]),
            (
                create_control_plane_router(session_provider=_session_provider(sessions)),
                [Depends(verify_internal_key)],
            ),
        ],
        native_executor_ledger=ledger,
        native_executor_actions=frozenset({"ingest"}),
    )
    return app, rm, extract, headers


async def _seed_native_work(
    sessions, *, cell_url, company_id, goal_id=None, work_item_id=None, work_title="Export",
):
    async with sessions() as session:
        stores = ControlPlaneStores(session)
        await stores.companies.create_company(
            CompanyContext(company_id=company_id, name="Synthetic native delivery")
        )
        goal = await stores.goals.create_goal(
            Goal(company_id=company_id, title="Export", **({"goal_id": goal_id} if goal_id else {}))
        )
        different_goal = await stores.goals.create_goal(
            Goal(company_id=company_id, title="Foreign goal")
        )
        role = await stores.agent_registry.create_agent_role(
            AgentRole(
                company_id=company_id,
                agent_id="requirement-manager",
                display_name="Native Requirement Manager",
                adapter_type="http",
                permissions=["work.execute", "adapter:http", "tool:wakeup"],
                adapter_config={
                    "base_url": cell_url,
                    "path": "/api/v1/executor/requests",
                    "contract_version": "1.0",
                    "max_cost_usd": 0.0,
                },
            )
        )
        work = await stores.work_items.create_work_item(
            WorkItem(
                company_id=company_id,
                goal_id=goal.goal_id,
                title=work_title,
                owner_agent_id=role.agent_id,
                status=WorkItemStatus.READY,
                **({"work_item_id": work_item_id} if work_item_id else {}),
            )
        )
        other_work = await stores.work_items.create_work_item(
            WorkItem(
                company_id=company_id,
                goal_id=goal.goal_id,
                title="Other work",
                owner_agent_id=role.agent_id,
                status=WorkItemStatus.READY,
            )
        )
        await session.commit()
    return role, work, other_work, different_goal


@pytest.mark.parametrize("partial", [False, True], ids=["complete", "uncertain-write"])
async def test_native_requirement_run_reaches_only_approved_provider_children(
    monkeypatch,
    partial,
):
    async with _database() as (sessions, _), _delivery_bus() as bus:
        company_id = "cmp_native_delivery"
        app, rm, extract, headers = await _native_requirement_app(
            monkeypatch,
            sessions,
            bus,
            company_id=company_id,
        )
        calls: list[dict] = []
        provider = FastAPI()

        def verify_provider_key(request):
            assert request.headers.get("Authorization") == "Basic YXBpa2V5OnN5bnRoZXRpYy1vcC1rZXk="

        @provider.get("/api/v3/work_packages/902")
        async def get_parent(request: Request):
            verify_provider_key(request)
            return {"id": 902, "_links": {"project": {"href": "/api/v3/projects/71"}}}

        @provider.post("/api/v3/projects/71/work_packages")
        async def create_child(request: Request):
            verify_provider_key(request)
            body = await request.json()
            calls.append(body)
            if partial and len(calls) == 3:
                # The provider received the create but its outcome is uncertain.
                raise HTTPException(503)
            return {"id": [7712, 8814, 8832, 8850][len(calls) - 1]}

        async with _listen(app) as cell_url, _listen(provider) as provider_url:
            monkeypatch.setattr(settings, "delivery_context_base_url", cell_url)
            monkeypatch.setattr(settings, "delivery_native_rm_base_url", cell_url)
            monkeypatch.setattr(settings, "control_plane_http_adapter_allowlist", cell_url)
            role, work, other_work, different_goal = await _seed_native_work(
                sessions,
                cell_url=cell_url,
                company_id=company_id,
            )

            database = PJMDatabase(DATABASE_URL)
            monkeypatch.setattr(database, "async_session", sessions)
            pjm = PMAgent(db=database, bus=bus)
            monkeypatch.setattr(pjm_api, "get_agent", lambda: pjm)
            monkeypatch.setitem(
                settings.__dict__, "delivery_release_api_key", "synthetic-release-key"
            )
            pjm_app = create_agent_app(
                pjm,
                evolution_enabled=False,
                harden_excluded=True,
                routers=[(pjm_api.router, [Depends(verify_internal_key)])],
            )
            pjm_headers = {
                "X-Internal-Key": settings.internal_service_key,
                "X-API-Key": settings.pm_api_key,
                "X-Delivery-Release-Key": "synthetic-release-key",
            }
            decompose = AsyncMock(
                return_value=WBSResult.model_validate(
                    {
                        "summary": "Export",
                        "subtasks": [
                            {
                                "subject": "Export story",
                                "estimated_days": 1,
                                "children": [
                                    {"subject": "Implement export", "estimated_hours": 2},
                                    {"subject": "Add the schema", "estimated_hours": 1},
                                    {"subject": "Test export", "estimated_hours": 3},
                                ],
                            }
                        ],
                    }
                )
            )
            op = OpenProjectClient(base_url=provider_url, api_key="synthetic-op-key")
            async with (
                _listen(pjm_app) as pjm_url,
                AsyncClient(base_url=cell_url, headers=headers, timeout=20) as client,
                AsyncClient(base_url=pjm_url, headers=pjm_headers, timeout=20) as pjm_client,
            ):
                try:
                    await _exercise_native_delivery(
                        client,
                        pjm_client,
                        sessions,
                        rm,
                        pjm,
                        op,
                        decompose,
                        extract,
                        bus,
                        role.agent_id,
                        work,
                        other_work,
                        different_goal,
                        calls,
                        partial,
                    )
                finally:
                    await op.close()


async def _exercise_native_delivery(
    client,
    pjm_client,
    sessions,
    rm,
    pjm,
    op,
    decompose,
    extract,
    bus,
    agent_id,
    work,
    other_work,
    different_goal,
    calls,
    partial,
):
    cp = "/api/v1/control-plane"
    run_url = f"{cp}/work-items/{work.work_item_id}/run"
    command = {
        "company_id": work.company_id,
        "agent_id": agent_id,
        "input": {"action": "ingest", "content": "Export approved rows."},
        "idempotency_key": "synthetic-native-delivery",
    }
    started = await client.post(run_url, json=command)
    assert started.status_code == 200, started.text
    result = started.json()
    run = result["run"]
    assert run["status"] == "succeeded"
    assert result["work_item"]["status"] == "blocked"
    assert run["trace_id"] == run["run_id"]
    native = result["output"]["response"]["native_result"]
    [requirement_id] = native["requirement_ids"]
    assert result["output"]["adapter"] == "http"
    assert result["output"]["status"] == "recorded"
    replay = await client.post(run_url, json=command)
    assert replay.status_code == 200, replay.text
    assert replay.json()["run"]["run_id"] == run["run_id"]
    assert extract.await_count == 1
    assert (
        await client.post(
            "/agent/request",
            json={
                "action": "ingest",
                "content": "Foreign",
                "_executor_context": {"run_id": run["run_id"]},
            },
        )
    ).status_code == 422

    review_url = f"/api/v1/requirements/{requirement_id}/delivery-review"
    handoff_url = f"/api/v1/requirements/{requirement_id}/delivery-handoff"
    scope = {
        "control_plane_run_id": run["run_id"],
        "goal_id": work.goal_id,
        "work_item_id": work.work_item_id,
    }
    review = await client.get(review_url, params=scope)
    assert review.status_code == 200, review.text
    assert review.json()["status"] == "pending"
    assert (
        await client.get(
            review_url,
            params=scope,
            headers={"X-Internal-Key": "wrong-key"},
        )
    ).status_code in {401, 403}
    assert (
        await client.get(
            review_url,
            params={"control_plane_run_id": run["run_id"]},
        )
    ).status_code == 422
    intake = review.json()["native_intake"]
    assert intake["native_request_hash"] == result["output"]["native_request_hash"]
    assert intake["control_plane_run_id"] == run["run_id"]
    for change in (
        {"work_item_id": other_work.work_item_id},
        {"goal_id": different_goal.goal_id},
        {"control_plane_run_id": "run_foreign"},
        {},
    ):
        denied = await client.get(review_url, params={**scope, **change} if change else {})
        assert denied.status_code == 409, denied.text

    body = _body(
        company_id=work.company_id,
        goal_id=work.goal_id,
        work_item_id=work.work_item_id,
        requirement_hash=review.json()["requirement_hash"],
    )
    request_headers = {
        "Idempotency-Key": f"requirement-delivery:{requirement_id}",
        "X-Trace-ID": "handoff-client-trace-must-not-replace-run-trace",
    }
    pending = await client.post(
        handoff_url,
        json={**body, "native_intake": intake},
        headers=request_headers,
    )
    assert (
        pending.status_code == 409
        and pending.json()["detail"] == "requirement_confirmation_required"
    )
    confirm_url = f"/api/v1/requirements/{requirement_id}/delivery-confirm"
    confirmation_command = {
        "company_id": body["company_id"],
        "goal_id": body["goal_id"],
        "work_item_id": body["work_item_id"],
        "requirement_hash": body["requirement_hash"],
        "native_intake": intake,
    }
    for changes in (
        {"work_item_id": other_work.work_item_id},
        {"requirement_hash": "0" * 64},
        {"native_intake": {**intake, "native_request_hash": "0" * 64}},
    ):
        denied = await client.put(confirm_url, json={**confirmation_command, **changes})
        assert denied.status_code == 409, denied.text
    spoofed_actor = await client.put(
        confirm_url,
        json={**confirmation_command, "confirmed_by": "foreign-actor"},
    )
    assert spoofed_actor.status_code == 422, spoofed_actor.text
    if not partial:
        edited = await client.put(
            f"/api/v1/requirements/{requirement_id}",
            json={"description": "Include approved rows and retain their reviewed metadata."},
        )
        assert edited.status_code == 200 and edited.json()["status"] == "changed", edited.text
        stale = await client.put(confirm_url, json=confirmation_command)
        assert stale.status_code == 409, stale.text
        refreshed = await client.get(review_url, params=scope)
        assert refreshed.status_code == 200 and refreshed.json()["status"] == "changed"
        refreshed_hash = refreshed.json()["requirement_hash"]
        assert refreshed_hash != body["requirement_hash"]
        body["requirement_hash"] = confirmation_command["requirement_hash"] = refreshed_hash
    confirmation, repeated_confirmation = await asyncio.gather(
        *(client.put(confirm_url, json=confirmation_command) for _ in range(2))
    )
    assert confirmation.status_code == repeated_confirmation.status_code == 200
    assert confirmation.json() == repeated_confirmation.json()
    assert confirmation.json()["confirmed_by"] == "synthetic-delivery-reviewer"
    assert confirmation.json()["status"] == "confirmed"

    for changes in (
        {},
        {"native_intake": {**intake, "native_request_hash": "0" * 64}},
        {"native_intake": intake, "work_item_id": other_work.work_item_id},
        {"native_intake": intake, "goal_id": different_goal.goal_id},
        {"native_intake": {**intake, "control_plane_run_id": "run_foreign"}},
        {"native_intake": intake, "requirement_hash": "f" * 64},
    ):
        denied = await client.post(
            handoff_url,
            json={**body, **changes},
            headers=request_headers,
        )
        assert denied.status_code == 409, denied.text
    async with sessions() as session:
        confirmations = list(
            (
                await session.scalars(
                    select(RequirementEventOutbox).where(
                        RequirementEventOutbox.event_type == EventTypes.REQUIREMENT_CONFIRMED,
                    )
                )
            ).all()
        )
        assert len(confirmations) == 1
        assert confirmations[0].status == "published"
        assert await session.get(RequirementDeliveryHandoffTable, requirement_id) is None
        assert (
            list(
                (
                    await session.scalars(
                        select(RequirementEventOutbox).where(
                            RequirementEventOutbox.event_type
                            == EventTypes.SYNC_TASK_NEEDS_DECOMPOSE,
                        )
                    )
                ).all()
            )
            == []
        )
    if not partial:
        wakeup = await client.post(
            f"{cp}/agents/{agent_id}/wake",
            json={
                "company_id": work.company_id,
                "input": command["input"],
                "goal_id": other_work.goal_id,
                "work_item_id": other_work.work_item_id,
                "trace_id": "synthetic-manual-wakeup",
            },
        )
        assert wakeup.status_code == 200, wakeup.text
        other_result = wakeup.json()
        [other_requirement] = other_result["output"]["response"]["native_result"]["requirement_ids"]
        outside_work_item_run = await client.get(
            f"/api/v1/requirements/{other_requirement}/delivery-review",
            params={
                **scope,
                "work_item_id": other_work.work_item_id,
                "control_plane_run_id": other_result["run"]["run_id"],
            },
        )
        assert outside_work_item_run.status_code == 409, outside_work_item_run.text
        assert outside_work_item_run.json()["detail"] == "delivery_intake_run_mismatch"
    assert not calls and decompose.await_count == 0

    valid_body = {**body, "native_intake": intake}
    handoff, replay_handoff = await asyncio.gather(
        *(client.post(handoff_url, json=valid_body, headers=request_headers) for _ in range(2))
    )
    assert handoff.status_code == replay_handoff.status_code == 200
    assert handoff.json() == replay_handoff.json()
    assert await rm.publish_pending_requirement_events() == {
        "published": 1,
        "failed": 0,
        "total": 1,
    }

    def orchestration():
        return DecompositionOrchestrator(
            db_manager=pjm._db_manager,
            op_writer=OPWriterService(op),
            op_client=op,
            decompose_service=Mock(decompose=decompose),
            push_service=Mock(send_decompose_failure=AsyncMock()),
            create_event_fn=pjm.create_event,
            event_publisher=bus,
            decomposition_store=SqlAlchemyPJMDecompositionStore(pjm._db_manager),
            outbox_store=SqlAlchemyPJMEventOutboxStore(pjm._db_manager),
            approval_gate=ApprovalGateService(
                source_agent_id=pjm.agent_id,
                session_provider=pjm._db_manager.session,
                enabled=True,
                enforced=True,
            ),
            config=PJMCoreConfig(company_id=work.company_id),
        )

    orchestrator = orchestration()
    pjm._decomposition_orchestrator = orchestrator
    event = await _next_delivery_event(bus, EventTypes.SYNC_TASK_NEEDS_DECOMPOSE, "pjm-agent")
    assert event.event_id == handoff.json()["event_id"]
    assert event.payload["native_intake"] == intake
    await pjm.handle_event(event)
    assert await pjm.handle_event(event) == []
    assert decompose.await_count == 1
    assert not calls
    wp_id = body["wp_id"]
    pending_wbs = await orchestrator.get_decompose(wp_id)
    approval_id = pending_wbs["decompose_result"]["control_plane_approval_id"]
    assert pending_wbs["status"] == "pending"
    delivery_url = f"/api/v1/pm/decompose/{wp_id}/delivery"
    selectors = {
        "company_id": work.company_id,
        "goal_id": work.goal_id,
        "work_item_id": work.work_item_id,
        "intake_run_id": run["run_id"],
    }
    release = {
        **selectors,
        "wbs_approval_id": approval_id,
        "delivery_run_id": "run_synthetic_delivery",
    }
    read = await pjm_client.get(delivery_url, params=selectors)
    assert read.status_code == 200, read.text
    assert read.json()["status"] == "pending_approval"
    assert read.json()["wbs_approval_id"] == approval_id
    assert read.json()["delivery_context"]["project_id"] == 71
    assert read.json()["child_wp_ids"] == []
    assert read.json()["dev_handoff_event_id"] is None
    denied = await pjm_client.post(
        f"{delivery_url}/release",
        json=release,
        headers={"X-Delivery-Release-Key": ""},
    )
    assert denied.status_code == 401, denied.text
    denied = await pjm_client.get(delivery_url, params=selectors, headers={"X-Internal-Key": ""})
    assert denied.status_code == 401, denied.text
    for selector in selectors:
        wrong_scope = {**selectors, selector: "wrong_scope"}
        denied = await pjm_client.get(delivery_url, params=wrong_scope)
        assert denied.status_code == 404, denied.text
        denied = await pjm_client.post(f"{delivery_url}/release", json={**release, **wrong_scope})
        assert denied.status_code == 404, denied.text
    denied = await pjm_client.post(f"{delivery_url}/release", json=release)
    assert denied.status_code == 409, denied.text
    denied = await pjm_client.post(
        f"/api/v1/pm/decompose/{wp_id}/reject", json={"operator": "synthetic-legacy-operator"}
    )
    assert denied.status_code == 403, denied.text
    assert not calls

    approval = await client.post(f"{cp}/approvals/{approval_id}/approve", json={})
    assert approval.status_code == 200, approval.text
    legacy = await pjm_client.post(
        f"/api/v1/pm/decompose/{wp_id}/approve", json={"operator": "synthetic-legacy-operator"}
    )
    assert legacy.status_code == 403, legacy.text
    read = await pjm_client.get(delivery_url, params=selectors)
    assert read.status_code == 200 and read.json()["status"] == "ready_for_release", read.text
    denied = await pjm_client.post(
        f"{delivery_url}/release", json={**release, "wbs_approval_id": "appr_other"}
    )
    assert denied.status_code == 409, denied.text
    assert not calls

    outcomes = await asyncio.gather(
        *(pjm_client.post(f"{delivery_url}/release", json=release) for _ in range(2))
    )
    assert all(outcome.status_code == 200 for outcome in outcomes), [r.text for r in outcomes]
    expected_status = "reconciliation_required" if partial else "released"
    assert {outcome.json()["status"] for outcome in outcomes} <= {"writing", expected_status}
    receipt = await pjm_client.get(
        delivery_url, params={**selectors, "delivery_run_id": release["delivery_run_id"]}
    )
    assert receipt.status_code == 200, receipt.text
    written = receipt.json()
    assert written["status"] == expected_status
    assert written["parent_wp_id"] == wp_id
    repeated = await pjm_client.post(f"{delivery_url}/release", json=release)
    assert repeated.status_code == 200 and repeated.json() == written, repeated.text
    denied = await pjm_client.post(
        f"{delivery_url}/release", json={**release, "delivery_run_id": "run_other"}
    )
    assert denied.status_code == 409, denied.text
    denied = await pjm_client.get(
        delivery_url, params={**selectors, "delivery_run_id": "run_other"}
    )
    assert denied.status_code == 404, denied.text
    assert len(calls) == (3 if partial else 4)
    assert calls[0]["_links"]["parent"]["href"] == "/api/v3/work_packages/902"
    assert all(
        call["_links"]["parent"]["href"] == "/api/v3/work_packages/7712" for call in calls[1:]
    )
    restarted = orchestration()
    wbs = await restarted.get_decompose(wp_id)
    assert wbs["status"] == ("write_failed" if partial else "approved")
    assert "native_delivery_claim" not in wbs["decompose_result"]
    assert "native_delivery_release" not in wbs["decompose_result"]
    assert wbs["decompose_result"]["native_write"] == {
        "story_ids": [7712],
        "task_ids": [8814] if partial else [8814, 8832, 8850],
        "requires_reconciliation": partial,
    }
    pjm._decomposition_orchestrator = restarted
    read = await pjm_client.get(delivery_url, params=selectors)
    assert read.status_code == 200 and read.json() == written, read.text
    if partial:
        assert written["child_wp_ids"] == []
        assert written["dev_handoff_event_id"] is None
        denied_retry = await restarted.retry_decompose(wp_id)
        assert denied_retry["error_code"] == "native_intake_reconciliation_required"
        assert await restarted.handle_decompose(event) == []
        assert await restarted.get_decompose(wp_id) == wbs
        assert decompose.await_count == 1 and len(calls) == 3
    else:
        ready = await _next_delivery_event(bus, EventTypes.PM_TASKS_READY_FOR_DEV, "dev-agent")
        ready_payload = PMTasksReadyForDevPayload.model_validate(ready.payload)
        assert ready.metadata.trace_id == run["trace_id"]
        assert ready.event_id == written["dev_handoff_event_id"]
        assert (
            [task.id for task in ready_payload.tasks]
            == written["child_wp_ids"]
            == [8814, 8832, 8850]
        )
        assert (
            ready_payload.delivery_context
            == written["delivery_context"]
            == {
                "company_id": work.company_id,
                "requirement_id": requirement_id,
                "requirement_hash": body["requirement_hash"],
                "goal_id": work.goal_id,
                "work_item_id": work.work_item_id,
                "native_intake": intake,
                "trace_id": run["trace_id"],
                "handoff_event_id": event.event_id,
                "project_id": 71,
                "wbs_approval_id": approval_id,
                "delivery_run_id": release["delivery_run_id"],
            }
        )
    async with sessions() as session:
        released = list(
            (
                await session.scalars(
                    select(PJMEventOutbox).where(
                        PJMEventOutbox.event_type == EventTypes.PM_TASKS_READY_FOR_DEV,
                    )
                )
            ).all()
        )
        assert len(released) == (0 if partial else 1)
        record = await session.scalar(
            select(DecompositionRecord).where(DecompositionRecord.wp_id == wp_id)
        )
        if partial:
            assert "native_delivery_release" not in record.decompose_result
        else:
            assert released[0].event_id == written["dev_handoff_event_id"]
            envelope = record.decompose_result["native_delivery_release"]
            assert envelope["event_id"] == released[0].event_id
            assert envelope["payload"] == released[0].payload


async def test_postgres_competing_pjm_retries_stage_one_requeue(monkeypatch):
    async with _database() as (sessions, _):
        database = PJMDatabase(DATABASE_URL)
        monkeypatch.setattr(database, "async_session", sessions)
        store = SqlAlchemyPJMDecompositionStore(database)
        wp_id = WorkPackageId(902)
        async with store.transaction() as decomposition:
            await decomposition.create(wp_id, OpenProjectProjectId(71), {})
            await decomposition.update_status(wp_id, WRITE_FAILED)
            await decomposition.commit()

        read_work_package = AsyncMock(return_value={"subject": "Synthetic retry"})
        workflow = DecompositionRecoveryWorkflow(
            decomposition_store=store,
            op_client=Mock(get_work_package=read_work_package),
        )
        async with sessions() as locker, sessions() as observer:
            await locker.execute(select(DecompositionRecord).with_for_update())
            locker_pid = await locker.scalar(text("SELECT pg_backend_pid()"))
            async with asyncio.TaskGroup() as retries:
                first = retries.create_task(workflow.retry_decompose(wp_id))
                second = retries.create_task(workflow.retry_decompose(wp_id))
                try:
                    async with asyncio.timeout(10):
                        while True:
                            # Follow both direct waiters and waiters queued behind them.
                            waiting = await observer.scalar(
                                text(
                                    "WITH RECURSIVE blocked(pid) AS ("
                                    "  SELECT CAST(:locker_pid AS int)"
                                    "  UNION"
                                    "  SELECT activity.pid FROM pg_stat_activity AS activity"
                                    "  JOIN blocked ON blocked.pid = ANY(pg_blocking_pids(activity.pid))"
                                    ") SELECT count(*) - 1 FROM blocked"
                                ),
                                {"locker_pid": locker_pid},
                            )
                            if waiting == 2:
                                break
                            await observer.rollback()
                            await asyncio.sleep(0.01)
                    assert read_work_package.await_count == 2
                    assert await observer.scalar(select(PJMEventOutbox)) is None
                finally:
                    await locker.rollback()

        async with sessions() as session:
            outbox = list(await session.scalars(select(PJMEventOutbox)))
            assert len(outbox) == 1
            assert await session.scalar(select(DecompositionRecord)) is None

        replies = [first.result(), second.result()]
        (winner,) = [reply for reply in replies if reply.staged_events]
        (refused,) = [reply for reply in replies if not reply.staged_events]
        assert winner.response == {"status": "retrying", "wp_id": wp_id}
        assert refused.response["error_code"] == "pm.decomposition_not_found"
        (staged,) = winner.staged_events
        (row,) = outbox
        assert row.event_id == staged.event.event_id
        assert row.event_type == EventTypes.SYNC_TASK_NEEDS_DECOMPOSE
        assert row.status == "pending"
        assert row.payload["wp_id"] == wp_id
        assert row.payload["project_id"] == 71
