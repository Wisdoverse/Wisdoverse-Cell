"""Delivery handoff acceptance over isolated PostgreSQL."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import socket
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager
from datetime import UTC, datetime, timedelta
from importlib import import_module
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import uvicorn
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient
from sqlalchemy import MetaData, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agents.pjm_agent.api import pm as pjm_api
from agents.pjm_agent.core import decomposition_request_workflow
from agents.pjm_agent.core.config import PJMCoreConfig
from agents.pjm_agent.core.decompose import DecomposeError
from agents.pjm_agent.core.decomposition_orchestrator import DecompositionOrchestrator
from agents.pjm_agent.core.decomposition_recovery_workflow import DecompositionRecoveryWorkflow
from agents.pjm_agent.core.domain.lifecycle.decomposition_lifecycle import FAILED, WRITE_FAILED
from agents.pjm_agent.core.op_writer import OPWriterService
from agents.pjm_agent.db.database import DatabaseManager as PJMDatabase
from agents.pjm_agent.db.decomposition_store import (
    SqlAlchemyPJMDecompositionStore,
    _SqlAlchemyPJMDecompositionTransaction,
)
from agents.pjm_agent.db.outbox_store import SqlAlchemyPJMEventOutboxStore
from agents.pjm_agent.models.base import Base as PJMBase
from agents.pjm_agent.models.pm import DecompositionRecord, PJMEventOutbox
from agents.pjm_agent.models.schemas import TaskCheckResult, WBSResult
from agents.pjm_agent.service.agent import PMAgent
from agents.requirement_manager.adapters.delivery_context import HttpDeliveryContextVerifier
from agents.requirement_manager.api import delivery_handoff as handoff_api
from agents.requirement_manager.api import dependencies as requirement_dependencies
from agents.requirement_manager.api import feedback_router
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
from agents.requirement_manager.core.extractor import (
    ExtractedRequirement,
    ExtractionResult,
    RequirementExtractor,
)
from agents.requirement_manager.db.database import DatabaseManager as RequirementDatabase
from agents.requirement_manager.db.delivery_handoff import (
    RequirementDeliveryHandoffTable,
    SqlAlchemyDeliveryHandoffStore,
)
from agents.requirement_manager.db.executor_ledger import executor_table
from agents.requirement_manager.models import Base as RequirementBase
from agents.requirement_manager.models import Meeting, Requirement, RequirementEventOutbox
from agents.requirement_manager.service.agent import RequirementManagerAgent
from shared.api import ApiErrorCode
from shared.app import create_agent_app
from shared.capabilities.sync.api import sync as sync_api
from shared.capabilities.sync.db.database import DatabaseManager as SyncDatabase
from shared.capabilities.sync.db.database import get_db as get_sync_db
from shared.capabilities.sync.db.repository import SyncMappingRepository
from shared.capabilities.sync.models.base import Base as SyncBase
from shared.capabilities.sync.models.sync import SyncEventOutbox, SyncLog, SyncMapping
from shared.capabilities.sync.service.agent import SyncModule
from shared.config import settings
from shared.control_plane.api import create_control_plane_router
from shared.control_plane.approval_gate import ApprovalGateService
from shared.control_plane.models import (
    AgentRole,
    ApprovalRequest,
    CompanyContext,
    Goal,
    WorkItem,
    WorkItemStatus,
)
from shared.control_plane.store_factory import ControlPlaneStores
from shared.control_plane.tables import ApprovalRequestTable, control_plane_metadata
from shared.core.identifiers import OpenProjectProjectId, WorkPackageId
from shared.infra.agent_client import PMAgentClient
from shared.infra.event_bus import EventBus
from shared.infra.input_validator import InputValidator
from shared.infra.native_executor_store import SqlAlchemyNativeExecutorLedger
from shared.integrations.feishu import bitable as feishu_bitable
from shared.integrations.feishu.client import FeishuClient
from shared.integrations.openproject.client import OpenProjectClient
from shared.middleware import RateLimitMiddleware
from shared.middleware.internal_auth import verify_internal_key
from shared.schemas.agent import RetryableEventError
from shared.schemas.event import Event, EventTypes, event_from_outbox_row
from shared.schemas.event_payloads import PMTasksReadyForDevPayload

DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.asyncio


@asynccontextmanager
async def _database(
    *extra_metadata: MetaData, single_connection: bool = False,
) -> AsyncIterator[tuple[async_sessionmaker[AsyncSession], str]]:
    if not DATABASE_URL.startswith(("postgresql+asyncpg://", "postgresql://")):
        pytest.skip("TEST_DATABASE_URL must provide disposable PostgreSQL")

    schema = "requirement_delivery_test_" + uuid4().hex
    admin = create_async_engine(DATABASE_URL)
    async with admin.begin() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    pool_options = {"pool_size": 1, "max_overflow": 0, "pool_timeout": 1} if single_connection else {}
    engine = create_async_engine(
        DATABASE_URL,
        connect_args={"server_settings": {"search_path": schema}},
        **pool_options,
    )
    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(control_plane_metadata.create_all)
            await connection.run_sync(RequirementBase.metadata.create_all)
            await connection.run_sync(PJMBase.metadata.create_all)
            for metadata in extra_metadata:
                await connection.run_sync(metadata.create_all)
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
async def _listen(app: FastAPI, *, port: int = 0, threaded: bool = False):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", port))
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error"))
        if threaded:
            task = asyncio.create_task(asyncio.to_thread(server.run, sockets=[listener]))
        else:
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


@asynccontextmanager
async def _platform_sync_operator(monkeypatch, sessions, bus, provider_url):
    monkeypatch.setattr(settings, "app_env", "test")
    monkeypatch.setattr(settings, "internal_service_key", "synthetic-sync-key")
    monkeypatch.setattr(settings, "decompose_project_ids", "71")
    monkeypatch.setattr(settings, "feishu_pm_app_token", "")
    monkeypatch.setattr(settings, "feishu_bitable_app_token", "synthetic-app")
    monkeypatch.setattr(settings, "feishu_bitable_table_id", "synthetic-tasks")
    feishu = FeishuClient(
        app_id=f"synthetic-{uuid4().hex}", app_secret="synthetic-secret", base_url=provider_url
    )
    op = OpenProjectClient(base_url=provider_url, api_key="synthetic-op-key")
    monkeypatch.setattr(feishu_bitable, "get_feishu_client", lambda: feishu)
    sync_service = import_module("shared.capabilities.sync.service.agent")
    monkeypatch.setattr(sync_service, "get_op_client", lambda: op)
    monkeypatch.setattr(sync_service, "bitable_service", feishu_bitable.BitableService())
    database = SyncDatabase(DATABASE_URL)
    monkeypatch.setattr(database, "async_session", sessions)
    sync = SyncModule(
        db=database, bus=EventBus(redis_url=bus.redis_url, queue_prefix=bus.queue_prefix)
    )
    monkeypatch.setattr(sync_api, "get_agent", lambda: sync)
    app = FastAPI()
    async def read_mappings():
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_sync_db] = read_mappings
    app.include_router(sync_api.router, dependencies=[Depends(verify_internal_key)])
    await sync.startup()
    try:
        async with _listen(app) as sync_url, AsyncClient(
            base_url=sync_url,
            headers={"X-Internal-Key": settings.internal_service_key},
            timeout=60,
        ) as client:
            yield client, op
    finally:
        await sync.shutdown()


def _openproject_types(ids):
    elements = [{"_type": "Type", "id": type_id} for type_id in ids]
    return {
        "_type": "Collection",
        "total": len(elements),
        "count": len(elements),
        "_embedded": {"elements": elements},
    }


class _OpenProjectDelivery:
    def __init__(self, app, parent, *, uncertain_create=None, check_session=None, before_create=None):
        self.packages = {parent["id"]: {"description": {"raw": None}, **parent}}
        self.creates = []
        self.type_ids = [272, 267]
        self.reconciliation_pages = []
        self.uncertain_create = uncertain_create
        self.check_session = check_session
        self.before_create = before_create
        app.add_api_route("/api/v3/projects/71/types", self.read_types, methods=["GET"])
        app.add_api_route("/api/v3/work_packages/{wp_id}", self.read_package, methods=["GET"])
        app.add_api_route(
            "/api/v3/projects/71/work_packages", self.read_collection, methods=["GET"]
        )
        app.add_api_route("/api/v3/projects/71/work_packages", self.create, methods=["POST"])

    @staticmethod
    def _verify_key(request):
        assert request.headers["Authorization"] == "Basic YXBpa2V5OnN5bnRoZXRpYy1vcC1rZXk="

    async def read_types(self, request: Request):
        self._verify_key(request)
        if self.check_session:
            await self.check_session()
        return _openproject_types(self.type_ids)

    async def read_package(self, wp_id: int, request: Request):
        self._verify_key(request)
        if self.check_session:
            await self.check_session()
        if wp_id not in self.packages:
            raise HTTPException(404)
        return self.packages[wp_id]

    async def read_collection(self, request: Request, pageSize: int, offset: int, filters: str):
        self._verify_key(request)
        if self.check_session:
            await self.check_session()
        assert pageSize == 100 and filters == "[]"
        assert json.loads(request.query_params["sortBy"]) == [["id", "asc"]]
        self.reconciliation_pages.append(offset)
        elements = sorted(self.packages.values(), key=lambda item: item["id"])
        start = (offset - 1) * pageSize
        page = elements[start : start + pageSize]
        links = {
            "self": {"href": str(request.url)},
        }
        if start + pageSize < len(elements):
            links["nextByOffset"] = {"href": str(request.url.include_query_params(offset=offset + 1))}
        return {
            "_type": "WorkPackageCollection",
            "total": len(elements),
            "pageSize": pageSize,
            "offset": offset,
            "count": len(page),
            "_links": links,
            "_embedded": {"elements": page},
        }

    async def create(self, request: Request):
        self._verify_key(request)
        body = await request.json()
        self.creates.append(body)
        marker = body["description"]["raw"]
        assert isinstance(marker, str) and marker
        assert marker not in [create["description"]["raw"] for create in self.creates[:-1]]
        if self.before_create:
            await self.before_create(body)
        wp_id = [7712, 8814, 8832][len(self.creates) - 1]
        package = {
            "_type": "WorkPackage", "id": wp_id, **body,
            "_links": {**body["_links"], "project": {"href": "/api/v3/projects/71"}},
        }
        uncertain = self.uncertain_create if len(self.creates) == 2 else None
        if uncertain != "absent":
            self.packages[wp_id] = package
        if uncertain:
            raise HTTPException(503, detail="Synthetic lost acknowledgement")
        return JSONResponse(package, status_code=201)


@pytest.mark.parametrize(
    ("fault", "status_code", "status", "log_status"),
    [
        ("none", 200, "success", "completed"),
        ("page-two", 502, "failed", "failed"),
        (1254060, 200, "partial_failure", "partial_failure"),
        (1254302, 200, "partial_failure", "partial_failure"),
    ],
)
async def test_openproject_operator_sync_handoff(monkeypatch, fault, status_code, status, log_status):
    packages = {
        wp_id: {
            "id": wp_id,
            "subject": f"Synthetic work package {wp_id}",
            "description": {"raw": "Synthetic scope"},
            "percentageDone": 20,
            "_links": {
                "project": {"href": "/api/v3/projects/71", "title": "Synthetic project"},
                "type": {"title": {1: "Task", 2: "Feature"}.get(wp_id, "Bug")},
                "status": {"title": "Open"},
            },
        }
        for wp_id in range(1, 102)
    }
    rejection_code = fault if isinstance(fault, int) else None
    packages[101]["_links"]["parent"] = {"href": "/api/v3/work_packages/1"}
    provider = FastAPI()
    delivery = _OpenProjectDelivery(provider, packages[2])
    pages = []
    records = {}
    op_writes = []
    bitable_creates = []
    bitable_updates = []
    bitable_path = "/open-apis/bitable/v1/apps/synthetic-app/tables/synthetic-tasks/records"

    @provider.get("/api/v3/work_packages")
    async def read_page(pageSize: int, offset: int = 1):
        pages.append(offset)
        assert pageSize == 100
        if fault == "page-two" and offset == 2:
            raise HTTPException(403, detail="Synthetic second-page denial")
        start = (offset - 1) * pageSize
        elements = list(packages.values())[start : start + pageSize]
        links = {"self": {"href": f"/api/v3/work_packages?pageSize={pageSize}&offset={offset}"}}
        if start + pageSize < len(packages):
            links["nextByOffset"] = {
                "href": f"/api/v3/work_packages?pageSize={pageSize}&offset={offset + 1}"
            }
        return {
            "_type": "WorkPackageCollection",
            "total": len(packages),
            "pageSize": pageSize,
            "offset": offset,
            "count": len(elements),
            "_links": links,
            "_embedded": {"elements": elements},
        }

    @provider.api_route("/api/v3/{path:path}", methods=["POST", "PUT", "PATCH", "DELETE"])
    async def record_op_write(path: str, request: Request):
        op_writes.append((request.method, path))
        raise HTTPException(409, detail="Synthetic write boundary")

    @provider.post("/open-apis/auth/v3/tenant_access_token/internal")
    async def bitable_token():
        return {"code": 0, "msg": "ok", "tenant_access_token": "synthetic-token", "expire": 7200}

    @provider.post(bitable_path)
    async def create_record(request: Request):
        assert request.headers.get("Authorization") == "Bearer synthetic-token"
        fields = (await request.json())["fields"]
        wp_id = fields["关联 Feature ID (关键字段)"]
        bitable_creates.append(wp_id)
        if rejection_code is not None and wp_id == 50:
            return JSONResponse(
                {"code": rejection_code, "msg": "Synthetic row rejection"},
                status_code=403 if rejection_code == 1254302 else 200,
            )
        record_id = f"rec{len(bitable_creates)}"
        records[record_id] = fields
        return {"code": 0, "data": {"record": {"record_id": record_id}}}

    @provider.put(f"{bitable_path}/{{record_id}}")
    async def update_record(record_id: str, request: Request):
        assert request.headers.get("Authorization") == "Bearer synthetic-token"
        assert record_id in records
        bitable_updates.append(record_id)
        records[record_id] = (await request.json())["fields"]
        return {"code": 0, "data": {"record": {"record_id": record_id}}}

    async with (
        _database(SyncBase.metadata) as (sessions, _),
        _delivery_bus() as bus,
        # The Feishu SDK fetches tenant tokens synchronously.
        _listen(provider, threaded=True) as provider_url,
        _platform_sync_operator(monkeypatch, sessions, bus, provider_url) as (client, op),
    ):
        trigger = "/api/v1/sync/openproject/trigger"
        response = await client.post(trigger)
        assert response.status_code == status_code, response.text
        result = response.json()
        assert result["status"] == status
        expected_ids = set(packages)
        if fault == "page-two":
            expected_ids.clear()
        elif rejection_code is not None:
            expected_ids.remove(50)
        assert result["total_processed"] == len(expected_ids)
        assert pages == [1, 2]
        assert sorted(bitable_creates) == (sorted(packages) if expected_ids else [])
        assert bitable_updates == op_writes == []
        expected_fields = {
            wp_id: {
                "关联 Feature ID (关键字段)": wp_id,
                "任务(动宾短语)": packages[wp_id]["subject"],
                "状态": "Open",
                "完成百分比": 20,
            }
            for wp_id in expected_ids
        }
        assert {
            fields["关联 Feature ID (关键字段)"]: fields for fields in records.values()
        } == expected_fields
        async with sessions() as session:
            mappings = {
                row.op_work_package_id: row for row in await session.scalars(select(SyncMapping))
            }
            (log,) = await session.scalars(select(SyncLog))
            outbox = list(await session.scalars(select(SyncEventOutbox)))
        assert set(mappings) == expected_ids
        for wp_id, mapping in mappings.items():
            assert mapping.op_project_id == 71
            assert records[mapping.feishu_record_id] == expected_fields[wp_id]
        assert (log.sync_type, log.status, log.records_processed) == (
            "op_to_feishu", log_status, len(expected_ids)
        )
        assert log.completed_at is not None
        assert all(row.status == "published" for row in outbox)
        (started,) = [row for row in outbox if row.event_type == EventTypes.SYNC_STARTED]
        assert started.payload == {"triggered_by": "api", "scope": "openproject"}
        terminal_type = EventTypes.SYNC_FAILED if fault == "page-two" else EventTypes.SYNC_COMPLETED
        (terminal,) = [row for row in outbox if row.event_type == terminal_type]
        assert terminal.trace_id == started.trace_id
        published = await _next_delivery_event(bus, terminal_type, "sync-operator-check")
        assert published.event_id == terminal.event_id
        assert published.payload == terminal.payload
        if fault == "page-two":
            assert len(outbox) == 2
            assert terminal.payload == {
                "scope": "openproject",
                "error_code": "sync_scope_failed",
                "error": "openproject_read_failed",
            }
            assert result["error"] == log.error_message == terminal.payload["error"]
            assert result["errors"] == []
            return

        (handoff,) = [row for row in outbox if row.event_type == EventTypes.SYNC_TASK_NEEDS_DECOMPOSE]
        assert len(outbox) == 3
        assert terminal.payload == {
            "scope": "openproject",
            "synced_count": len(expected_ids),
            "errors": result["errors"],
        }
        assert (handoff.payload["wp_id"], handoff.payload["wp_type"], handoff.payload["project_id"]) == (
            2, "Feature", 71
        )
        if rejection_code is not None:
            (row_error,) = result["errors"]
            assert row_error == "openproject_projection_failed: wp_id=50"
            assert row_error in log.error_message

            rejection_code = None
            packages = {50: packages[50]}
            corrected = await client.post(trigger)
            assert corrected.status_code == 200 and corrected.json()["status"] == "success"
            assert corrected.json()["total_processed"] == 1
            assert bitable_creates.count(50) == 2
            assert len(records) == 101
            assert bitable_updates == op_writes == []
            return

        assert result["errors"] == []
        assert log.error_message is None
        await _assert_pending_platform_handoff(
            monkeypatch, client, sessions, bus, op, trigger, handoff.event_id, delivery,
        )
        assert op_writes == []
        assert pages == [1, 2, 1, 2]
        assert sorted(bitable_creates) == sorted(expected_ids)
        assert sorted(bitable_updates) == sorted(records)
        async with sessions() as session:
            replayed_mappings = {
                row.op_work_package_id: (row.id, row.feishu_record_id)
                for row in await session.scalars(select(SyncMapping))
            }
        assert replayed_mappings == {
            wp_id: (mapping.id, mapping.feishu_record_id) for wp_id, mapping in mappings.items()
        }


@pytest.mark.parametrize("fault", ["lost_acknowledgement", "mapping_rollback"])
async def test_openproject_operator_sync_recovers_create(monkeypatch, fault):
    provider = FastAPI()
    records = {}
    create_attempts = []
    updates = []
    visible_count = 1
    bitable_path = "/open-apis/bitable/v1/apps/synthetic-app/tables/synthetic-tasks/records"
    wp_field = "关联 Feature ID (关键字段)"
    package = {
        "id": 2,
        "subject": "Recover the projection",
        "_links": {
            "project": {"href": "/api/v3/projects/71", "title": "Synthetic project"},
            "type": {"title": "Feature"},
        },
    }

    delivery = _OpenProjectDelivery(provider, package)

    @provider.get("/api/v3/work_packages")
    async def read_page():
        return {
            "_type": "WorkPackageCollection",
            "total": 1,
            "pageSize": 100,
            "offset": 1,
            "count": 1,
            "_links": {"self": {"href": "/api/v3/work_packages?pageSize=100&offset=1"}},
            "_embedded": {"elements": [package]},
        }

    @provider.post("/open-apis/auth/v3/tenant_access_token/internal")
    async def token():
        return {"code": 0, "tenant_access_token": "synthetic-token", "expire": 7200}

    @provider.post(bitable_path)
    async def create_record(request: Request):
        fields = (await request.json())["fields"]
        create_attempts.append(fields[wp_field])
        record_id = f"rec{len(create_attempts)}"
        records[record_id] = fields
        if fault == "lost_acknowledgement":
            raise HTTPException(503, detail="Synthetic lost acknowledgement")
        return {"code": 0, "data": {"record": {"record_id": record_id}}}

    @provider.get(bitable_path)
    async def find_record(request: Request):
        assert request.query_params["filter"] == f"CurrentValue.[{wp_field}]=2"
        assert request.query_params["page_size"] == "2"
        fields = {wp_field: str(records["rec1"][wp_field])}
        items = [{"record_id": f"rec{index + 1}", "fields": fields} for index in range(visible_count)]
        return {"code": 0, "data": {"items": items, "has_more": False, "total": len(items)}}

    @provider.put(f"{bitable_path}/{{record_id}}")
    async def update_record(record_id: str, request: Request):
        updates.append(record_id)
        records[record_id] = (await request.json())["fields"]
        return {"code": 0, "data": {"record": {"record_id": record_id}}}

    trigger = "/api/v1/sync/openproject/trigger"
    mapping_url = "/api/v1/sync/mappings"
    diagnostic = ["openproject_projection_reconciliation_required: wp_id=2"]
    async with (
        _database(SyncBase.metadata, single_connection=True) as (sessions, _),
        _delivery_bus() as bus,
        _listen(provider, threaded=True) as provider_url,
    ):
        if fault == "mapping_rollback":
            async with sessions.begin() as session:
                await session.execute(text(
                    "ALTER TABLE sync_agent_mappings ADD CONSTRAINT synthetic_mapping_failure "
                    "CHECK (feishu_record_id IS NULL)"
                ))
        async with _platform_sync_operator(monkeypatch, sessions, bus, provider_url) as (client, _):
            first = await client.post(trigger)
            assert first.status_code == 502
            assert first.json()["errors"] == diagnostic
            assert await bus.get_queue_length(EventTypes.SYNC_TASK_NEEDS_DECOMPOSE) == 0
            assert (await client.get(mapping_url)).json() == {"total": 0, "items": []}
            pending = (await client.get(mapping_url, params={"pending_create": True})).json()
            assert pending["total"] == 1
            (intent,) = pending["items"]
            assert (intent["op_work_package_id"], intent["feishu_record_id"]) == (2, None)
            assert "bitable_target" not in intent

        if fault == "mapping_rollback":
            async with sessions.begin() as session:
                await session.execute(text(
                    "ALTER TABLE sync_agent_mappings DROP CONSTRAINT synthetic_mapping_failure"
                ))

        async with _platform_sync_operator(monkeypatch, sessions, bus, provider_url) as (client, op):
            for visible_count in (0, 2):
                inconclusive = await client.post(trigger)
                assert inconclusive.status_code == 502
                assert inconclusive.json()["errors"] == diagnostic
                assert create_attempts == [2]
                assert updates == []
                assert await bus.get_queue_length(EventTypes.SYNC_TASK_NEEDS_DECOMPOSE) == 0

            visible_count = 1
            recovered = await client.post(trigger)
            assert recovered.status_code == 200, recovered.text
            assert create_attempts == [2]
            assert updates == ["rec1"]
            assert recovered.json()["total_processed"] == 1
            async with sessions() as session:
                (mapping,) = await session.scalars(select(SyncMapping))
                assert (mapping.id, mapping.op_work_package_id, mapping.feishu_record_id) == (
                    intent["id"], 2, "rec1"
                )
                (handoff,) = await session.scalars(
                    select(SyncEventOutbox).where(
                        SyncEventOutbox.event_type == EventTypes.SYNC_TASK_NEEDS_DECOMPOSE
                    )
                )
            assert (await client.get(mapping_url, params={"pending_create": True})).json() == {
                "total": 0, "items": [],
            }
            await _assert_pending_platform_handoff(
                monkeypatch, client, sessions, bus, op, trigger, handoff.event_id, delivery, processed=1,
            )
            async with sessions() as session:
                session.add(SyncMapping(op_work_package_id=100))
                session.add_all(
                    SyncMapping(op_work_package_id=wp_id, bitable_target="synthetic-bound-target")
                    for wp_id in range(101, 112)
                )
                await session.commit()
            pending = (await client.get(mapping_url, params={"pending_create": True})).json()
            assert pending["total"] == 12
            assert {item["op_work_package_id"] for item in pending["items"]} == set(range(100, 112))
            default = (await client.get(mapping_url)).json()
            assert default["total"] == 2
            assert {item["op_work_package_id"] for item in default["items"]} == {2, 100}
        assert create_attempts == [2]
        assert set(records) == {"rec1"}


async def test_postgres_bitable_reservation_ownership_survives_downgrade_refusal():
    revision = import_module("migrations.versions.20261225_sync_projection_target")
    contenders = (101, 102) * 3
    ready = asyncio.Barrier(len(contenders))
    target = "synthetic-bitable-target"

    async with _database(SyncBase.metadata) as (sessions, _):
        async def reserve(wp_id: int) -> int | None:
            async with sessions.begin() as session:
                await session.connection()
                await ready.wait()
                return await SyncMappingRepository(session).reserve_create(wp_id, 71, target)

        async def migrate(operation):
            def invoke(connection):
                with Operations.context(MigrationContext.configure(connection)):
                    operation()

            async with sessions.begin() as session:
                await (await session.connection()).run_sync(invoke)

        async with asyncio.timeout(10), asyncio.TaskGroup() as races:
            claims = [races.create_task(reserve(wp_id)) for wp_id in contenders]
        winners = [
            (wp_id, claim.result()) for wp_id, claim in zip(contenders, claims, strict=True)
            if claim.result() is not None
        ]
        assert sorted(wp_id for wp_id, _ in winners) == [101, 102]
        owners = dict(winners)
        legacy = SyncMapping(op_work_package_id=103)
        async with sessions.begin() as session:
            await SyncMappingRepository(session).complete_create(
                owners[102], "rec102", "Completed projection"
            )
            session.add(legacy)

        with pytest.raises(DBAPIError, match="Reconcile pending Bitable creations"):
            await migrate(revision.downgrade)

        async with sessions.begin() as session:
            repository = SyncMappingRepository(session)
            pending = await repository.list_pending_creates()
            assert {row.op_work_package_id: (row.id, row.bitable_target) for row in pending} == {
                101: (owners[101], target),
                103: (legacy.id, None),
            }
            await repository.complete_create(owners[101], "rec101", "Completed projection")

        await migrate(revision.downgrade)
        await migrate(revision.upgrade)
        async with sessions() as session:
            rows = await SyncMappingRepository(session).list_all()
            assert {row.op_work_package_id: (row.id, row.feishu_record_id, row.bitable_target)
                    for row in rows} == {
                101: (owners[101], "rec101", None),
                102: (owners[102], "rec102", None),
                103: (legacy.id, None, None),
            }


def _pjm_orchestrator(pjm, op, decompose, bus, company_id, *, check_task=None):
    database = pjm._db_manager
    return DecompositionOrchestrator(
        db_manager=database,
        op_writer=OPWriterService(op),
        op_client=op,
        decompose_service=Mock(decompose=decompose, check_task_detail=check_task or AsyncMock()),
        push_service=Mock(send_decompose_failure=AsyncMock()),
        create_event_fn=pjm.create_event,
        event_publisher=bus,
        decomposition_store=SqlAlchemyPJMDecompositionStore(database),
        outbox_store=SqlAlchemyPJMEventOutboxStore(database),
        approval_gate=ApprovalGateService(
            source_agent_id=pjm.agent_id,
            session_provider=database.session,
            default_company_id=company_id,
            enabled=True,
            enforced=True,
        ),
        config=PJMCoreConfig(company_id=company_id),
        validate_retry_payload=InputValidator(
            max_payload_bytes=settings.max_payload_size_bytes,
        ).validate,
    )


@asynccontextmanager
async def _pjm_http(monkeypatch, pjm, *, control_plane_sessions=None):
    monkeypatch.setattr(pjm_api, "get_agent", lambda: pjm)
    if control_plane_sessions is None:
        app = FastAPI()
        app.include_router(pjm_api.router, dependencies=[Depends(verify_internal_key)])
    else:
        monkeypatch.setattr(RateLimitMiddleware, "_get_redis", AsyncMock(return_value=None))
        app = create_agent_app(
            pjm,
            evolution_enabled=False,
            harden_excluded=True,
            routers=[(pjm_api.router, [Depends(verify_internal_key)])],
        )
        app.include_router(create_control_plane_router(
            session_provider=_session_provider(control_plane_sessions),
        ))
    async with _listen(app) as pjm_url, AsyncClient(
        base_url=pjm_url,
        headers={
            "X-Internal-Key": settings.internal_service_key,
            "X-API-Key": settings.pm_api_key,
        },
        timeout=20,
    ) as pm:
        yield pm


async def _pjm_proposal(pm, url):
    pending = await pm.get(url)
    assert pending.status_code == 200, pending.text
    assert pending.json()["status"] == "pending"
    proposal = pending.json()["decompose_result"]
    assert re.fullmatch(r"[0-9a-f]{32}", proposal["proposal_id"])
    return proposal


async def _assert_legacy_dev(
    sessions, bus, handoff, *, confirmed_ids, task_ids, operator="synthetic-reviewer",
):
    async with sessions() as session:
        (record,) = await session.scalars(select(DecompositionRecord))
        (approval,) = await session.scalars(select(ApprovalRequestTable))
        (outbox,) = await session.scalars(select(PJMEventOutbox).where(
            PJMEventOutbox.event_type == EventTypes.PM_TASKS_READY_FOR_DEV,
        ))
    assert record.status == approval.status == "approved"
    assert record.approved_by == approval.resolved_by == operator
    assert approval.trace_id == outbox.trace_id == handoff.metadata.trace_id
    assert outbox.status == "published"
    assert "native_delivery_claim" not in record.decompose_result
    journal = record.decompose_result["openproject_write"]
    assert journal["confirmed_ids"] == confirmed_ids
    assert journal["pending_marker"] is None
    assert journal["dev_event_id"] == outbox.event_id
    payload = PMTasksReadyForDevPayload.model_validate(outbox.payload)
    assert [task.id for task in payload.tasks] == task_ids
    assert payload.wp_id == handoff.payload["wp_id"]
    expected_context = {}
    if "requirement_id" in handoff.payload:
        expected_context = {
            field: handoff.payload[field]
            for field in ("company_id", "requirement_id", "requirement_hash", "goal_id", "work_item_id")
        }
        expected_context.update(
            handoff_event_id=handoff.event_id, trace_id=handoff.metadata.trace_id,
        )
        assert (approval.goal_id, approval.work_item_id) == (
            handoff.payload["goal_id"], handoff.payload["work_item_id"],
        )
    assert payload.delivery_context == record.decompose_result.get("delivery_context", {}) == expected_context
    published = await _next_delivery_event(bus, EventTypes.PM_TASKS_READY_FOR_DEV, "dev-agent")
    assert (published.event_id, published.payload, published.metadata.trace_id) == (
        outbox.event_id, outbox.payload, outbox.trace_id,
    )
    assert await bus.get_queue_length(EventTypes.PM_TASKS_READY_FOR_DEV) == 1


async def _assert_pending_platform_handoff(
    monkeypatch, client, sessions, bus, op, trigger, event_id, delivery, *, processed=101,
):
    company_id = "cmp_platform_sync"
    async with sessions() as session:
        await ControlPlaneStores(session).companies.create_company(
            CompanyContext(company_id=company_id, name="Synthetic platform sync")
        )
        await session.commit()
    database = PJMDatabase(DATABASE_URL)
    monkeypatch.setattr(database, "async_session", sessions)
    pjm = PMAgent(db=database, bus=bus)
    decompose = AsyncMock(
        return_value=WBSResult.model_validate(
            {
                "summary": "Synthetic delivery",
                "subtasks": [{
                    "subject": "Deliver the feature",
                    "estimated_days": 1,
                    "children": [{"subject": "Implement the feature", "estimated_hours": 1}],
                }],
            }
        )
    )
    pjm._decomposition_orchestrator = _pjm_orchestrator(pjm, op, decompose, bus, company_id)
    handoff_type = EventTypes.SYNC_TASK_NEEDS_DECOMPOSE
    async with aclosing(bus.subscribe([handoff_type], group=pjm.agent_id)) as events:
        first_event = await asyncio.wait_for(anext(events), 15)
        assert first_event.event_id == event_id
        (proposed,) = await pjm.handle_event(first_event)
        assert proposed.event_type == EventTypes.PM_DECOMPOSE_COMPLETED
        assert proposed.payload["status"] == "pending"
        async with sessions() as session:
            (original_record,) = await session.scalars(select(DecompositionRecord))
            (original_approval,) = await session.scalars(select(ApprovalRequestTable))
        assert await pjm.handle_event(first_event) == []
        replay = await client.post(trigger)
        assert replay.status_code == 200 and replay.json()["status"] == "success", replay.text
        assert replay.json()["total_processed"] == processed
        second_event = await asyncio.wait_for(anext(events), 15)
        assert second_event.event_id != first_event.event_id
        assert second_event.payload == first_event.payload
        assert await pjm.handle_event(second_event) == []

    decompose.assert_awaited_once()
    assert await bus.get_queue_length(handoff_type) == 2
    assert await bus.get_queue_length(EventTypes.PM_TASKS_READY_FOR_DEV) == 0
    async with sessions() as session:
        (record,) = await session.scalars(select(DecompositionRecord))
        (approval,) = await session.scalars(select(ApprovalRequestTable))
        assert await session.scalar(select(PJMEventOutbox)) is None
    assert (record.wp_id, record.project_id, record.status) == (2, 71, "pending")
    assert record.id == original_record.id
    assert record.approved_at is None
    assert record.decompose_result["control_plane_approval_id"] == approval.approval_id
    assert approval.approval_id == original_approval.approval_id
    assert approval.company_id == company_id
    assert approval.status == "pending"
    assert approval.source_agent_id == pjm.agent_id
    assert approval.affected_resources[:2] == ["openproject:project:71", "openproject:wp:2"]
    assert re.fullmatch(r"pjm:wbs:sha256:[0-9a-f]{64}", approval.affected_resources[2])
    assert record.decompose_result["proposal_resources"] == approval.affected_resources
    assert approval.resolved_by is None
    assert approval.trace_id == first_event.metadata.trace_id
    assert delivery.creates == []
    async with _pjm_http(monkeypatch, pjm) as pm:
        url = "/api/v1/pm/decompose/2"
        proposal = await _pjm_proposal(pm, url)
        assert proposal == record.decompose_result
        decision = {"operator": "synthetic-reviewer", "proposal_id": proposal["proposal_id"]}
        denied = await pm.post(f"{url}/approve", json=decision, headers={"X-Internal-Key": ""})
        assert denied.status_code == 401, denied.text
        approved = await pm.post(f"{url}/approve", json=decision)
        assert approved.status_code == 200 and approved.json()["success"] is True, approved.text
        assert (approved.json()["story_count"], approved.json()["task_count"]) == (1, 1)
        await _assert_legacy_dev(
            sessions, bus, first_event, confirmed_ids=[7712, 8814], task_ids=[8814],
        )
    assert [create["_links"]["parent"]["href"] for create in delivery.creates] == [
        "/api/v3/work_packages/2", "/api/v3/work_packages/7712",
    ]
    await database.close()


_PJM_COMPANY = "cmp_legacy_delivery"
_PJM_REVIEW_URL = "/api/v1/pm/decompose/902"
_PJM_REVIEWER = "synthetic-delivery-reviewer"
_PJM_PARENT = {
    "id": 902,
    "subject": "Synthetic parent",
    "_links": {"project": {"href": "/api/v3/projects/71"}},
}


@asynccontextmanager
async def _legacy_pjm(
    monkeypatch, sessions, bus, provider_url, *, check_task=None, company_id=_PJM_COMPANY,
):
    monkeypatch.setattr(settings, "app_env", "test")
    monkeypatch.setattr(settings, "internal_service_key", "synthetic-pjm-internal-key")
    monkeypatch.setattr(settings, "pm_api_key", "synthetic-pjm-key")
    monkeypatch.setattr(settings, "control_plane_company_id", company_id)
    database = PJMDatabase(DATABASE_URL)
    monkeypatch.setattr(database, "async_session", sessions)
    pjm = PMAgent(db=database, bus=bus)
    op = OpenProjectClient(base_url=provider_url, api_key="synthetic-op-key")
    decompose = AsyncMock(return_value=WBSResult.model_validate({
        "summary": "Synthetic delivery",
        "subtasks": [{
            "subject": "Deliver the feature",
            "estimated_days": 1,
            "children": [
                {"subject": "Implement the feature", "estimated_hours": 1},
                {"subject": "Verify the feature", "estimated_hours": 2},
            ],
        }],
    }))
    pjm._decomposition_orchestrator = _pjm_orchestrator(
        pjm, op, decompose, bus, company_id, check_task=check_task,
    )
    try:
        yield pjm, decompose
    finally:
        await op.close()
        await database.close()


async def _legacy_handoff(sessions, bus, pjm, *, wp_type="Feature", trace_id="tr_synthetic_pjm_delivery"):
    payload = {
        "wp_id": 902,
        "project_id": 71,
        "subject": "Synthetic parent",
        "wp_type": wp_type,
        "assignee_id": 28,
    }
    source = "sync-module"
    if wp_type == "Feature":
        source = "requirement-manager"
        payload.update(
            company_id=_PJM_COMPANY,
            requirement_id="req_synthetic",
            requirement_hash="5" * 64,
            goal_id="goal_synthetic",
            work_item_id="wi_synthetic",
        )
    async with sessions.begin() as session:
        stores = ControlPlaneStores(session)
        await stores.companies.create_company(
            CompanyContext(company_id=_PJM_COMPANY, name="Synthetic legacy delivery"),
        )
        if wp_type == "Feature":
            await stores.goals.create_goal(Goal(
                company_id=_PJM_COMPANY, goal_id=payload["goal_id"], title="Synthetic goal",
            ))
            await stores.work_items.create_work_item(WorkItem(
                company_id=_PJM_COMPANY, goal_id=payload["goal_id"],
                work_item_id=payload["work_item_id"], title="Synthetic work",
            ))
    sent = Event.create(
        event_type=EventTypes.SYNC_TASK_NEEDS_DECOMPOSE,
        source_agent=source,
        payload=payload,
        trace_id=trace_id,
    )
    await bus.publish(sent)
    received = await _next_delivery_event(bus, sent.event_type, pjm.agent_id)
    assert received.event_id == sent.event_id
    await pjm.handle_event(received)
    return received


async def _assert_no_legacy_dev(sessions, bus):
    async with sessions() as session:
        (record,) = await session.scalars(select(DecompositionRecord))
        assert await session.scalar(select(PJMEventOutbox).where(
            PJMEventOutbox.event_type == EventTypes.PM_TASKS_READY_FOR_DEV,
        )) is None
    assert await bus.get_queue_length(EventTypes.PM_TASKS_READY_FOR_DEV) == 0
    return record


def _task_refinement_check():
    return AsyncMock(return_value=TaskCheckResult(
        detailed=False,
        reason="Split this task into bounded changes.",
        subtasks=[
            {"subject": "Implement the change", "estimated_hours": 3},
            {"subject": "Verify the change", "estimated_hours": 1},
        ],
    ))


@pytest.mark.parametrize("decision", ["approve", "reject", "control-plane-reject"])
async def test_legacy_pjm_task_refinement_http_approval(monkeypatch, decision):
    provider = FastAPI()
    creating = asyncio.Event()
    release_create = asyncio.Event()

    async def before_create(_body):
        creating.set()
        await asyncio.wait_for(release_create.wait(), 10)

    delivery = _OpenProjectDelivery(provider, _PJM_PARENT, before_create=before_create)
    check_task = _task_refinement_check()
    async with (
        _database(single_connection=True) as (sessions, _),
        _delivery_bus() as bus,
        _listen(provider) as endpoint,
        _legacy_pjm(monkeypatch, sessions, bus, endpoint, check_task=check_task) as (pjm, decompose),
        _pjm_http(monkeypatch, pjm, control_plane_sessions=sessions) as pm,
    ):
        handoff = await _legacy_handoff(sessions, bus, pjm, wp_type="Task")
        proposal = await _pjm_proposal(pm, _PJM_REVIEW_URL)
        assert proposal["type"] == "task_refinement"
        assert [task["subject"] for task in proposal["subtasks"]] == [
            "Implement the change", "Verify the change",
        ]
        for action in ("approve", "reject"):
            for extra in ({}, {"proposal_id": "f" * 32}):
                denied = await pm.post(
                    f"{_PJM_REVIEW_URL}/{action}", json={"operator": _PJM_REVIEWER, **extra},
                )
                assert denied.status_code == 403, denied.text
                assert denied.headers["X-Error-Code"] == "pm.decomposition_forbidden"
        record = await _assert_no_legacy_dev(sessions, bus)
        assert record.status == "pending" and delivery.creates == []
        async with sessions() as session:
            (approval,) = await session.scalars(select(ApprovalRequestTable))
            assert approval.status == "pending"
        command = {"operator": _PJM_REVIEWER, "proposal_id": proposal["proposal_id"]}
        if decision == "control-plane-reject":
            token = _operator_token(
                monkeypatch, companies=[_PJM_COMPANY], scopes=["control-plane:read", "approval:resolve"],
            )
            rejected = await pm.post(
                f"/api/v1/control-plane/approvals/{approval.approval_id}/reject",
                headers={"X-Control-Plane-Operator-Token": token},
                json={},
            )
            assert rejected.status_code == 200, rejected.text
            denied = await pm.post(f"{_PJM_REVIEW_URL}/approve", json=command)
            assert denied.status_code == 403, denied.text
            assert denied.json()["detail"] == "The control-plane approval does not authorize this decision."
            assert (await _assert_no_legacy_dev(sessions, bus)).status == "pending"

        if decision == "approve":
            for header, error_code in (
                ("X-API-Key", ApiErrorCode.API_KEY_INVALID_OR_MISSING),
                ("X-Internal-Key", ApiErrorCode.INTERNAL_AUTH_UNAUTHORIZED),
            ):
                request = pm.build_request("POST", f"{_PJM_REVIEW_URL}/approve", json=command)
                del request.headers[header]
                denied = await pm.send(request)
                assert denied.status_code == 401, denied.text
                assert denied.headers["X-Error-Code"] == error_code
            assert (await _assert_no_legacy_dev(sessions, bus)).status == "pending"
            assert delivery.creates == []

            monkeypatch.setattr(settings, "pjm_agent_url", str(pm.base_url))
            async with asyncio.TaskGroup() as requests:
                in_flight = requests.create_task(PMAgentClient().approve_decomposition(
                    _PJM_PARENT["id"], _PJM_REVIEWER, proposal_id=proposal["proposal_id"],
                ))
                try:
                    await asyncio.wait_for(creating.wait(), 10)
                    rejected = await pm.post(f"{_PJM_REVIEW_URL}/reject", json=command)
                    assert rejected.status_code == 400, rejected.text
                    assert (await _assert_no_legacy_dev(sessions, bus)).status == "writing"
                finally:
                    release_create.set()
            approved = in_flight.result()
            assert approved is not None and approved["success"] is True, approved
            assert (approved["story_count"], approved["task_count"]) == (0, 2)
            assert [request["_links"]["parent"]["href"] for request in delivery.creates] == [
                "/api/v3/work_packages/902", "/api/v3/work_packages/902",
            ]
            assert all(
                request["_links"]["assignee"]["href"] == "/api/v3/users/28"
                for request in delivery.creates
            )
            await _assert_legacy_dev(
                sessions, bus, handoff, confirmed_ids=[7712, 8814], task_ids=[7712, 8814],
                operator=_PJM_REVIEWER,
            )
        else:
            rejected = await pm.post(f"{_PJM_REVIEW_URL}/reject", json=command)
            assert rejected.status_code == 200 and rejected.json()["success"] is True, rejected.text
            assert (await _assert_no_legacy_dev(sessions, bus)).status == "rejected"
            assert delivery.creates == []
            async with sessions() as session:
                (approval,) = await session.scalars(select(ApprovalRequestTable))
                assert (approval.status, approval.resolved_by) == ("rejected", _PJM_REVIEWER)
        decompose.assert_not_awaited()
        check_task.assert_awaited_once()


def _earlier_sync(handoff):
    return Event.create(
        event_type=handoff.event_type,
        source_agent="sync-module",
        payload={
            "wp_id": handoff.payload["wp_id"],
            "project_id": handoff.payload["project_id"],
            "subject": "Earlier Sync snapshot",
            "wp_type": handoff.payload["wp_type"],
            "assignee_id": 67,
        },
        trace_id="tr_earlier_sync",
    )


def _retry_scope(pjm):
    return {
        "company_id": _PJM_COMPANY,
        "write_target": pjm._decomposition_orchestrator._op_writer.write_target,
        "requires_approval": True,
    }


async def _retry_with_competing_sync(sessions, bus, pjm, pm, planner, handoff, before, queue_length):
    retry_url = f"{_PJM_REVIEW_URL}/retry"
    wp_type = handoff.payload["wp_type"]
    delayed = _earlier_sync(handoff)
    retried = await pm.post(retry_url)
    assert retried.status_code == 200 and retried.json()["status"] == "retrying", retried.text
    assert await bus.get_queue_length(handoff.event_type) == queue_length + 1
    requeued = await _next_delivery_event(bus, handoff.event_type, pjm.agent_id)
    assert requeued.source_agent == pjm.agent_id
    assert requeued.event_id != handoff.event_id
    assert requeued.payload["wp_type"] == wp_type
    assert requeued.payload["description"] == ""

    repeated = await pm.post(retry_url)
    assert repeated.status_code == 400, repeated.text
    assert await bus.get_queue_length(handoff.event_type) == queue_length + 1
    async with sessions() as session:
        (staged_retry,) = await session.scalars(select(PJMEventOutbox).where(
            PJMEventOutbox.event_type == handoff.event_type,
        ))
    assert staged_retry.event_id == requeued.event_id

    assert await bus.publish(delayed)
    received = await _next_delivery_event(bus, delayed.event_type, pjm.agent_id)
    assert received == delayed
    assert await pjm.handle_event(received) == []
    retained = await _assert_no_legacy_dev(sessions, bus)
    assert (retained.id, retained.status, retained.approved_by, retained.assignee_id) == (
        before.id, "rejected", _PJM_REVIEWER, handoff.payload["assignee_id"],
    )
    assert retained.decompose_result == {
        **before.decompose_result, "retry_event_id": requeued.event_id, "retry_scope": _retry_scope(pjm),
    }

    planner.assert_not_awaited()

    async def generate_plan(**_):
        assert planner.await_count == 1
        competing = delayed.model_copy(update={"event_id": "evt_synthetic_pjm_competing_sync"})
        assert await pjm.handle_event(competing) == []
        during = await _assert_no_legacy_dev(sessions, bus)
        assert (during.id, during.status, during.assignee_id) == (
            before.id, "rejected", before.assignee_id,
        )
        assert during.decompose_result["retry_event_id"] == requeued.event_id
        return planner.return_value

    planner.side_effect = generate_plan
    await pjm.handle_event(requeued)
    return requeued


async def _reject_legacy_proposal(sessions, bus, pjm, pm, wp_type, *, trace_id="tr_synthetic_pjm_delivery"):
    handoff = await _legacy_handoff(sessions, bus, pjm, wp_type=wp_type, trace_id=trace_id)
    proposal = await _pjm_proposal(pm, _PJM_REVIEW_URL)
    rejected = await pm.post(f"{_PJM_REVIEW_URL}/reject", json={
        "operator": _PJM_REVIEWER, "proposal_id": proposal["proposal_id"],
    })
    assert rejected.status_code == 200 and rejected.json()["success"] is True, rejected.text
    before = await _assert_no_legacy_dev(sessions, bus)
    assert (before.status, before.approved_by) == ("rejected", _PJM_REVIEWER)
    return handoff, proposal, before


def _legacy_delivery(provider, wp_type, **kwargs):
    return _OpenProjectDelivery(provider, {
        **_PJM_PARENT,
        "_links": {**_PJM_PARENT["_links"], "type": {"title": wp_type}},
    }, **kwargs)


@pytest.mark.parametrize("wp_type", ["Feature", "Task"])
async def test_legacy_handoff_replay_preserves_operator_rejection(monkeypatch, wp_type):
    monkeypatch.setattr(settings, "max_payload_size_bytes", 2048)
    provider = FastAPI()
    delivery = _legacy_delivery(provider, wp_type)
    check_task = _task_refinement_check()
    async with (
        _database(single_connection=True) as (sessions, _),
        _delivery_bus() as bus,
        _listen(provider) as endpoint,
    ):
        async with (
            _legacy_pjm(monkeypatch, sessions, bus, endpoint, check_task=check_task) as (pjm, _),
            _pjm_http(monkeypatch, pjm) as pm,
        ):
            handoff, proposal, before = await _reject_legacy_proposal(sessions, bus, pjm, pm, wp_type)

        check_task.reset_mock()
        redelivery = handoff.model_copy(update={
            "metadata": handoff.metadata.model_copy(update={
                "retry_count": handoff.metadata.retry_count + 1,
            }),
        })
        fresh = handoff.model_copy(update={"event_id": "evt_synthetic_pjm_new_handoff"})
        assert fresh.event_id != handoff.event_id
        async with (
            _legacy_pjm(monkeypatch, sessions, bus, endpoint, check_task=check_task) as (pjm, decompose),
            _pjm_http(monkeypatch, pjm) as pm,
        ):
            for replay in (handoff, redelivery, fresh):
                assert await bus.publish(replay)
                received = await _next_delivery_event(bus, replay.event_type, pjm.agent_id)
                assert received == replay
                emitted = await pjm.handle_event(received)
                after = await _assert_no_legacy_dev(sessions, bus)
                assert (after.id, after.status, after.approved_by, after.decompose_result) == (
                    before.id, before.status, before.approved_by, before.decompose_result,
                )
                assert all(event.event_type != EventTypes.PM_TASKS_READY_FOR_DEV for event in emitted)
                async with sessions() as session:
                    (approval,) = await session.scalars(select(ApprovalRequestTable))
                assert approval.approval_id == proposal["control_plane_approval_id"]
                assert (approval.status, approval.resolved_by) == ("rejected", _PJM_REVIEWER)

            decompose.assert_not_awaited()
            check_task.assert_not_awaited()
            assert delivery.creates == []

            retry_url = f"{_PJM_REVIEW_URL}/retry"
            queue_length = await bus.get_queue_length(handoff.event_type)
            outbox_ids = select(PJMEventOutbox.event_id)
            async with sessions() as session:
                original_outbox_ids = set(await session.scalars(outbox_ids))
            for description in (False, "Synthetic work package scope. " * 128):
                with monkeypatch.context() as invalid:
                    invalid.setitem(delivery.packages[902]["description"], "raw", description)
                    refused = await pm.post(retry_url)
                assert refused.status_code == 400, refused.text
                assert await bus.get_queue_length(handoff.event_type) == queue_length
                current = await _assert_no_legacy_dev(sessions, bus)
                for field in DecompositionRecord.__table__.columns.keys():
                    assert getattr(current, field) == getattr(before, field), field
                async with sessions() as session:
                    assert set(await session.scalars(outbox_ids)) == original_outbox_ids

            planner = decompose if wp_type == "Feature" else check_task
            requeued = await _retry_with_competing_sync(
                sessions, bus, pjm, pm, planner, handoff, before, queue_length,
            )
            assert requeued.event_id != fresh.event_id
            new_proposal = await _pjm_proposal(pm, _PJM_REVIEW_URL)
            assert new_proposal["proposal_id"] != proposal["proposal_id"]
            pending = await _assert_no_legacy_dev(sessions, bus)
            assert pending.status == "pending"
            assert pending.assignee_id == before.assignee_id == handoff.payload["assignee_id"]
            expected_context = {}
            if wp_type == "Feature":
                expected_context = {
                    field: handoff.payload[field]
                    for field in ("company_id", "requirement_id", "requirement_hash", "goal_id", "work_item_id")
                }
                expected_context.update(
                    handoff_event_id=requeued.event_id, trace_id=handoff.metadata.trace_id,
                )
            assert pending.decompose_result.get("delivery_context", {}) == expected_context
            assert "retry_event_id" not in pending.decompose_result

            assert await pjm.handle_event(requeued) == []
            planner.assert_awaited_once()
            after = await _assert_no_legacy_dev(sessions, bus)
            assert (after.id, after.status, after.assignee_id, after.decompose_result) == (
                pending.id, pending.status, pending.assignee_id, pending.decompose_result,
            )
            async with sessions() as session:
                approvals = await session.scalars(select(ApprovalRequestTable))
                assert {row.approval_id: row.status for row in approvals} == {
                    approval.approval_id: "rejected",
                    new_proposal["control_plane_approval_id"]: "pending",
                }
            assert await bus.get_queue_length(EventTypes.PM_DECOMPOSITION_FAILED) == 0
            assert delivery.creates == []


@pytest.mark.parametrize(("provider_type", "outcome"), [
    pytest.param("Feature", "decompose-error", id="feature-decompose-error"),
    pytest.param("Task", "decompose-error", id="task-decompose-error"),
    pytest.param("Task", "detailed", id="task-already-detailed"),
    pytest.param("Feature", "database-error", id="replacement-database-error"),
    pytest.param("Story", "database-error", id="renamed-type-replacement-database-error"),
    pytest.param("Task", "database-error", id="task-replacement-database-error"),
])
async def test_postgres_pjm_manual_retry_preserves_rejection(monkeypatch, provider_type, outcome):
    provider = FastAPI()
    delivery = _legacy_delivery(provider, provider_type)
    wp_type = "Task" if provider_type == "Task" else "Feature"
    check_task = _task_refinement_check()
    async with (
        _database(single_connection=True) as (sessions, _),
        _delivery_bus() as bus,
        _listen(provider) as endpoint,
        _legacy_pjm(monkeypatch, sessions, bus, endpoint, check_task=check_task) as (pjm, decompose),
        _pjm_http(monkeypatch, pjm) as pm,
    ):
        handoff, proposal, before = await _reject_legacy_proposal(sessions, bus, pjm, pm, wp_type)
        assert "retry_event_id" not in before.decompose_result

        retry_url = f"{_PJM_REVIEW_URL}/retry"
        retried = await pm.post(retry_url)
        assert retried.status_code == 200 and retried.json()["status"] == "retrying", retried.text
        requeued = await _next_delivery_event(bus, handoff.event_type, pjm.agent_id)
        assert requeued.source_agent == pjm.agent_id
        assert requeued.event_id != handoff.event_id
        planner = decompose if wp_type == "Feature" else check_task
        planner.reset_mock()

        expected_result = before.decompose_result
        if outcome == "database-error":
            async with sessions.begin() as session:
                await session.execute(text(
                    "ALTER TABLE pjm_agent_decomposition_records "
                    "ADD CONSTRAINT synthetic_retry_replacement CHECK (status <> 'pending')"
                ))
            with pytest.raises(RetryableEventError):
                await pjm.handle_event(requeued)
            expected_result = {
                **expected_result, "retry_event_id": requeued.event_id, "retry_scope": _retry_scope(pjm),
            }
        else:
            with monkeypatch.context() as planning:
                if outcome == "decompose-error":
                    planning.setattr(planner, "side_effect", DecomposeError("Synthetic planning failure"))
                else:
                    planning.setattr(planner, "return_value", TaskCheckResult(
                        detailed=True, reason="The task is ready for implementation.",
                    ))
                emitted = await pjm.handle_event(requeued)
            assert all(
                event.event_type != EventTypes.PM_TASKS_READY_FOR_DEV
                and event.payload.get("status") != "pending"
                for event in emitted
            )
            planner.assert_awaited_once()
        retained = await _assert_no_legacy_dev(sessions, bus)
        retained_result = dict(retained.decompose_result)
        if outcome == "database-error":
            retained_result.pop("retry_proposal", None)
        assert retained_result == expected_result
        for field in DecompositionRecord.__table__.columns.keys():
            if field not in {"decompose_result", "updated_at"}:
                assert getattr(retained, field) == getattr(before, field), field
        assert delivery.creates == []

        prior_pending_id = None
        if outcome == "database-error":
            review = await pm.get(_PJM_REVIEW_URL)
            assert review.status_code == 200 and review.json()["status"] == "rejected", review.text
            assert {
                key: value for key, value in review.json()["decompose_result"].items()
                if key != "retry_event_id"
            } == before.decompose_result
            async with sessions.begin() as session:
                pending_ids = await session.scalars(select(ApprovalRequestTable.approval_id).where(
                    ApprovalRequestTable.status == "pending",
                ))
                prior_pending_id = pending_ids.one_or_none()
                await session.execute(text(
                    "ALTER TABLE pjm_agent_decomposition_records "
                    "DROP CONSTRAINT synthetic_retry_replacement"
                ))
            assert await bus.publish(requeued)
            resumed = await _next_delivery_event(bus, handoff.event_type, pjm.agent_id)
            assert resumed == requeued
        else:
            assert await bus.publish(requeued)
            replay = await _next_delivery_event(bus, handoff.event_type, pjm.agent_id)
            assert replay == requeued
            assert await pjm.handle_event(replay) == []
            planner.assert_awaited_once()
            if wp_type == "Feature" and outcome == "decompose-error":
                pjm._decomposition_orchestrator._push.send_decompose_failure.assert_awaited_once_with(
                    wp_id=902,
                    subject="",
                    error_message=(
                        "Decomposition could not generate a plan. Check the decomposition service."
                    ),
                )
            unchanged = await _assert_no_legacy_dev(sessions, bus)
            for field in DecompositionRecord.__table__.columns.keys():
                assert getattr(unchanged, field) == getattr(retained, field), field
            async with sessions() as session:
                (approval,) = await session.scalars(select(ApprovalRequestTable))
            assert approval.approval_id == proposal["control_plane_approval_id"]
            assert (approval.status, approval.resolved_by) == ("rejected", _PJM_REVIEWER)
            assert delivery.creates == []

            retried = await pm.post(retry_url)
            assert retried.status_code == 200 and retried.json()["status"] == "retrying", retried.text
            resumed = await _next_delivery_event(bus, handoff.event_type, pjm.agent_id)
            assert resumed.event_id not in {handoff.event_id, requeued.event_id}

        emitted = await pjm.handle_event(resumed)
        assert all(event.event_type != EventTypes.PM_TASKS_READY_FOR_DEV for event in emitted)
        if outcome != "database-error":
            assert planner.await_count == 2
        fresh = await _pjm_proposal(pm, _PJM_REVIEW_URL)
        assert fresh["proposal_id"] != proposal["proposal_id"]
        pending = await _assert_no_legacy_dev(sessions, bus)
        assert pending.status == "pending"
        assert pending.decompose_result.keys().isdisjoint({"retry_event_id", "retry_proposal", "retry_scope"})
        approval_id = pending.decompose_result["control_plane_approval_id"]
        assert approval_id != proposal["control_plane_approval_id"]
        assert fresh["control_plane_approval_id"] == approval_id
        async with sessions() as session:
            approvals = await session.scalars(select(ApprovalRequestTable))
            assert {
                row.approval_id: (row.status, row.resolved_by, row.affected_resources)
                for row in approvals
            } == {
                proposal["control_plane_approval_id"]: (
                    "rejected", _PJM_REVIEWER, proposal["proposal_resources"],
                ),
                approval_id: ("pending", None, pending.decompose_result["proposal_resources"]),
            }
        if prior_pending_id is not None:
            assert approval_id == prior_pending_id
            planner.assert_awaited_once()
        assert delivery.creates == []


@pytest.mark.parametrize("wp_type", ["Feature", "Task"])
async def test_postgres_delayed_sync_during_reserved_retry_commit(monkeypatch, wp_type):
    provider = FastAPI()
    delivery = _legacy_delivery(provider, wp_type)
    check_task = _task_refinement_check()
    async with (
        _database() as (sessions, _),
        _delivery_bus() as bus,
        _listen(provider) as endpoint,
        _legacy_pjm(monkeypatch, sessions, bus, endpoint, check_task=check_task) as (pjm, decompose),
        _pjm_http(monkeypatch, pjm) as pm,
    ):
        handoff, rejected, before = await _reject_legacy_proposal(sessions, bus, pjm, pm, wp_type)
        retry = await pm.post(f"{_PJM_REVIEW_URL}/retry")
        assert retry.status_code == 200 and retry.json()["status"] == "retrying", retry.text
        requeued = await _next_delivery_event(bus, handoff.event_type, pjm.agent_id)
        assert requeued.source_agent == pjm.agent_id
        delayed = _earlier_sync(handoff)
        planner = decompose if wp_type == "Feature" else check_task
        planner.reset_mock()

        commit = _SqlAlchemyPJMDecompositionTransaction.commit
        paused = asyncio.get_running_loop().create_future()
        release = asyncio.Event()

        async def pause_replacement_commit(tx):
            if not paused.done():
                pending = await tx._session.scalar(select(DecompositionRecord).where(
                    DecompositionRecord.wp_id == handoff.payload["wp_id"],
                ))
                if pending.status == "rejected" and "retry_proposal" in pending.decompose_result:
                    return await commit(tx)
                assert pending.status == "pending"
                assert pending.decompose_result["proposal_id"] != rejected["proposal_id"]
                paused.set_result(await tx._session.scalar(text("SELECT pg_backend_pid()")))
                await release.wait()
            await commit(tx)

        monkeypatch.setattr(_SqlAlchemyPJMDecompositionTransaction, "commit", pause_replacement_commit)
        async with asyncio.timeout(30), asyncio.TaskGroup() as handlers:
            replacing = handlers.create_task(pjm.handle_event(requeued))
            try:
                locker_pid = await paused
                stale = handlers.create_task(pjm.handle_event(delayed))
                async with sessions() as observer:
                    while not stale.done():
                        blocked = await observer.scalar(text(
                            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                            "WHERE :locker_pid = ANY(pg_blocking_pids(pid)) "
                            "AND query ILIKE '%pjm_agent_decomposition_records%FOR UPDATE%')"
                        ), {"locker_pid": locker_pid})
                        if blocked:
                            break
                        await observer.rollback()
                        await asyncio.sleep(0.01)
            finally:
                release.set()

        planner.assert_awaited_once()
        assert stale.result() == []
        (completed,) = replacing.result()
        assert completed.event_type == EventTypes.PM_DECOMPOSE_COMPLETED
        assert completed.payload["status"] == "pending"
        pending = await _assert_no_legacy_dev(sessions, bus)
        assert pending.status == "pending"
        assert pending.assignee_id == before.assignee_id == handoff.payload["assignee_id"]
        assert "retry_event_id" not in pending.decompose_result
        async with sessions() as session:
            approvals = await session.scalars(select(ApprovalRequestTable))
            assert {row.approval_id: row.status for row in approvals} == {
                rejected["control_plane_approval_id"]: "rejected",
                pending.decompose_result["control_plane_approval_id"]: "pending",
            }
        assert await bus.get_queue_length(EventTypes.PM_DECOMPOSITION_FAILED) == 0
        assert delivery.creates == []


@pytest.mark.parametrize("wp_type", ["Feature", "Task"])
@pytest.mark.parametrize("lost_receipt", [False, True], ids=["no-draft", "lost-approval-reply"])
@pytest.mark.parametrize(
    ("subject", "reason", "trace_id"),
    [(" \t\n ", None, "trace"), ("  Supply estimate  ", "Supply estimate", "trace \u00a0")],
    ids=["blank", "padded"],
)
async def test_postgres_pjm_recovers_published_retry_reservation(
    monkeypatch, wp_type, lost_receipt, subject, reason, trace_id
):
    from agents.pjm_agent.core.decomposition_recovery_workflow import requeue_reserved_retry

    provider = FastAPI()
    provider_reads = AsyncMock()
    delivery = _legacy_delivery(provider, wp_type, check_session=provider_reads)
    check_task = _task_refinement_check()
    retry_url = f"{_PJM_REVIEW_URL}/retry"
    async with (
        _database() as (sessions, _),
        _delivery_bus() as bus,
        _listen(provider) as endpoint,
    ):
        async with (
            _legacy_pjm(monkeypatch, sessions, bus, endpoint, check_task=check_task) as (pjm, decompose),
            _pjm_http(monkeypatch, pjm) as pm,
        ):
            handoff, proposal, before = await _reject_legacy_proposal(sessions, bus, pjm, pm, wp_type, trace_id=trace_id)
            wp_id = WorkPackageId(handoff.payload["wp_id"])
            delivery.packages[wp_id]["subject"] = subject
            retried = await pm.post(retry_url)
            assert retried.status_code == 200 and retried.json()["status"] == "retrying", retried.text
            original = await _next_delivery_event(bus, handoff.event_type, pjm.agent_id)
            assert original.payload["subject"] == subject
            assert original.metadata.trace_id == handoff.metadata.trace_id == trace_id
            assert original.source_agent == pjm.agent_id and original.event_id != handoff.event_id
            queue_length = await bus.get_queue_length(handoff.event_type)

            async def retry_rows():
                query = select(PJMEventOutbox.__table__).where(PJMEventOutbox.event_type == handoff.event_type)
                async with sessions() as session:
                    return {row["event_id"]: row for row in (await session.execute(query)).mappings()}

            (published,) = (await retry_rows()).values()
            assert published["event_id"] == original.event_id and published["status"] == "published"
            provider_reads.reset_mock()
            assert (await pm.post(retry_url)).status_code == 400
            expected_reserved = {
                **before.decompose_result, "retry_event_id": original.event_id, "retry_scope": _retry_scope(pjm),
            }
            if lost_receipt:
                planner = decompose if wp_type == "Feature" else check_task
                planner.reset_mock()
                request_approval = ApprovalGateService.request_approval_once

                async def lose_receipt(gate, request):
                    await request_approval(gate, request)
                    raise RetryableEventError("Synthetic lost approval reply")

                with monkeypatch.context() as fault, pytest.raises(
                    RetryableEventError, match="Synthetic lost approval reply",
                ):
                    fault.setattr(ApprovalGateService, "request_approval_once", lose_receipt)
                    await pjm.handle_event(original)
                planner.assert_awaited_once()
                review = await pm.get(_PJM_REVIEW_URL)
                assert review.status_code == 200 and review.json()["status"] == "rejected", review.text
                assert review.json()["decompose_result"] == {
                    **before.decompose_result, "retry_event_id": original.event_id,
                }
                draft = (await _assert_no_legacy_dev(sessions, bus)).decompose_result["retry_proposal"]
                expected_reserved["retry_proposal"] = draft
                if wp_type == "Feature":
                    assert draft["plan"]["delivery_context"] == {
                        **proposal["delivery_context"], "handoff_event_id": original.event_id,
                    }
                async with sessions() as session:
                    (prior_approval,) = await session.scalars(select(ApprovalRequestTable).where(
                        ApprovalRequestTable.status == "pending",
                    ))
                assert prior_approval.approval_id == draft["approval"]["approval_id"]
                assert prior_approval.affected_resources == draft["plan"]["proposal_resources"]

            async def recover(expected_event_id, company_id=_PJM_COMPANY):
                return await requeue_reserved_retry(
                    pjm._decomposition_store, wp_id=wp_id, expected_event_id=expected_event_id, company_id=company_id,
                    write_target=_retry_scope(pjm)["write_target"], requires_approval=True,
                    validate_retry_payload=InputValidator(
                        max_payload_bytes=settings.max_payload_size_bytes,
                    ).validate,
                )

            assert await recover(handoff.event_id) is None
            if wp_type == "Feature":
                assert await recover(original.event_id, "cmp_other") is None

            async with sessions.begin() as session:
                await session.execute(text(
                    "ALTER TABLE pjm_agent_event_outbox ADD CONSTRAINT refuse_pending CHECK (status <> 'pending')"
                ))
            with pytest.raises(DBAPIError):
                await recover(original.event_id)
            async with sessions.begin() as session:
                await session.execute(text("ALTER TABLE pjm_agent_event_outbox DROP CONSTRAINT refuse_pending"))
            reserved = await _assert_no_legacy_dev(sessions, bus)
            assert reserved.decompose_result == expected_reserved
            assert await retry_rows() == {original.event_id: published}

            outcomes = await asyncio.gather(recover(original.event_id), recover(original.event_id))
            assert outcomes.count(None) == 1
            (replacement_id,) = [outcome for outcome in outcomes if outcome is not None]
            assert isinstance(replacement_id, str) and replacement_id not in {handoff.event_id, original.event_id}
            assert await recover(replacement_id) is None
            assert (await pm.post(retry_url)).status_code == 400

            rows = await retry_rows()
            assert set(rows) == {original.event_id, replacement_id}
            assert rows[original.event_id] == published
            replacement = rows[replacement_id]
            assert replacement["status"] == "pending" and replacement["published_at"] is None
            assert replacement["payload"] == published["payload"] == original.payload
            assert await bus.get_queue_length(handoff.event_type) == queue_length

        check_task.reset_mock()
        async with (
            _legacy_pjm(monkeypatch, sessions, bus, endpoint, check_task=check_task) as (restarted, decompose),
            _pjm_http(monkeypatch, restarted) as pm,
        ):
            planner = decompose if wp_type == "Feature" else check_task
            assert await restarted.handle_event(original) == []
            planner.assert_not_awaited()
            retained = await _assert_no_legacy_dev(sessions, bus)
            assert (retained.id, retained.status, retained.approved_by) == (before.id, "rejected", _PJM_REVIEWER)
            assert retained.decompose_result == {**expected_reserved, "retry_event_id": replacement_id}
            for field in set(DecompositionRecord.__table__.columns.keys()) - {"decompose_result", "updated_at"}:
                assert getattr(retained, field) == getattr(reserved, field), field

            assert await restarted.publish_pending_pjm_events() == {"total": 1, "published": 1, "failed": 0}
            received = await _next_delivery_event(bus, original.event_type, restarted.agent_id)
            assert (received.event_id, received.payload, received.metadata) == (
                replacement_id, original.payload, original.metadata,
            )
            emitted = await restarted.handle_event(received)
            assert [event.event_type for event in emitted] == [EventTypes.PM_DECOMPOSE_COMPLETED]
            assert await restarted.handle_event(received) == []
            fresh = await _pjm_proposal(pm, _PJM_REVIEW_URL)
            assert fresh["proposal_id"] != proposal["proposal_id"]
            if lost_receipt:
                decompose.assert_not_awaited()
                check_task.assert_not_awaited()
                assert fresh == {
                    **draft["plan"], "control_plane_approval_id": prior_approval.approval_id,
                    "approval_requested_at": prior_approval.created_at.isoformat(),
                }
            else:
                planner.assert_awaited_once()
            pending = await _assert_no_legacy_dev(sessions, bus)
            assert pending.decompose_result == fresh
            assert pending.decompose_result.keys().isdisjoint({"retry_event_id", "retry_proposal", "retry_scope"})
            assert await requeue_reserved_retry(
                restarted._decomposition_store, wp_id=wp_id, expected_event_id=replacement_id,
                **_retry_scope(restarted),
                validate_retry_payload=InputValidator(
                    max_payload_bytes=settings.max_payload_size_bytes,
                ).validate,
            ) is None
            async with sessions() as session:
                pending_row = await session.get(ApprovalRequestTable, fresh["control_plane_approval_id"])
                assert pending_row is not None
                assert pending_row.reason == (reason or f"Review the decomposition for OP WP#{wp_id}.")
                assert pending_row.trace_id == "trace"
                approvals = await session.scalars(select(ApprovalRequestTable))
                assert {row.approval_id: (row.status, row.resolved_by, row.affected_resources) for row in approvals} == {
                    proposal["control_plane_approval_id"]: ("rejected", _PJM_REVIEWER, proposal["proposal_resources"]),
                    fresh["control_plane_approval_id"]: ("pending", None, fresh["proposal_resources"]),
                }
            rows = await retry_rows()
            assert set(rows) == {original.event_id, replacement_id}
            assert rows[original.event_id] == published
            assert rows[replacement_id]["status"] == "published"
            rejected = await pm.post(f"{_PJM_REVIEW_URL}/reject", json={
                "operator": _PJM_REVIEWER, "proposal_id": fresh["proposal_id"],
            })
            assert rejected.status_code == 200 and rejected.json()["success"] is True, rejected.text
            assert (await _assert_no_legacy_dev(sessions, bus)).status == "rejected"
            provider_reads.assert_not_awaited()
            assert delivery.creates == []


@pytest.mark.parametrize("entrypoint", ["worker", "requeue"])
@pytest.mark.parametrize("drift", ["company", "target"])
async def test_postgres_pre_planning_retry_refuses_drift(monkeypatch, entrypoint, drift):
    from agents.pjm_agent.app.requeue_retry import _requeue
    from agents.pjm_agent.db import database as pjm_database

    provider = FastAPI()
    delivery = _legacy_delivery(provider, "Task")
    check_task = _task_refinement_check()

    async def retry_rows():
        query = select(PJMEventOutbox.__table__).where(
            PJMEventOutbox.event_type == EventTypes.SYNC_TASK_NEEDS_DECOMPOSE,
        )
        async with sessions() as session:
            return (await session.execute(query)).mappings().all()

    async with (
        _database() as (sessions, _),
        _delivery_bus() as bus,
        _listen(provider) as endpoint,
        _listen(provider) as other_endpoint,
    ):
        async with (
            _legacy_pjm(monkeypatch, sessions, bus, endpoint, check_task=check_task) as (pjm, _),
            _pjm_http(monkeypatch, pjm) as pm,
        ):
            with monkeypatch.context() as planning:
                planning.setattr(check_task, "side_effect", DecomposeError("Synthetic planning failure"))
                handoff = await _legacy_handoff(sessions, bus, pjm, wp_type="Task")
            assert handoff.source_agent == "sync-module" and "company_id" not in handoff.payload
            failed = await _assert_no_legacy_dev(sessions, bus)
            assert failed.status == FAILED and failed.assignee_id == handoff.payload["assignee_id"]
            assert failed.decompose_result.keys().isdisjoint({
                "delivery_context", "proposal_id", "proposal_scope", "retry_event_id", "retry_proposal",
            })

            retried = await pm.post(f"{_PJM_REVIEW_URL}/retry")
            assert retried.status_code == 200 and retried.json()["status"] == "retrying", retried.text
            retry = await _next_delivery_event(bus, handoff.event_type, pjm.agent_id)
            assert retry.source_agent == pjm.agent_id and retry.event_id != handoff.event_id
            assert retry.payload["assignee_id"] == failed.assignee_id
            (published,) = await retry_rows()
            assert published["event_id"] == retry.event_id and published["status"] == "published"
            reserved = await _assert_no_legacy_dev(sessions, bus)
            assert reserved.decompose_result["retry_event_id"] == retry.event_id

        company_id = _PJM_COMPANY
        if drift == "company":
            company_id = "cmp_retry_other"
            async with sessions.begin() as session:
                await ControlPlaneStores(session).companies.create_company(
                    CompanyContext(company_id=company_id, name="Synthetic other company"),
                )
        drifted_endpoint = other_endpoint if drift == "target" else endpoint

        check_task.reset_mock()
        async with _legacy_pjm(
            monkeypatch, sessions, bus, drifted_endpoint, check_task=check_task, company_id=company_id,
        ) as (restarted, _):
            if entrypoint == "worker":
                try:
                    emitted = await restarted.handle_event(retry)
                except RetryableEventError:
                    emitted = []
                check_task.assert_not_awaited()
                assert emitted == []
            else:
                with monkeypatch.context() as cli:
                    cli.setattr(pjm_database, "db_manager", restarted._db_manager)
                    cli.setattr(settings, "openproject_url", drifted_endpoint)
                    cli.setattr(settings, "control_plane_enabled", True)
                    assert await _requeue(WorkPackageId(failed.wp_id), retry.event_id) is None

        retained = await _assert_no_legacy_dev(sessions, bus)
        for field in DecompositionRecord.__table__.columns.keys():
            assert getattr(retained, field) == getattr(reserved, field), field
        assert await retry_rows() == [published]
        async with sessions() as session:
            assert await session.scalar(select(ApprovalRequestTable)) is None
        assert published["payload"] == retry.payload
        assert published["payload"]["company_id"] == _PJM_COMPANY

        async with _legacy_pjm(monkeypatch, sessions, bus, endpoint, check_task=check_task) as (matching, _):
            emitted = await matching.handle_event(retry)
            assert [event.event_type for event in emitted] == [EventTypes.PM_DECOMPOSE_COMPLETED]
            check_task.assert_awaited_once()
        recovered = await _assert_no_legacy_dev(sessions, bus)
        assert recovered.status == "pending" and recovered.wp_id == failed.wp_id
        assert recovered.assignee_id == failed.assignee_id
        assert recovered.decompose_result.keys().isdisjoint({"retry_event_id", "retry_proposal", "retry_scope"})
        async with sessions() as session:
            (approval,) = await session.scalars(select(ApprovalRequestTable))
            assert (approval.company_id, approval.status) == (_PJM_COMPANY, "pending")
        assert delivery.creates == []


@pytest.mark.parametrize("fault", [
    "post-503-accepted",
    "post-503-absent",
    "receipt-rollback",
    "outbox-rollback",
    "final-commit-ack-lost",
    "unavailable-type",
])
async def test_postgres_legacy_pjm_openproject_recovery(monkeypatch, fault):
    provider = FastAPI()
    async with _database(single_connection=True) as (sessions, _), _delivery_bus() as bus:
        async def check_session():
            # A provider request must not hold the only PJM connection.
            async with sessions() as session:
                assert await session.scalar(text("SELECT 1")) == 1

        async def check_marker(body):
            async with sessions() as session:
                (record,) = await session.scalars(select(DecompositionRecord))
                assert record.status == "writing"
                assert record.decompose_result["openproject_write"]["pending_marker"] == (
                    body["description"]["raw"]
                )

        uncertain = fault.removeprefix("post-503-") if fault.startswith("post-503-") else None
        delivery = _OpenProjectDelivery(
            provider,
            _PJM_PARENT,
            uncertain_create=uncertain,
            check_session=check_session,
            before_create=check_marker,
        )
        if fault == "unavailable-type":
            delivery.type_ids.remove(267)
        receipt_constraint = (
            "ALTER TABLE pjm_agent_decomposition_records "
            "ADD CONSTRAINT synthetic_receipt_rollback CHECK ("
            "jsonb_array_length(decompose_result->'openproject_write'->'confirmed_ids') <> 2)"
        )
        outbox_constraint = (
            "ALTER TABLE pjm_agent_event_outbox ADD CONSTRAINT synthetic_dev_rollback "
            "CHECK (event_type <> 'pm.tasks-ready-for-dev')"
        )
        if fault in {"receipt-rollback", "outbox-rollback"}:
            async with sessions.begin() as session:
                await session.execute(text(
                    receipt_constraint if fault == "receipt-rollback" else outbox_constraint,
                ))

        lost_ack = False
        if fault == "final-commit-ack-lost":
            real_commit = AsyncSession.commit

            async def fail_after_commit(session):
                nonlocal lost_ack
                loses_ack = not lost_ack and session.bind is sessions.kw["bind"] and (
                    await session.scalar(select(PJMEventOutbox.event_id).where(
                        PJMEventOutbox.event_type == EventTypes.PM_TASKS_READY_FOR_DEV,
                    ))
                ) is not None
                await real_commit(session)
                if loses_ack:
                    lost_ack = True
                    raise ConnectionError("Synthetic lost final commit acknowledgement")

            monkeypatch.setattr(AsyncSession, "commit", fail_after_commit)

        async with _listen(provider) as endpoint:
            async with (
                _legacy_pjm(monkeypatch, sessions, bus, endpoint) as (pjm, decompose),
                _pjm_http(monkeypatch, pjm) as pm,
            ):
                handoff = await _legacy_handoff(sessions, bus, pjm)
                proposal = await _pjm_proposal(pm, _PJM_REVIEW_URL)
                command = {"operator": _PJM_REVIEWER, "proposal_id": proposal["proposal_id"]}
                approved = await pm.post(f"{_PJM_REVIEW_URL}/approve", json=command)
                assert approved.status_code == 200, approved.text
                assert approved.json()["success"] is (fault == "final-commit-ack-lost"), approved.text
                decompose.assert_awaited_once()

            if fault == "final-commit-ack-lost":
                assert lost_ack
                async with sessions() as session:
                    (record,) = await session.scalars(select(DecompositionRecord))
                    (outbox,) = await session.scalars(select(PJMEventOutbox).where(
                        PJMEventOutbox.event_type == EventTypes.PM_TASKS_READY_FOR_DEV,
                    ))
                    assert record.status == "approved"
                    assert record.decompose_result["openproject_write"]["dev_event_id"] == outbox.event_id
                    assert outbox.status == "pending"
                    assert await bus.get_queue_length(EventTypes.PM_TASKS_READY_FOR_DEV) == 0
            else:
                record = await _assert_no_legacy_dev(sessions, bus)
                assert record.status == (
                    "write_failed" if uncertain or fault == "unavailable-type" else "writing"
                )
                journal = record.decompose_result["openproject_write"]
                if fault == "unavailable-type":
                    assert delivery.creates == [] and journal["confirmed_ids"] == []
                    assert journal["pending_marker"] is None
                    delivery.type_ids.append(267)
                elif fault == "outbox-rollback":
                    assert journal["confirmed_ids"] == [7712, 8814, 8832]
                    assert journal["pending_marker"] is None
                    assert journal["dev_event_id"] is None
                else:
                    assert len(delivery.creates) == 2
                    assert journal["confirmed_ids"] == [7712]
                    assert journal["pending_marker"] == delivery.creates[1]["description"]["raw"]

            if fault in {"receipt-rollback", "outbox-rollback"}:
                async with sessions.begin() as session:
                    if fault == "receipt-rollback":
                        await session.execute(text(
                            "ALTER TABLE pjm_agent_decomposition_records "
                            "DROP CONSTRAINT synthetic_receipt_rollback",
                        ))
                    else:
                        await session.execute(text(
                            "ALTER TABLE pjm_agent_event_outbox DROP CONSTRAINT synthetic_dev_rollback",
                        ))

            async with (
                _legacy_pjm(monkeypatch, sessions, bus, endpoint) as (restarted, regenerated),
                _pjm_http(monkeypatch, restarted) as pm,
            ):
                assert await restarted.handle_event(handoff) == []
                assert (await pm.get(_PJM_REVIEW_URL)).json()["decompose_result"] == record.decompose_result
                retry_url = f"{_PJM_REVIEW_URL}/retry"
                if fault == "post-503-absent":
                    for _ in range(2):
                        blocked = await pm.post(retry_url)
                        assert blocked.status_code == 200 and blocked.json()["success"] is False
                    saved = await _assert_no_legacy_dev(sessions, bus)
                    assert saved.decompose_result == record.decompose_result
                    assert len(delivery.creates) == 2
                    assert await bus.get_queue_length(handoff.event_type) == 1
                    regenerated.assert_not_awaited()
                    return

                if fault == "post-503-accepted":
                    receipt = delivery.packages[8814]
                    # Require an exact, unique match, including its project and ancestry.
                    delivery.packages[9201] = {**receipt, "id": 9201}
                    ambiguous = await pm.post(retry_url)
                    assert ambiguous.status_code == 200 and ambiguous.json()["success"] is False
                    await _assert_no_legacy_dev(sessions, bus)
                    del delivery.packages[9201]
                    delivery.packages[8814] = {
                        **receipt,
                        "_links": {**receipt["_links"], "parent": {"href": "/api/v3/work_packages/902"}},
                    }
                    foreign = await pm.post(retry_url)
                    assert foreign.status_code == 200 and foreign.json()["success"] is False
                    await _assert_no_legacy_dev(sessions, bus)
                    assert len(delivery.creates) == 2
                    delivery.packages[8814] = receipt
                    story = delivery.packages[7712]
                    assert story["_links"]["assignee"]["href"] == "/api/v3/users/28"
                    for href in ("/api/v3/users/67", None):
                        delivery.packages[7712] = {
                            **story,
                            "_links": {**story["_links"], "assignee": {"href": href}},
                        }
                        blocked = await pm.post(retry_url)
                        assert blocked.status_code == 200 and blocked.json()["success"] is False
                        saved = await _assert_no_legacy_dev(sessions, bus)
                        assert saved.decompose_result["openproject_write"] == journal
                        assert len(delivery.creates) == 2
                    delivery.packages[7712] = story
                    for wp_id in range(1000, 1100):
                        delivery.packages[wp_id] = {
                            **_PJM_PARENT, "id": wp_id, "description": {"raw": None},
                        }

                if fault == "final-commit-ack-lost":
                    await restarted.publish_pending_pjm_events()
                else:
                    outcomes = await asyncio.gather(*(pm.post(retry_url) for _ in range(2)))
                    assert all(response.status_code in {200, 400} for response in outcomes), [
                        response.text for response in outcomes
                    ]
                    assert any(
                        response.status_code == 200 and response.json()["success"] is True
                        for response in outcomes
                    ), [response.text for response in outcomes]
                regenerated.assert_not_awaited()

        assert [body["subject"] for body in delivery.creates] == [
            "Deliver the feature", "Implement the feature", "Verify the feature",
        ]
        assert [body["_links"]["parent"]["href"] for body in delivery.creates] == [
            "/api/v3/work_packages/902", "/api/v3/work_packages/7712", "/api/v3/work_packages/7712",
        ]
        if fault == "post-503-accepted":
            assert 2 in delivery.reconciliation_pages
        assert await bus.get_queue_length(handoff.event_type) == 1
        await _assert_legacy_dev(
            sessions, bus, handoff, confirmed_ids=[7712, 8814, 8832], task_ids=[8814, 8832],
            operator=_PJM_REVIEWER,
        )


async def test_postgres_pjm_retry_preserves_sender_before_first_create(monkeypatch):
    provider = FastAPI()
    delivery = _OpenProjectDelivery(provider, _PJM_PARENT)
    marker_saved = asyncio.Event()
    release_sender = asyncio.Event()
    transaction = SqlAlchemyPJMDecompositionStore.transaction
    async with (
        _database(single_connection=True) as (sessions, _),
        _delivery_bus() as bus,
        _listen(provider) as endpoint,
        _legacy_pjm(monkeypatch, sessions, bus, endpoint) as (pjm, decompose),
        _pjm_http(monkeypatch, pjm) as pm,
    ):
        @asynccontextmanager
        async def pause_after_marker(store):
            async with transaction(store) as active:
                yield active
            if marker_saved.is_set():
                return
            async with sessions() as session:
                result = await session.scalar(select(DecompositionRecord.decompose_result))
            if result.get("openproject_write", {}).get("pending_marker"):
                marker_saved.set()
                await asyncio.wait_for(release_sender.wait(), 25)

        handoff = await _legacy_handoff(sessions, bus, pjm)
        proposal = await _pjm_proposal(pm, _PJM_REVIEW_URL)
        command = {"operator": _PJM_REVIEWER, "proposal_id": proposal["proposal_id"]}
        completion_type = EventTypes.PM_DECOMPOSE_COMPLETED
        completions_before_retry = await bus.get_queue_length(completion_type)
        monkeypatch.setattr(SqlAlchemyPJMDecompositionStore, "transaction", pause_after_marker)
        async with asyncio.TaskGroup() as requests:
            in_flight = requests.create_task(pm.post(f"{_PJM_REVIEW_URL}/approve", json=command))
            try:
                await asyncio.wait_for(marker_saved.wait(), 10)
                retry = await pm.post(f"{_PJM_REVIEW_URL}/retry")
                record = await _assert_no_legacy_dev(sessions, bus)
                creates_during_retry = list(delivery.creates)
                completions_during_retry = await bus.get_queue_length(completion_type)
            finally:
                release_sender.set()

        assert retry.status_code == 200 and retry.json()["success"] is False, retry.text
        approved = in_flight.result()
        assert approved.status_code == 200 and approved.json()["success"] is True, approved.text
        assert record.status == "writing"
        journal = record.decompose_result["openproject_write"]
        assert journal["confirmed_ids"] == []
        assert journal["pending_marker"] == delivery.creates[0]["description"]["raw"]
        assert creates_during_retry == []
        assert completions_during_retry == completions_before_retry
        assert [body["subject"] for body in delivery.creates] == [
            "Deliver the feature", "Implement the feature", "Verify the feature",
        ]
        decompose.assert_awaited_once()
        await _assert_legacy_dev(
            sessions, bus, handoff, confirmed_ids=[7712, 8814, 8832], task_ids=[8814, 8832],
            operator=_PJM_REVIEWER,
        )


async def test_legacy_pjm_untagged_write_failure_requires_reconciliation(monkeypatch):
    provider = FastAPI()
    delivery = _OpenProjectDelivery(provider, _PJM_PARENT)
    async with (
        _database() as (sessions, _),
        _delivery_bus() as bus,
        _listen(provider) as endpoint,
        _legacy_pjm(monkeypatch, sessions, bus, endpoint) as (pjm, decompose),
        _pjm_http(monkeypatch, pjm) as pm,
    ):
        original = {"summary": "Unjournaled partial write", "subtasks": []}
        async with sessions.begin() as session:
            session.add(DecompositionRecord(
                wp_id=902, project_id=71, status=WRITE_FAILED, decompose_result=original,
            ))
        retry = await pm.post(f"{_PJM_REVIEW_URL}/retry")
        assert retry.status_code == 400, retry.text
        assert retry.headers["X-Error-Code"] == "pm.decomposition_retry_failed"
        assert (await pm.post(
            f"{_PJM_REVIEW_URL}/reject", json={"operator": _PJM_REVIEWER},
        )).status_code == 400
        record = await _assert_no_legacy_dev(sessions, bus)
        assert record.status == WRITE_FAILED and record.decompose_result == original
        assert await bus.get_queue_length(EventTypes.SYNC_TASK_NEEDS_DECOMPOSE) == 0
        assert delivery.creates == []
        decompose.assert_not_awaited()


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


async def test_postgres_late_confirmation_publish_failure_preserves_redis_delivery(monkeypatch):
    async with _database() as (sessions, _), _delivery_bus() as bus:
        requirement_id = "req_late_publish"
        confirmed_by = "synthetic-delivery-reviewer"
        async with sessions() as session:
            session.add(Requirement(
                id=requirement_id,
                title="Add a reviewed export",
                description="Include approved rows.",
                status="pending",
            ))
            await session.commit()

        publish_started = asyncio.Event()
        allow_publish_failure = asyncio.Event()

        async def fail_after_dispatch(_event):
            publish_started.set()
            await allow_publish_failure.wait()
            return False

        slow_bus = Mock(spec=EventBus, publish=AsyncMock(side_effect=fail_after_dispatch))
        app, _, _, headers = await _native_requirement_app(
            monkeypatch, sessions, slow_bus, company_id="cmp_late_publish",
        )
        app.include_router(feedback_router, dependencies=[Depends(verify_internal_key)])
        dispatch_db = RequirementDatabase(DATABASE_URL)
        monkeypatch.setattr(dispatch_db, "async_session", sessions)
        dispatcher = RequirementManagerAgent(db=dispatch_db, bus=bus)

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://cell.test", headers=headers,
        ) as client:
            confirmation = asyncio.create_task(client.put(
                f"/api/v1/requirements/{requirement_id}/confirm",
                json={"confirmed_by": confirmed_by},
            ))
            try:
                await asyncio.wait_for(publish_started.wait(), timeout=5)
                slow_bus.publish.assert_awaited_once()
                attempted_event = slow_bus.publish.await_args.args[0]
                assert await dispatcher.publish_pending_requirement_events() == {
                    "total": 1, "published": 1, "failed": 0,
                }
            finally:
                allow_publish_failure.set()
                response = await asyncio.wait_for(confirmation, timeout=5)

        assert response.status_code == 200, response.text
        assert response.json()["id"] == requirement_id
        assert response.json()["status"] == "confirmed"
        assert response.json()["confirmed_by"] == confirmed_by
        async with sessions() as session:
            (row,) = await session.scalars(select(RequirementEventOutbox))
        assert row.event_id == attempted_event.event_id
        assert row.event_type == EventTypes.REQUIREMENT_CONFIRMED
        assert row.payload == attempted_event.model_dump(mode="json")["payload"]
        assert row.status == "published"
        assert row.attempts == 1
        assert row.published_at is not None
        assert row.last_error is None
        assert await dispatcher.publish_pending_requirement_events() == {
            "total": 0, "published": 0, "failed": 0,
        }

        stream = bus._get_stream_key(EventTypes.REQUIREMENT_CONFIRMED)
        ((_, fields),) = await bus._redis.xrange(stream)
        assert Event.model_validate_json(fields["data"]) == event_from_outbox_row(row)


async def test_native_requirement_extraction_failure_replays_failed_receipt(monkeypatch):
    company_id = "cmp_native_delivery"
    run_id = "run_native_extraction_failure"
    gateway = Mock(complete=AsyncMock(return_value="not JSON"))
    extractor = RequirementExtractor(
        llm=gateway,
        system_prompt_resolver=AsyncMock(return_value="Extract requirements from meeting notes."),
    )
    async with _database() as (sessions, _), _delivery_bus() as bus:
        app, _, _, headers = await _native_requirement_app(
            monkeypatch, sessions, bus, company_id=company_id, requirement_extractor=extractor,
        )
        headers.update({"X-Executor-Contract": "1.0", "Idempotency-Key": run_id})
        command = {
            "schema_version": "1.0",
            "company_id": company_id,
            "run_id": run_id,
            "agent_id": "requirement-manager",
            "action": "wakeup",
            "input": {"action": "ingest", "content": "Export approved rows."},
            "max_cost_usd": 0.0,
        }
        path = "/api/v1/executor/requests"
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://native.test", headers=headers,
        ) as client:
            first = await client.post(path, json=command)
            receipt = await client.get(f"{path}/{run_id}", params={"company_id": company_id})
            replay = await client.post(path, json=command)

        gateway.complete.assert_awaited_once()
        assert first.status_code == 200, first.text
        response = first.json()
        assert response["status"] == "failed"
        assert response["output"]["native_result"] == {
            "status": "error",
            "error": "requirement_extraction_failed",
        }
        assert receipt.status_code == 200, receipt.text
        assert receipt.json() == {
            "schema_version": "1.0",
            "runtime_id": "requirement-manager",
            "company_id": company_id,
            "run_id": run_id,
            "state": "failed",
            "response": response,
        }
        assert replay.status_code == 200, replay.text
        assert replay.content == first.content
        async with sessions() as session:
            assert await session.scalar(select(Meeting).limit(1)) is None
            assert await session.scalar(select(Requirement).limit(1)) is None
            assert await session.scalar(select(RequirementEventOutbox).limit(1)) is None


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

        @provider.get("/api/v3/projects/71/types")
        async def get_types(request: Request):
            verify_provider_key(request)
            return _openproject_types([272, 267])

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
            return JSONResponse({
                "_type": "WorkPackage",
                "id": [7712, 8814, 8832, 8850][len(calls) - 1],
                **body,
                "_links": {**body["_links"], "project": {"href": "/api/v3/projects/71"}},
            }, status_code=201)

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

    orchestrator = _pjm_orchestrator(pjm, op, decompose, bus, work.company_id)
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

    approval_list_url = f"{cp}/approvals"
    approval_scope = {
        "company_id": work.company_id,
        "status": "pending",
        "run_id": run["run_id"],
        "work_item_id": work.work_item_id,
    }
    bare_approval = await client.post(f"{approval_list_url}/{approval_id}/approve", json={})
    assert bare_approval.status_code == 409, bare_approval.text
    assert not calls
    pending_approvals = await client.get(approval_list_url, params=approval_scope)
    assert pending_approvals.status_code == 200, pending_approvals.text
    [approval_row] = [
        row
        for row in pending_approvals.json()["approvals"]
        if row["approval_id"] == approval_id
    ]
    native_review = approval_row["metadata"]["native_wbs_review"]
    assert native_review.keys() == {"version", "project_id", "parent_wp_id", "intent_hash", "stories"}
    assert native_review == {
        "version": 1,
        "project_id": 71,
        "parent_wp_id": 902,
        "intent_hash": native_review["intent_hash"],
        "stories": [
            {
                "subject": "Export story",
                "estimated_hours": 8,
                "tasks": [
                    {"subject": "Implement export", "estimated_hours": 2},
                    {"subject": "Add the schema", "estimated_hours": 1},
                    {"subject": "Test export", "estimated_hours": 3},
                ],
            }
        ],
    }
    assert re.fullmatch(r"[0-9a-f]{64}", native_review["intent_hash"])
    assert approval_row["affected_resources"] == [
        "openproject:project:71",
        "openproject:wp:902",
        f"pjm:wbs:sha256:{native_review['intent_hash']}",
    ]
    approval = await client.post(
        f"{approval_list_url}/{approval_id}/approve",
        json={"reviewed_intent_hash": native_review["intent_hash"]},
    )
    assert approval.status_code == 200, approval.text
    approved_approvals = await client.get(
        approval_list_url,
        params={**approval_scope, "status": "approved"},
    )
    assert approved_approvals.status_code == 200, approved_approvals.text
    [approved_row] = [
        row
        for row in approved_approvals.json()["approvals"]
        if row["approval_id"] == approval_id
    ]
    assert approved_row["metadata"]["reviewed_intent_hash"] == native_review["intent_hash"]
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
    restarted = _pjm_orchestrator(pjm, op, decompose, bus, work.company_id)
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
            original = await decomposition.create(wp_id, OpenProjectProjectId(71), {})
            original_id = original.id
            await decomposition.update_status(wp_id, FAILED)
            await decomposition.commit()

        read_work_package = AsyncMock(return_value={"subject": "Synthetic retry"})
        workflow = DecompositionRecoveryWorkflow(
            decomposition_store=store,
            op_client=Mock(get_work_package=read_work_package),
            company_id=_PJM_COMPANY, write_target="a" * 64, requires_approval=True,
            approval_workflow=Mock(),
            request_workflow=Mock(),
            validate_retry_payload=InputValidator(
                max_payload_bytes=settings.max_payload_size_bytes,
            ).validate,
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
            (row,) = await session.scalars(select(PJMEventOutbox))
            (record,) = await session.scalars(select(DecompositionRecord))
            assert (record.id, record.status) == (original_id, FAILED)
            assert record.decompose_result == {
                "retry_event_id": row.event_id,
                "retry_scope": {"company_id": _PJM_COMPANY, "write_target": "a" * 64, "requires_approval": True},
            }
            assert row.payload["company_id"] == _PJM_COMPANY

        replies = [first.result(), second.result()]
        (winner,) = [reply for reply in replies if reply.staged_events]
        (refused,) = [reply for reply in replies if not reply.staged_events]
        assert winner.response == {"status": "retrying", "wp_id": wp_id}
        assert refused.response["error_code"] == "decomposition_retry_pending"
        (staged,) = winner.staged_events
        assert row.event_id == staged.event.event_id
        assert row.event_type == EventTypes.SYNC_TASK_NEEDS_DECOMPOSE
        assert row.status == "pending"
        assert row.payload["wp_id"] == wp_id
        assert row.payload["project_id"] == 71


@pytest.mark.parametrize("wp_type", ["Feature", "Task"])
@pytest.mark.parametrize("decision", ["rejected", "expired"])
async def test_postgres_retry_replay_after_approval_closes(monkeypatch, wp_type, decision):
    provider = FastAPI()
    delivery = _legacy_delivery(provider, wp_type)
    check_task = _task_refinement_check()
    retry_url = f"{_PJM_REVIEW_URL}/retry"
    async with (
        _database() as (sessions, _),
        _delivery_bus() as bus,
        _listen(provider) as endpoint,
    ):
        async with sessions.begin() as session:
            await ControlPlaneStores(session).companies.create_company(
                CompanyContext(company_id=_PJM_COMPANY, name="Synthetic legacy delivery"),
            )
            original = DecompositionRecord(
                wp_id=902, project_id=71, assignee_id=28, status=FAILED,
                decompose_result={"error": "Synthetic planning failure"},
            )
            session.add(original)

        async with (
            _legacy_pjm(monkeypatch, sessions, bus, endpoint, check_task=check_task) as (pjm, decompose),
            _pjm_http(monkeypatch, pjm, control_plane_sessions=sessions) as pm,
        ):
            retried = await pm.post(retry_url)
            assert retried.status_code == 200 and retried.json()["status"] == "retrying", retried.text
            requeued = await _next_delivery_event(bus, EventTypes.SYNC_TASK_NEEDS_DECOMPOSE, pjm.agent_id)
            assert requeued.source_agent == pjm.agent_id and requeued.payload["wp_type"] == wp_type
            request_approval = ApprovalGateService.request_approval_once
            expiry = datetime.now(UTC) + timedelta(hours=1)

            class ExpiringApproval(ApprovalRequest):
                expires_at: datetime | None = expiry

            async def lose_receipt(gate, request):
                await request_approval(gate, request)
                raise RetryableEventError("Synthetic lost approval reply")

            with monkeypatch.context() as fault, pytest.raises(
                RetryableEventError, match="Synthetic lost approval reply",
            ):
                if decision == "expired":
                    fault.setattr(decomposition_request_workflow, "ApprovalRequest", ExpiringApproval)
                fault.setattr(ApprovalGateService, "request_approval_once", lose_receipt)
                await pjm.handle_event(requeued)
            planner = decompose if wp_type == "Feature" else check_task
            planner.assert_awaited_once()
            async with sessions() as session:
                (approval,) = await session.scalars(select(ApprovalRequestTable))
                assert approval.status == "pending"
                (saved,) = await session.scalars(select(DecompositionRecord))
                lost_proposal_id = saved.decompose_result["retry_proposal"]["plan"]["proposal_id"]

            if decision == "rejected":
                token = _operator_token(
                    monkeypatch, companies=[_PJM_COMPANY], scopes=["control-plane:read", "approval:resolve"],
                )
                rejection = await pm.post(
                    f"/api/v1/control-plane/approvals/{approval.approval_id}/reject",
                    headers={"X-Control-Plane-Operator-Token": token},
                    json={},
                )
                assert rejection.status_code == 200, rejection.text
                closed_decision = ("rejected", _PJM_REVIEWER)
            else:
                assert approval.expires_at == expiry
                monkeypatch.setattr(
                    decomposition_request_workflow, "datetime", Mock(now=Mock(return_value=expiry)),
                )
                closed_decision = ("pending", None)

        delayed = _earlier_sync(requeued)
        check_task.reset_mock()
        async with (
            _legacy_pjm(monkeypatch, sessions, bus, endpoint, check_task=check_task) as (restarted, decompose),
            _pjm_http(monkeypatch, restarted) as pm,
        ):
            assert await restarted.handle_event(requeued) == []
            assert await restarted.handle_event(delayed) == []
            decompose.assert_not_awaited()
            check_task.assert_not_awaited()
            assert delivery.creates == []
            retained = await _assert_no_legacy_dev(sessions, bus)
            assert (retained.id, retained.status, retained.assignee_id) == (original.id, FAILED, original.assignee_id)
            assert retained.decompose_result == {
                **original.decompose_result,
                "retry_scope": _retry_scope(restarted),
                "retry_closed_approval_id": approval.approval_id,
            }
            response = await pm.get(_PJM_REVIEW_URL)
            assert response.status_code == 200 and response.json()["decompose_result"] == original.decompose_result
            async with sessions() as session:
                (closed,) = await session.scalars(select(ApprovalRequestTable))
            assert closed.approval_id == approval.approval_id
            assert (closed.status, closed.resolved_by) == closed_decision
            assert closed.expires_at == approval.expires_at

            retried = await pm.post(retry_url)
            assert retried.status_code == 200 and retried.json()["status"] == "retrying", retried.text
            resumed = await _next_delivery_event(bus, requeued.event_type, restarted.agent_id)
            assert resumed.event_id != requeued.event_id
            emitted = await restarted.handle_event(resumed)
            assert [event.event_type for event in emitted] == [EventTypes.PM_DECOMPOSE_COMPLETED]
            fresh = await _pjm_proposal(pm, _PJM_REVIEW_URL)
            assert fresh["proposal_id"] != lost_proposal_id
            fresh_approval_id = fresh["control_plane_approval_id"]
            assert fresh_approval_id != approval.approval_id
            pending = await _assert_no_legacy_dev(sessions, bus)
            assert (pending.status, pending.assignee_id, pending.decompose_result) == (
                "pending", original.assignee_id, fresh,
            )

            assert await restarted.handle_event(delayed) == []
            assert await restarted.handle_event(resumed) == []
            planner = decompose if wp_type == "Feature" else check_task
            planner.assert_awaited_once()
            unchanged = await _assert_no_legacy_dev(sessions, bus)
            for field in DecompositionRecord.__table__.columns.keys():
                assert getattr(unchanged, field) == getattr(pending, field), field
            async with sessions() as session:
                approvals = await session.scalars(select(ApprovalRequestTable))
                assert {
                    row.approval_id: (row.status, row.resolved_by, row.affected_resources)
                    for row in approvals
                } == {
                    approval.approval_id: (*closed_decision, approval.affected_resources),
                    fresh_approval_id: ("pending", None, fresh["proposal_resources"]),
                }
            assert delivery.creates == []
